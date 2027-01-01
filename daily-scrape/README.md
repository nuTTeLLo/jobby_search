# Daily board scrape

Scrapes LinkedIn and Indeed each morning for newly posted roles and feeds them to
the tracker's **Discovered** page (`/discovered`). It never touches the `jobs` table —
application status stays on the boards, and this is purely a reading surface.

Runs as the k3s CronJob `board-scrape` at **09:00 Australia/Melbourne**
(`k8s-services/job-tracker/09-cronjob-board-scrape.yaml` in the `raspi` repo). The
CronJob's `timeZone` handles AEST/AEDT, so nothing in the script deals with daylight
saving.

**Seek** is scraped by `seek_browser.py` on the Mac instead, through a real browser,
since Cloudflare started refusing Seek's search to scripted clients in mid-December 2026;
see `../scripts/seekscrape/README.md`. The Seek code here still works for a run that
asks for it (`--sites seek`), should Seek lift the block.

## How it works

1. For each board and each term in `config.json`, runs a JobSpy search for postings
   from the last `hours_old` hours — one board at a time, so a board that errors or
   throttles only loses its own results. JobSpy runs in-process, from the
   `jobspy-mcp-server` fork (which adds Seek and `apply_type`; JobSpy is MIT-licensed,
   see `jobspy/LICENSE` there), not through the MCP
   server: long searches inside the MCP pod stalled it until Kubernetes restarted it,
   which also took down the app's own job search.
   Seek is asked for two days, because its one-day filter means "listed today"; the
   date check in step 2 trims it back.
2. Filters titles through `title_include` / `title_exclude`, re-checks the posted date
   as a backstop (Indeed ignores its own date filter), and drops repeats of the same
   posting across terms.
