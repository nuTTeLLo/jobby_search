# Seek browser scrape

Puts Seek's new postings on the Discovered page, as the cluster's board scrape
does for LinkedIn and Indeed. It runs on this Mac at 09:15 Melbourne time, wherever
the Mac is, after the 09:00 board scrape and before the 10:00 fit sweep, which scores
what it adds (launchd wakes it every 15 minutes with `--scheduled`, and
`scripts/lib/schedule.sh` decides when the day's run is due; see the fit sweep's
README). Its records are `~/.local/state/jobsearch/seekscrape.{started,done}`.

Since mid-December 2026 Cloudflare refuses Seek's search to scripted clients: the
cluster's JobSpy scraper and plain `curl` get 403 on every page, from home and
abroad alike, while a real browser loads it. So this drives a real browser,
terminal-browser, kept open in a Rex tab. Chromium cannot run in the cluster
instead: the node does not have the memory for it.

## How it works

1. It uses the terminal-browser in the tab `job-browser` of the Rex session
   `jobby-search` (`SEEK_BROWSER_TAB`, `SEEK_REX_SESSION` to change them), and
   starts what's missing first: the session, the tab, or the browser in it, without
   taking focus. A tab with no browser is replaced only if it's idle (just a shell, or
   nothing running); anything else running there is left alone and reported. Leave
   that tab to the job: Rex has no close-if-idle, so something started there in the
   moment between the job's last check and its close would be closed with the tab.
2. For each search in `daily-scrape/config.json` (the local terms in `seek_where`,
   and the remote ones across Australia) it loads Seek's search page and reads the
   job cards. Titles go through the board scrape's filters.
3. For each kept posting it asks Seek's GraphQL `jobDetails`, from inside the page,
   for the company, location, listing time, description and apply type.
4. It posts them to `/api/discovered-jobs` with `seek-` ids and sends a Telegram
   summary headed "Seek (browser)".

It drives an ordinary browser: no fingerprint changes, and a Cloudflare challenge is
never answered. A challenge, a missing tab or browser, a hung browser command or a
run with no results ends the run with a Telegram warning instead. A failed run is
tried once more 15 minutes later (`SEEK_RETRY_AFTER_SECONDS`). Beyond that, the next
morning's run recovers only roles listed on the day that failed: with `hours_old` 24
it keeps the last two calendar days. Seek's own terms
may not allow automated access; it is kept to a handful of page loads a day.

## Install

1. The fit sweep's settings, `~/.config/jobsearch/fitsweep.env`, must be filled in
   (`scripts/fitsweep/install.sh` creates it). This uses the same tracker account.
2. Rex must be running. The job opens its own browser, in `jobby-search` / `job-browser`.
3. Run `scripts/seekscrape/install.sh`.
   Each install is a release of its own under `~/.local/share/jobsearch-seekscrape/releases`,
   checked there with `jobsearch-seekscrape --check` (an authenticated call to the
   tracker that proves the URL, secret and account a live run needs), then switched
   to through the `current` symlink. A failed check changes nothing installed. The
   last two releases are kept.
4. Try it: `jobsearch-seekscrape --dry-run --verbose` searches and prints what it
   would post, without posting or sending anything. Runs take turns with the
   browser: a dry run started during another run stops at once, and a live run
   waits up to 10 minutes for its turn.

Logs go to `~/Library/Logs/JobSearch/seek_scrape.{out,err}.log`.

If Seek starts challenging the browser on some network (a hotel's, say), reopen it
through home with `terminal-browser open --ssh pi@kickapoo https://www.seek.com.au/`.

## Deploying and rolling back

The job relies on the tracker keeping a stored date, company and location when a
refresh sends them empty, which came in the same change. So:

- Deploy the backend from that change before installing this job.
- To roll back only the backend, first stop this job
  (`launchctl bootout gui/$(id -u)/com.jobbysearch.seekscrape`), wait until no run is
  in progress, and don't start one by hand until the backend is back: an older tracker
  overwrites a stored date, company and location with the blanks a card-only refresh
  sends. Each file in `~/.local/share/jobsearch-seekscrape/pins` is named after a running
  process (`<pid>`, or `py-<pid>` for the scrape itself). A killed process can leave its
  pin behind, so check them rather than waiting for the folder to empty:

  ```sh
  for p in ~/.local/share/jobsearch-seekscrape/pins/*; do
      [ -e "$p" ] || continue
      pid=$(basename "$p" | sed 's/^py-//')
      if kill -0 "$pid" 2>/dev/null; then echo "running: $pid"; else rm -f "$p"; fi
  done
  ```

  Wait until it prints nothing, then a minute more, for the tracker to finish writing
  a batch it was already sent. A scrape whose wrapper was killed does no live work.
- Before switching the job to another tracker, stop it the same way: a run waiting for
  its retry keeps the tracker it started with. The fit sweep reads the same settings
  file, so stop it too (`launchctl bootout gui/$(id -u)/com.jobbysearch.fitsweep`) and
  make sure it isn't mid-run, then start both again once the settings are changed.
