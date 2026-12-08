"""Free job-feed collector for job-scout.

Runs on GitHub Actions (no Firecrawl credits, no LLM). For every company in
config/companies.yaml whose ATS publishes a public JSON feed, it:
  1. fetches the listing (one request per company, honest User-Agent, no retries
     around rate limits: a 429 marks the feed as failed and the routine falls back
     to Firecrawl for that company),
  2. applies the hard filters from config/filters.yaml in code (title, India
     location, clearly-too-senior experience),
  3. fetches the full job description for candidates it has not seen before,
  4. writes state/pending.json (candidates for the routine to judge),
     state/feed_health.json (which companies the feed covered this run) and
     state/feed_seen.json (first time this collector saw each URL).

The Claude routine then only reads JDs from pending.json, makes the final
judgement with matching-rubric.md, dedups against the Sheet and emails.

Usage: python scout/feeds.py [--dry-run] [--only name1,name2]
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "state"
UA = "Job_Hustlin-feed/1.0 (personal job alert; one request per company per run)"
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
NOW = dt.datetime.now(dt.timezone.utc)
JD_MAX = 7000          # chars of JD text kept per job
PENDING_HOURS = 72     # how long a first-seen candidate stays in pending.json
SEEN_KEEP_DAYS = 150   # prune feed_seen.json entries older than this
PAUSE = 0.7            # seconds between requests to the same host


class FeedError(Exception):
    pass


# ---------------------------------------------------------------- http ----
_last_hit: dict[str, float] = {}


def http(url: str, body: dict | None = None, accept: str = "application/json") -> str:
    host = urllib.parse.urlsplit(url).netloc
    wait = PAUSE - (time.time() - _last_hit.get(host, 0))
    if wait > 0:
        time.sleep(wait)
    headers = {"User-Agent": UA, "Accept": accept}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=45) as r:
            return r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise FeedError(f"HTTP {e.code} for {url[:120]}") from None
    except (urllib.error.URLError, TimeoutError) as e:
        raise FeedError(f"{type(e).__name__} for {url[:120]}: {e}") from None
    finally:
        _last_hit[host] = time.time()


def jget(url: str, body: dict | None = None):
    txt = http(url, body)
    try:
        return json.loads(txt)
    except json.JSONDecodeError:
        raise FeedError(f"not JSON from {url[:120]}") from None


def text_of(h: str | None) -> str:
    if not h:
        return ""
    h = html.unescape(h)          # Greenhouse double-escapes its HTML
    h = re.sub(r"(?is)<(script|style).*?</\1>", " ", h)
    h = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</h\d>", "\n", h)
    h = re.sub(r"<[^>]+>", " ", h)
    h = html.unescape(h)
    h = re.sub(r"[ \t\xa0]+", " ", h)
    h = re.sub(r"\n\s*\n+", "\n", h)
    return h.strip()


def slugify(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def iso_date(d) -> str | None:
    if d is None:
        return None
    if isinstance(d, (int, float)):
        if d > 1e11:            # milliseconds
            d = d / 1000
        return dt.datetime.fromtimestamp(d, dt.timezone.utc).astimezone(IST).date().isoformat()
    s = str(d).strip()
    m = re.match(r"(\d{4}-\d{2}-\d{2})", s)
    if m:
        return m.group(1)
    for fmt in ("%B %d, %Y", "%b %d, %Y"):
        try:
            return dt.datetime.strptime(re.sub(r"\s+", " ", s), fmt).date().isoformat()
        except ValueError:
            pass
    m = re.search(r"Posted (Today|Yesterday|(\d+)\+? Days? Ago)", s, re.I)
    if m:
        today = NOW.astimezone(IST).date()
        if m.group(1).lower() == "today":
            n = 0
        elif m.group(1).lower() == "yesterday":
            n = 1
        else:
            n = int(m.group(2))
        return (today - dt.timedelta(days=n)).isoformat()
    return None


def job(company, title, location, url, job_id=None, posted=None, jd_fetch=None, jd=None, extra=None):
    return {
        "company": company, "role_title": (title or "").strip(), "location": (location or "").strip(),
        "job_url": url, "job_id": str(job_id) if job_id is not None else "",
        "posted_date": iso_date(posted), "_jd_fetch": jd_fetch, "jd_text": jd or "",
        "extra": extra or {},
    }


# ------------------------------------------------------------- fetchers ---
# Each returns a list of job dicts. `_jd_fetch` is a zero-arg callable that
# returns the JD text; it is only called for candidates that pass the filters
# and have not been seen before.

def f_greenhouse(c):
    m = re.search(r"boards/([^/]+)/jobs", c["listing_url"])
    slug = m.group(1)
    data = jget(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
    out = []
    for j in data.get("jobs", []):
        jid = j["id"]
        out.append(job(c["name"], j.get("title"), (j.get("location") or {}).get("name"),
                       j.get("absolute_url"), jid, j.get("first_published") or j.get("updated_at"),
                       jd_fetch=lambda jid=jid: text_of(jget(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{jid}").get("content"))))
    return out


def f_lever(c):
    slug = c["listing_url"].rstrip("/").split("/")[-1]
    data = jget(f"https://api.lever.co/v0/postings/{slug}?mode=json")
    out = []
    for j in data:
        cat = j.get("categories") or {}
        locs = cat.get("allLocations") or [cat.get("location")]
        parts = [j.get("descriptionPlain") or ""]
        for l in j.get("lists") or []:
            parts.append(l.get("text", "") + "\n" + text_of(l.get("content")))
        parts.append(j.get("additionalPlain") or "")
        out.append(job(c["name"], j.get("text"), "; ".join(x for x in locs if x), j.get("hostedUrl"),
                       j.get("id"), j.get("createdAt"), jd="\n".join(parts),
                       extra={"workplace": j.get("workplaceType")}))
    return out


def f_smartrecruiters(c):
    q = urllib.parse.urlsplit(c["listing_url"])
    slug = q.path.split("/companies/")[1].split("/")[0]
    data = jget(c["listing_url"])
    out = []
    for j in data.get("content", []):
        loc = j.get("location") or {}
        jid = j["id"]
        url = f"https://jobs.smartrecruiters.com/{slug.upper() if slug.islower() else slug}/{jid}-{slugify(j.get('name',''))}"

        def fetch(jid=jid):
            d = jget(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{jid}")
            secs = (d.get("jobAd") or {}).get("sections") or {}
            return "\n".join(text_of((secs.get(k) or {}).get("text")) for k in ("jobDescription", "qualifications", "additionalInformation"))
        out.append(job(c["name"], j.get("name"), ", ".join(x for x in [loc.get("city"), loc.get("country", "").upper()] if x),
                       url, jid, j.get("releasedDate"), jd_fetch=fetch,
                       extra={"remote": loc.get("remote")}))
    return out


def f_amazon(c):
    data = jget(c["listing_url"])
    out = []
    for j in data.get("jobs", []):
        if j.get("is_intern"):
            continue
        jd = "BASIC QUALIFICATIONS\n" + text_of(j.get("basic_qualifications")) + \
             "\nPREFERRED QUALIFICATIONS\n" + text_of(j.get("preferred_qualifications")) + \
             "\nDESCRIPTION\n" + text_of(j.get("description"))
        out.append(job(c["name"], j.get("title"), j.get("normalized_location") or j.get("location"),
                       "https://www.amazon.jobs" + j.get("job_path", ""), j.get("id_icims"),
                       j.get("posted_date"), jd=jd))
    return out


def f_eightfold(c):
    u = urllib.parse.urlsplit(c["listing_url"])
    host = f"{u.scheme}://{u.netloc}"
    domain = urllib.parse.parse_qs(u.query)["domain"][0]
    data = jget(c["listing_url"])
    out = []
    for p in (data.get("data") or {}).get("positions", []):
        pid = p.get("id")

        def fetch(pid=pid):
            d = jget(f"{host}/api/pcsx/position_details?position_id={pid}&domain={domain}&hl=en")
            return text_of((d.get("data") or {}).get("jobDescription"))
        out.append(job(c["name"], p.get("name"), "; ".join(p.get("locations") or []),
                       host + p.get("positionUrl", f"/careers/job/{pid}"), pid, p.get("postedTs"),
                       jd_fetch=fetch, extra={"workplace": p.get("workLocationOption"), "department": p.get("department")}))
    return out


def f_oracle(c):
    u = urllib.parse.urlsplit(c["listing_url"])
    host = u.netloc
    site = re.search(r"siteNumber=([A-Z0-9_]+)", c["listing_url"]).group(1)
    data = jget(c["listing_url"])
    reqs = (data.get("items") or [{}])[0].get("requisitionList", [])
    public = {"jpmc.fa.oraclecloud.com": "https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/job/{}",
              "eeho.fa.us2.oraclecloud.com": "https://careers.oracle.com/en/sites/jobsearch/job/{}"}
    tmpl = public.get(host, f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{{}}")
    out = []
    for r in reqs:
        rid = r["Id"]
        j = job(c["name"], r.get("Title"), r.get("PrimaryLocation"), tmpl.format(rid), rid,
                r.get("PostedDate"), extra={"workplace": r.get("WorkplaceType")})

        def fetch(rid=rid, j=j):
            d = jget(f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails?expand=all&onlyData=true"
                     f"&finder=ById;Id=%22{rid}%22,siteNumber={site}")
            it = (d.get("items") or [{}])[0]
            # The list often gives only the country ("India"); the detail record names the cities.
            cities = [x.get("TownOrCity") for x in (it.get("workLocation") or []) + (it.get("otherWorkLocations") or [])]
            cities = list(dict.fromkeys(x for x in cities if x))
            if cities and "," not in j["location"]:
                j["location"] = "; ".join(cities) + ", " + (j["location"] or "India")
            return text_of(it.get("ExternalDescriptionStr")) + "\n" + text_of(it.get("ExternalQualificationsStr")) + \
                "\n" + text_of(it.get("ExternalResponsibilitiesStr"))
        j["_jd_fetch"] = fetch
        out.append(j)
    return out


def f_rippling(c):
    data = jget(c["listing_url"])
    items = data.get("items", data) if isinstance(data, dict) else data
    out = []
    for j in items:
        locs = j.get("locations") or []
        in_india = [l for l in locs if (l.get("countryCode") or "").upper() == "IN"]
        if not in_india:
            continue
        loc = "; ".join(l.get("name") or l.get("city") or "India" for l in in_india)
        url = j.get("url")
        out.append(job(c["name"], j.get("name"), loc + ", India", url, j.get("id"), None,
                       jd_fetch=lambda url=url: text_of(http(url, accept="text/html"))))
    return out


def f_atlassian(c):
    data = jget(c["listing_url"])
    out = []
    for j in data:
        pj = j.get("portalJobPost") or {}
        jd = "\n".join(text_of(j.get(k)) for k in ("overview", "responsibilities", "qualifications"))
        out.append(job(c["name"], j.get("title"), "; ".join(j.get("locations") or []),
                       pj.get("portalUrl") or j.get("applyUrl"), j.get("id"), pj.get("updatedDate"), jd=jd))
    return out


def f_workday(c):
    u = urllib.parse.urlsplit(c["listing_url"])
    host = u.netloc
    site = u.path.strip("/").split("/")[-1]
    tenant = host.split(".")[0]
    q = urllib.parse.parse_qs(u.query).get("q", ["software engineer"])[0]
    data = jget(f"https://{host}/wday/cxs/{tenant}/{site}/jobs",
                {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": q})
    out = []
    for p in data.get("jobPostings", []):
        path = p.get("externalPath", "")

        def fetch(path=path):
            d = jget(f"https://{host}/wday/cxs/{tenant}/{site}{path}")
            return text_of((d.get("jobPostingInfo") or {}).get("jobDescription"))
        jid = (p.get("bulletFields") or [None])[0]
        out.append(job(c["name"], p.get("title"), p.get("locationsText"), f"https://{host}/en-US/{site}{path}",
                       jid, p.get("postedOn"), jd_fetch=fetch))
    return out


FETCHERS = {
    "greenhouse": f_greenhouse, "lever": f_lever, "smartrecruiters": f_smartrecruiters,
    "amazon-json": f_amazon, "eightfold-json": f_eightfold, "oracle-json": f_oracle,
    "rippling-json": f_rippling, "atlassian-json": f_atlassian, "workday": f_workday,
}


def fetcher_for(c):
    """A company is feed-covered only when it has a verified listing_url of a known JSON shape."""
    if c.get("enabled") is False or not c.get("listing_url"):
        return None
    ats = c.get("ats", "").split("#")[0].strip()
    url = c["listing_url"]
    if ats == "greenhouse" and "boards-api.greenhouse.io" in url:
        return f_greenhouse
    if ats == "lever" and "jobs.lever.co" in url:
        return f_lever
    if ats == "smartrecruiters" and "api.smartrecruiters.com" in url:
        return f_smartrecruiters
    if ats == "workday" and "myworkdayjobs.com" in url:
        return f_workday
    return FETCHERS.get(ats) if ats in ("amazon-json", "eightfold-json", "oracle-json", "rippling-json", "atlassian-json") else None


# --------------------------------------------------------------- filters --
class Rules:
    def __init__(self, cfg):
        def words(lst):
            return re.compile(r"\b(?:" + "|".join(f"(?:{x})" for x in lst) + r")\b", re.I)
        self.allow = words(cfg["title_allow"])
        self.deny = words(cfg["title_deny"])
        self.india = words(cfg["india_locations"])
        self.remote = re.compile(cfg["remote_only"], re.I)
        self.max_years = cfg["max_min_years"]
        self.max_age = cfg["max_posted_age_days"]

    def title(self, t):
        if not self.allow.search(t):
            return "title not a dev role"
        m = self.deny.search(t)
        if m:
            return f"title deny: {m.group(0).strip()}"
        return None

    def location(self, loc, extra):
        if not loc or not self.india.search(loc):
            return f"location not India: {loc[:60]}"
        if self.remote.fullmatch(loc.strip()) or (extra.get("workplace") or "").lower() == "remote" or extra.get("remote") is True:
            return "remote"
        return None


YEARS = re.compile(
    r"(?:(?:minimum|min\.?|at least|atleast)\s+(?:of\s+)?)?"
    r"(\d{1,2})(?:\.\d)?\s*(?:\+|plus)?\s*(?:(?:-|–|—|to)\s*(\d{1,2})\s*\+?)?\s*(?:years?|yrs?)\b"
    r"(?![^.\n]{0,25}?\b(?:degree|bachelor|master|b\.?\s?tech|course|program))"
    r"(?=[^.\n]{0,80}?(?:experience|exp\b))",
    re.I)


def clip_jd(jd: str) -> str:
    """Keep the first JD_MAX chars, plus any later line about years/qualifications,
    because requirements often sit at the end of a JD."""
    if len(jd) <= JD_MAX:
        return jd
    tail = [ln for ln in jd[JD_MAX:].splitlines()
            if re.search(r"year|yrs|experience|qualif|requir|location|on-?site|remote|hybrid", ln, re.I)]
    return jd[:JD_MAX] + "\n[...clipped; requirement lines kept:]\n" + "\n".join(tail)[:4000]


def years_required(jd: str):
    """Smallest minimum-years figure stated next to an experience phrase, or None."""
    mins = []
    for m in YEARS.finditer(jd or ""):
        lo = int(m.group(1))
        if lo <= 20:
            mins.append(lo)
    return min(mins) if mins else None


# ------------------------------------------------------------------ main --
def load_json(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="do not write state files")
    ap.add_argument("--only", default="", help="comma-separated company names")
    args = ap.parse_args()

    companies_cfg = yaml.safe_load((ROOT / "config/companies.yaml").read_text(encoding="utf-8"))
    rules = Rules(yaml.safe_load((ROOT / "config/filters.yaml").read_text(encoding="utf-8")))
    companies = [c for group in companies_cfg.values() if isinstance(group, list) for c in group]
    only = {s.strip().lower() for s in args.only.split(",") if s.strip()}

    seen = load_json(STATE / "feed_seen.json", {})
    bootstrap = not seen
    old_pending = load_json(STATE / "pending.json", {}).get("jobs", [])
    health = {}
    new_pending = []
    exp_rejects = []
    stats = {"listed": 0, "passed_filters": 0, "new": 0, "jd_fetched": 0, "jd_errors": 0, "rejected_by_exp": 0}
    now_iso = NOW.isoformat(timespec="seconds")
    today = NOW.astimezone(IST).date()

    for c in companies:
        name = c["name"]
        if only and name.lower() not in only:
            continue
        fn = fetcher_for(c)
        if fn is None:
            health[name] = {"status": "not_covered", "reason": "no verified JSON feed; routine uses Firecrawl"}
            continue
        try:
            jobs = fn(c)
        except Exception as e:  # one company failing must not stop the run
            health[name] = {"status": "error", "error": str(e)[:200], "at": now_iso}
            print(f"[error] {name}: {e}", file=sys.stderr)
            continue
        listed, kept, newc = len(jobs), 0, 0
        stats["listed"] += listed
        for j in jobs:
            if not j["job_url"]:
                continue
            why = rules.title(j["role_title"]) or rules.location(j["location"], j["extra"])
            if why:
                continue
            if j["posted_date"]:
                age = (today - dt.date.fromisoformat(j["posted_date"])).days
                if age > rules.max_age:
                    seen.setdefault(j["job_url"], now_iso)
                    continue
            kept += 1
            stats["passed_filters"] += 1
            if j["job_url"] in seen:
                continue
            seen[j["job_url"]] = now_iso
            if bootstrap and not j["posted_date"]:
                continue        # first ever run: undated backlog is not "new"
            newc += 1
            stats["new"] += 1
            if j["_jd_fetch"] and not j["jd_text"]:
                try:
                    j["jd_text"] = j["_jd_fetch"]()
                    stats["jd_fetched"] += 1
                except Exception as e:
                    j["jd_error"] = str(e)[:200]
                    stats["jd_errors"] += 1
            yrs = years_required(j["jd_text"])
            j["min_years_stated"] = yrs
            if yrs is not None and yrs > rules.max_years:
                stats["rejected_by_exp"] += 1
                m = YEARS.search(j["jd_text"])
                snippet = j["jd_text"][max(0, m.start() - 60):m.end() + 60].replace("\n", " ")
                exp_rejects.append({"company": name, "role_title": j["role_title"], "job_url": j["job_url"],
                                    "min_years": yrs, "evidence": snippet, "at": now_iso})
                if args.dry_run:
                    print(f"  EXP-REJECT {name}: {j['role_title']} | min {yrs} | ...{snippet!r}")
                continue
            j["jd_text"] = clip_jd(j["jd_text"])
            j["first_seen_by_feed"] = now_iso
            j.pop("_jd_fetch", None)
            new_pending.append(j)
        health[name] = {"status": "ok", "listed": listed, "passed_filters": kept, "new": newc, "at": now_iso}
        print(f"[ok] {name}: listed {listed}, passed {kept}, new {newc}")

    # keep earlier candidates for PENDING_HOURS so a routine run never misses them
    cutoff = NOW - dt.timedelta(hours=PENDING_HOURS)
    merged = {j["job_url"]: j for j in old_pending
              if dt.datetime.fromisoformat(j["first_seen_by_feed"]) >= cutoff}
    for j in new_pending:
        merged.setdefault(j["job_url"], j)
    keep_after = NOW - dt.timedelta(days=SEEN_KEEP_DAYS)
    seen = {u: t for u, t in seen.items() if dt.datetime.fromisoformat(t) >= keep_after}

    out = {"generated_at": now_iso, "bootstrap": bootstrap, "stats": stats,
           "jobs": sorted(merged.values(), key=lambda j: j["first_seen_by_feed"], reverse=True)}
    print(json.dumps(stats))
    if args.dry_run:
        for j in new_pending:
            print(f"  NEW {j['company']}: {j['role_title']} | {j['location']} | {j['posted_date']} | min_yrs {j['min_years_stated']}")
        return 0
    STATE.mkdir(exist_ok=True)
    (STATE / "pending.json").write_text(json.dumps(out, indent=1, ensure_ascii=False), encoding="utf-8")
    (STATE / "feed_health.json").write_text(json.dumps({"generated_at": now_iso, "companies": health}, indent=1), encoding="utf-8")
    (STATE / "feed_seen.json").write_text(json.dumps(seen, indent=0, sort_keys=True), encoding="utf-8")
    # audit trail for code-side experience rejections (kept 14 days); check it if a
    # good job never shows up
    old_rej = load_json(STATE / "rejected_exp.json", [])
    rej_cut = NOW - dt.timedelta(days=14)
    rej = [r for r in old_rej if dt.datetime.fromisoformat(r["at"]) >= rej_cut] + exp_rejects
    (STATE / "rejected_exp.json").write_text(json.dumps(rej, indent=1, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
