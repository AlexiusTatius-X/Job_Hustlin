# Google Sheet format

The spreadsheet (id in `config/profile.md`) is the state store + running log. It is the
**only** place mutable state lives. Use the **Composio** connector's Google Sheets tools
through the already-active connection alias `Job_Hustlin`.

## Composio tool routing

Composio Connect exposes meta-tools. If the Google Sheets tools are not direct, first use
`COMPOSIO_SEARCH_TOOLS` and `COMPOSIO_GET_TOOL_SCHEMAS`, then execute them with
`COMPOSIO_MULTI_EXECUTE_TOOL`. Use only these Google Sheets operations:

| Need | Composio Google Sheets tool |
|---|---|
| List/verify tabs | `GOOGLESHEETS_GET_SHEET_NAMES` |
| Create a missing tab | `GOOGLESHEETS_ADD_SHEET` with `force_unique: false` |
| Read the dedup column | `GOOGLESHEETS_VALUES_GET` on bounded range `'Seen'!A2:A50000` |
| Write headers/specific cells | `GOOGLESHEETS_VALUES_UPDATE` |
| Idempotently record seen jobs | `GOOGLESHEETS_UPSERT_ROWS`, key column `job_url` |
| Append weekly log rows | `GOOGLESHEETS_SPREADSHEETS_VALUES_APPEND` |

Always pass the exact `sheet_id` from `config/profile.md`. Never search for or touch a
different spreadsheet. Do not use delete/clear tools, Composio remote shell/workbench,
or tools from any other Composio app.

The spreadsheet has **two kinds of tabs**, each with one job:

- **`Seen`** — one permanent, all-time ledger of every job URL ever logged. This is the
  **dedup index** the skill checks against. Long format (one row per job).
- **`Week NN · …`** — one tab per week, the **human-readable digest** you browse. Not
  used for dedup.

## The `Seen` tab (all-time dedup index)

A single tab named exactly **`Seen`**, created on the first run if absent. It is a flat,
append-only, **long-format** table — one row per job, never a column-per-company.

Row 1 — column headers:

| A | B | C | D | E |
|---|---|---|---|---|
| job_url | job_id | company | role_title | first_seen |

Example rows:

| job_url | job_id | company | role_title | first_seen |
|---|---|---|---|---|
| careers.microsoft.com/…/1789234 | 1789234 | Microsoft | Software Engineer II | 2026-08-18 |
| amazon.jobs/en/jobs/2884456/sde-1 | 2884456 | Amazon | SDE I | 2026-08-19 |

- **Dedup is a single-column scan:** "is this URL anywhere in column A?" Company is just a
  value in column C, so filtering column C still shows "all Microsoft jobs" when you want.
- **Logically append-only:** use `GOOGLESHEETS_UPSERT_ROWS` with headers
  `job_url, job_id, company, role_title, first_seen`, `keyColumn: job_url`, and
  `strictMode: true`. A retry updates the same URL instead of creating a duplicate.
- This tab is the reason a still-open job from weeks ago is never re-logged — it spans all
  time, unlike the weekly digest tabs.

## One tab per week

- A **week** = Monday 00:00 → Sunday 23:59 in IST (`Asia/Kolkata`).
- Each run computes **this week's Monday** = the most recent Monday ≤ today.
- If the tab for this week does not exist, **create it** (with the header block below),
  then append. This "Monday-anchored" rule means the correct tab is derived fresh every
  run — no counter to persist.

### Week tab naming
`Week NN · dd–dd Mon` (example: `Week 01 · 25–31 Aug`).
- `NN` = `floor((thisMonday − week_anchor_monday) / 7) + 1`, zero-padded to 2 digits.
  `week_anchor_monday` is in `config/profile.md`.
- The date range is Monday–Sunday of the week (same month shown once, e.g. `25–31 Aug`;
  if it spans months, use `29 Sep–05 Oct`).
- The **first run mid-week still uses this week's tab** — it is Week 1 (partial); the next
  Monday naturally yields Week 2.

## Tab layout

Row 1 — title/banner (merged across A:I):
```
Week 01 · 25–31 Aug 2026   (Mon–Sun, IST)
```
Row 2 — column headers:

| A | B | C | D | E | F | G | H | I | J |
|---|---|---|---|---|---|---|---|---|---|
| Date | Run (IST) | Company | Role Title | Location | Exp | Fit | Job URL | Status | Apply |

Column **J Apply** belongs to the user and the local `job-apply` skill. The routine writes
the header `Apply` when it creates a week tab, writes nothing else in column J, and
never changes column I after the first write. The user types `yes` (apply), `no`
(skip) or leaves it blank. The local apply flow then sets column I to `Applied dd Mon`,
`Filled dd Mon` (filled, waiting for the user to press Submit), `Blocked: <reason>` or
`Closed`. Job rows are appended to columns A:I only.

Then, for each day that has new jobs, a **day-header separator row** followed by that
day's job rows.

### Day-header separator row
Before the first job appended for a given date, insert a full-width row (merged A:I):
```
▼ MONDAY, 25 Aug 2026 — 3 new jobs
```
- Weekday name uppercase + full date. Update the count as more jobs are added that day
  across the day's runs (or write the count on the day's final run; a running count is
  fine too).
- All jobs from **all 3 runs of that date** go under this one header, appended in arrival
  order. Do **not** create a second header for the same date.

### Job row (one per new posting)
| Col | Value |
|-----|-------|
| A Date | `25 Aug` |
| B Run (IST) | `09:03` (the run time that discovered it) |
| C Company | `Microsoft` |
| D Role Title | `Software Engineer II` |
| E Location | `Hyderabad` (or `Bengaluru; Noida`) |
| F Exp | `0–2 yrs` / `1 yr` / `not stated` |
| G Fit | `8.5` |
| H Job URL | direct apply link |
| I Status | `New` |

## Dedup (Option A) — against the `Seen` tab only
- Build the seen-set from the **`Seen` tab's `job_url` column** (not the weekly tabs).
- Normalize URLs before comparing: lowercase host, strip tracking query params
  (`utm_*`, `gh_src`, `src`, etc.) and trailing slashes.
- **Dedup #1 (across runs):** in the skill's step 3, drop listing candidates whose
  normalized URL is already in the seen-set — *before* opening their JD. Saves credits.
- **Dedup #2 (within a run):** among the run's kept jobs, drop repeats by normalized URL
  (same posting surfaced twice in one run).
- A posting is logged **once**, at first sight. Different URLs = different rows, even for
  the same company/title.
- After logging, each new job is appended to the **`Seen`** tab so it's skipped next time.

## Formatting (best-effort)
- Bold the header row (row 2) and the day-header rows.
- If the connector supports cell background color, lightly shade day-header rows (e.g.
  alternate soft colors per day). This is optional — the text separator is what matters.
- Freeze rows 1–2 if supported.
- If merging is unavailable, place the banner/day-header text in column A and leave the
  remaining cells in that row blank; formatting must never block logging.