3. Classifies each survivor as `easy_apply` or `external`:
   - **LinkedIn:** the guest posting page `/jobs-guest/jobs/api/jobPosting/<id>` —
     `apply-link-onsite` → `easy_apply`, `apply-link-offsite` → `external`.
   - **Seek:** the `isLinkOut` field of the `jobDetails` GraphQL query — `false` is
     Quick apply, `true` hands off to the employer.
   - **Indeed:** already in the search result (JobSpy's `apply_type`, from the fork).

   Anything that cannot be determined is `unknown`. This runs only for postings that
   survived step 2, which keeps the per-posting requests to LinkedIn and Seek small.
   The same requests return each posting's description (Indeed's is in the search
   result), which is sent with the posting. The tracker keeps it for the **fit
   sweep**, which scores each posting against your profile on the Mac from 10:00
   Melbourne time (whatever the Mac's own timezone), later if it waits for the Mac's
   Seek scrape to finish
   (`scripts/fitsweep/`); nothing here talks to Claude.
4. POSTs the batch to `POST /api/discovered-jobs` with a short-lived HS256 token minted
   from `JWT_SECRET`, including `apply_url` — the employer's own application page,
   which only Indeed exposes without signing in.

The **tracker owns de-duplication and retention**: rows upsert on
`(user_id, external_id)` and anything older than 7 days is pruned on each ingest. The
same role found on several boards stays one row per board, but the API gives rows with
the same normalised company and title a shared `match_key`, and the Discovered page
shows them as one posting with a link per board. `external_id` is the bare posting id
for LinkedIn and `seek-<id>` / `indeed-<key>` for the others. The script keeps no local
state, and re-running it is harmless. The `applied_before` flag is computed server-side
by matching the company against your tracked jobs.

## Configuration

`config.json` holds the search — boards, terms, location, `hours_old`,
`results_per_search`, and the title regexes — and is baked into the image.
`remote_search_terms` are also searched as remote roles across `remote_location`
(currently Elixir, across Australia). `worldwide_searches` run as remote roles across
every country, on LinkedIn only: Seek is Australian and Indeed searches one country at a
time. These go straight to LinkedIn's guest search, because a worldwide search needs its
`geoId`, which JobSpy cannot send; the location text "Worldwide" resolves to places in
Japan. Each entry gives the `term` a posting must name and the `keywords` to ask for.
Plain "Elixir" works poorly there, as it mostly matches companies whose names start with
"El", so the keywords are fuller phrases. They take `worldwide_results_per_search`
results each (25), fewer than other searches, because a worldwide search's padding costs
a description request per posting and is most of the run's LinkedIn traffic.

Boards pad these niche searches with unrelated postings, so a remote or worldwide result
is kept only if it names the term as a whole word, in its title or else in its
description. Only titles matching `niche_role_title` get a description check, since that
costs a request per posting on LinkedIn and Seek. Those checks come after every other
candidate's details, at most `niche_detail_checks` (40) a run and none once LinkedIn is
throttling details, so a 429 costs unconfirmed niche results rather than the local
postings' descriptions; the digest says how many went unchecked. Detail requests are
spaced `detail_pause_seconds` apart (4–7 s). LinkedIn's remote filter is loose and a
role's location is often a city, so some kept roles may not be fully remote or open to
Australia; the fit sweep is what marks those down.

A single
search is abandoned after `search_timeout_seconds` (default 300), with the rest of that
board skipped, so one stuck board cannot hold up the others; JobSpy only times out
individual requests. Deployment
settings come from the environment and override the file:

| Env var | Purpose |
|---|---|
| `TRACKER_URL` | Tracker base URL (in-cluster: `http://job-tracker-backend:8080`) |
| `TRACKER_USER_ID`, `TRACKER_EMAIL` | Claims for the minted token (not in `config.json`; the CronJob sets them) |
| `JWT_SECRET` | Signing secret, from the `job-tracker-secret` secret |
| `SEARCH_LOCATION`, `HOURS_OLD`, `SITES` | Occasional overrides without rebuilding |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Optional. Send a Telegram summary after each run, and an alert when it fails. From `job-tracker-secret` (fields on the "Job Tracker (prod)" 1Password item); unset means no message |
| `DISCOVERED_URL` | Optional link to the Discovered page, appended to the summary |

The Telegram summary lists each matched role once, with the boards it was found on, up to 20 roles, plus any warnings. A run that fails outright (every search empty, or the tracker POST still failing after retries) sends a `❌` alert instead. The POST is retried in-process on connection errors, timeouts and 5xx responses (after 30s, 1m, 2m and 4m), so a backend that is briefly down or restarting does not cost the whole run. After a retry the summary gives a plain posted count instead of new vs already listed, since an earlier attempt may have stored some rows before its response was lost. Sending is best effort: a missing or failing bot is logged and never fails the run. The CronJob retries a failed run up to twice, so a persistent failure can alert up to three times. A dry run sends nothing.

## Running locally

Needs Python 3.10 with JobSpy's dependencies — the repo's `.venv` from `mise install`
has them — and a dev backend (`mise run backend`, on :8081). Point `PYTHONPATH` at the
fork's JobSpy in the submodule:

```bash
PYTHONPATH=../jobspy-mcp-server/jobspy \
TRACKER_URL=http://localhost:8081 \
TRACKER_USER_ID=<your user id> \
TRACKER_EMAIL=<your login email> \
JWT_SECRET=<dev secret> \
../.venv/bin/python board_scrape.py --dry-run
```

`--dry-run` scrapes and prints the digest without posting. Other flags: `--hours N`,
`--sites seek,indeed`, `--config PATH`, `--verbose` (per-search counts on stderr).

Tests: `../.venv/bin/python -m unittest test_board_scrape`, with the same `PYTHONPATH`.

Dependencies are JobSpy's (installed from the fork's `jobspy/requirements.txt`, at the
commit pinned by `JOBSPY_REF` in the Dockerfile) plus PyJWT.

## Throttling

A board that returns nothing for every term gets a warning naming it, so an
under-reported run is visible in `kubectl logs` instead of silently looking like a
quiet day. LinkedIn in particular soft-throttles by serving empty pages, and running the
scrape several times in quick succession reliably triggers it. The run only fails
outright when every search on every board comes back empty.

LinkedIn also throttles outright with HTTP 429, and its blocks last minutes. A request
the scraper makes itself (a worldwide search page, a posting's details) waits 30s and
then 60s before its retries, or the `Retry-After` the board sends, up to 2 minutes. A worldwide
search never starts a request it could not finish before its deadline: when waiting leaves
too little time, it stops there, keeps the pages it has, and counts as throttled. JobSpy
gives up on a throttled search by logging the 429 and returning what it has (LinkedIn and
Seek log it as an error, Indeed only at INFO, so JobSpy runs at INFO and the scraper passes
on only its warnings and errors), so the scraper watches JobSpy's log for it. A search that
runs past its deadline anyway keeps the worldwide pages it had. A search cut short, by a 429 or by
retries that used up its time, is retried once at the end of the run, after `throttle_retry_pause_seconds` (120); one cut short again
gets a warning naming why each attempt stopped (an HTTP 429, or running out of time
retrying) and saying its results are missing or partial.

Detail requests (a posting's apply type and description) are bounded across the run,
since the batch is only posted once every posting has its details and the CronJob is
killed at 90 minutes. They wait out a 429 only within `detail_wait_budget_seconds` of the
run's start (3600), and once a board has refused one even after its waits, that board's
later detail requests skip them; those postings come through without details.
