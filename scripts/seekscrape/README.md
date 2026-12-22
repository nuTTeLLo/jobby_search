# Seek browser scrape

Puts Seek's new postings on the Discovered page, as the cluster's board scrape
does for LinkedIn and Indeed. It runs on this Mac at 09:15, after the 09:00 board
scrape and before the 10:00 fit sweep, which scores what it adds.

Since mid-December 2026 Cloudflare refuses Seek's search to scripted clients: the
cluster's JobSpy scraper and plain `curl` get 403 on every page, from home and
abroad alike, while a real browser loads it. So this drives a real browser,
terminal-browser, kept open in a Rex tab. Chromium cannot run in the cluster
instead: the node does not have the memory for it.

## How it works

1. It finds the terminal-browser in the Rex tab named `job-browser`
   (`SEEK_BROWSER_TAB` to change it). launchd cannot open a browser itself, so the
   tab has to stay open with terminal-browser running in it.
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
2. Open a Rex tab named `job-browser` and run `terminal-browser open https://www.seek.com.au/`
   in it. Leave it open.
3. Run `scripts/seekscrape/install.sh`.
   It ends with `jobsearch-seekscrape --check`, an authenticated call to the tracker
   that proves the URL, secret and account a live run needs.
4. Try it: `jobsearch-seekscrape --dry-run --verbose` searches and prints what it
   would post, without posting or sending anything.

Logs go to `~/Library/Logs/JobSearch/seek_scrape.{out,err}.log`.

If Seek starts challenging the browser on some network (a hotel's, say), reopen it
through home with `terminal-browser open --ssh pi@kickapoo https://www.seek.com.au/`.
