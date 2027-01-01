# Fit sweep

Scores the Discovered page's new postings against your fit profile (the Profile
page), stores each score in the tracker, and sends a Telegram "top fits today"
message. Runs on this Mac at 10:00 Melbourne time, an hour after the cluster's 09:00 board
scrape (which has taken up to ~47 min; an earlier slot raced it and found nothing), using the Claude Code CLI on your Claude subscription.
It waits, for up to two hours, for the day's 09:15 Seek scrape to finish first. It finds
Seek's records through Seek's LaunchAgent, so after pulling this schedule, rerun both
installers: a Seek install from before it keeps no records, and the sweep then doesn't
wait for it.

The time holds wherever the Mac is: launchd wakes the job every 15 minutes
(`jobsearch-fitsweep --scheduled`), and `scripts/lib/schedule.sh` runs the sweep once
a day from 10:00 in Australia/Melbourne, catching up on waking if the Mac slept through
it (up to 12 hours late). Its record is `fitsweep.started` in
`~/.local/state/jobsearch` by default (`$XDG_STATE_HOME/jobsearch` if that is set, or
`$SCHEDULE_STATE`; the installer writes the directory it used into the LaunchAgent).
Deleting the record lets a later wake run the day's sweep again, but only within those
12 hours, and still after the Seek scrape's wait. For a sweep now, run
`jobsearch-fitsweep` by hand: it sweeps straight away and leaves the record alone.

It runs here rather than in the cluster because one `claude -p` run peaks around
300 MB, against the backend pod's 96Mi limit on a node already near its memory.
The scoring code lives in the backend (`backend/internal/fit`), so moving it into
the cluster later is mostly packaging: the backend's `POST /api/fit-check` already
uses it, and only needs Claude Code in the image and more memory.

## How it works

1. The board scrape stores each posting's description with the posting.
2. `fitsweep` (`backend/cmd/fitsweep`) asks the tracker for postings that have no
   score, or were scored before the profile was last saved
   (`GET /api/discovered-jobs/unscored`), skipping dismissed ones.
3. Each role is scored once, even when it is on several boards, with
   `claude -p` (no tools, MCP servers or settings loaded), and the score is stored
   on every copy (`PUT /api/discovered-jobs/:id/fit`).
4. Roles scoring 4 or 5 go into the Telegram message, best first.

Postings that fail to score, or that wait while the Mac is off, are picked up by
the next run. It stops after 100 roles (`FIT_MAX_PER_RUN`), or after three
failures in a row.

## Install

1. Fill in `~/.config/jobsearch/fitsweep.env`: `install.sh` creates it from a
   template the first time: the tracker's URL and the account to run as.
   The file is read from `~/.config` so the job never touches a synced or
   network folder, which would trigger the macOS network-volume prompt.
2. Give the sweep a long-lived Claude subscription token: run
   `claude setup-token`, then store what it prints with
   `fnox set --global --provider age CLAUDE_CODE_OAUTH_TOKEN`. The sweep
   refuses to run without it, because the interactive `claude` login it would
   otherwise fall back to expires every few weeks.
3. Run `scripts/fitsweep/install.sh`. It builds the sweep, installs the wrapper as
   `~/.local/bin/jobsearch-fitsweep`, and loads the LaunchAgent
   `com.jobbysearch.fitsweep`.
4. Try it: `jobsearch-fitsweep --dry-run` scores and prints the message without
   storing anything or sending it.

Telegram uses the same bot as the rejection sweeps (`~/.config/jobsearch/telegram.env`).
Logs go to `~/Library/Logs/JobSearch/fit_sweep.{out,err}.log`.

Optional environment overrides: `FIT_MODEL` (default `claude-opus-5-5`),
`FIT_EFFORT` (default `low`), `FIT_CLAUDE_BIN`, `FIT_MAX_PER_RUN`.
