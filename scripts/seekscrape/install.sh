#!/usr/bin/env bash
# Installs the Seek browser scrape on this Mac: a release of daily-scrape's
# seek_browser.py, board_scrape.py and config.json under
# ~/.local/share/jobsearch-seekscrape/releases (checked with an authenticated tracker
# call, then switched to through the `current` symlink), a venv of its own, run.sh as
# ~/.local/bin/jobsearch-seekscrape, and a LaunchAgent that runs it daily at 09:15
# Melbourne time, wherever the Mac is, after the cluster's 09:00 board scrape and
# before the 10:00 fit sweep. A Mac asleep at 09:15 runs it on waking, up to 12 hours
# late (scripts/lib/schedule.sh).
#
# Re-run after pulling changes. Needs the fit sweep's ~/.config/jobsearch/fitsweep.env
# (scripts/fitsweep/install.sh creates it) and Rex running: the scrape starts its own
# terminal-browser in Rex session `jobby-search`, tab `job-browser` (see the README).
set -euo pipefail

repo="$(cd "$(dirname "$0")/../.." && pwd)"
label="com.jobbysearch.seekscrape"
plist="$HOME/Library/LaunchAgents/$label.plist"
app="$HOME/.local/share/jobsearch-seekscrape"
config="$HOME/.config/jobsearch/fitsweep.env"
logs="$HOME/Library/Logs/JobSearch"

blank=()
for name in TRACKER_URL TRACKER_USER_ID TRACKER_EMAIL OP_ENVIRONMENT; do
    grep -Eq "^${name}=.+" "$config" 2>/dev/null || blank+=("$name")
done
if [ ${#blank[@]} -gt 0 ]; then
    echo "Set ${blank[*]} in $config (scripts/fitsweep/install.sh creates it), then run this again." >&2
    exit 1
fi
# Telegram is how a failed run gets noticed; without it there are only local logs.
telegram="$HOME/.config/jobsearch/telegram.env"
for name in TELEGRAM_BOT_TOKEN TELEGRAM_CHAT_ID; do
    if ! grep -Eq "^${name}=.+" "$telegram" 2>/dev/null; then
        echo "Warning: $name is not set in $telegram, so failed runs will only show in the logs." >&2
    fi
done
# Looked for on the launcher's own PATH (run.sh sets it), not this shell's: a tool
# found only here would be missing when launchd runs the job.
launcher_path="$(sed -n 's/^export PATH="\(.*\)"$/\1/p' "$repo/scripts/seekscrape/run.sh" | head -1)"
# Quoted replacements: an & in $HOME would otherwise stand for the matched text.
launcher_path="${launcher_path//\$USER/"$USER"}"
launcher_path="${launcher_path//\$HOME/"$HOME"}"
for tool in terminal-browser rex fnox; do
    PATH="$launcher_path" command -v "$tool" >/dev/null ||
        { echo "$tool is not on the launcher's PATH ($launcher_path)." >&2; exit 1; }
done

# Reloading the LaunchAgent stops a run in progress, and the first install of this
# schedule would also record that run as done: wait for it to finish instead.
if launchctl print "gui/$(id -u)/$label" 2>/dev/null | grep -q "state = running"; then
    echo "The Seek scrape is running now; run this again once it has finished." >&2
    exit 1
fi

python="$(command -v python3)"
mkdir -p "$app/releases" "$logs" "$HOME/.local/bin" "$(dirname "$plist")"

# One install at a time. The rest of this script runs under a lock the OS holds for its
# processes (an flock on a descriptor the installing bash inherits), so an install that
# is killed, at any point, releases it: there's nothing to leave behind or to take over.
if [ -z "${SEEKSCRAPE_INSTALL_LOCKED:-}" ]; then
    rm -rf "$app/.install-lock" "$app".install-lock.takeover.* 2>/dev/null  # the old mkdir lock
    exec "$python" -c '
import fcntl, os, subprocess, sys
lock = open(sys.argv[1], "w")
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit("Another install is running.")
os.environ["SEEKSCRAPE_INSTALL_LOCKED"] = "1"
# The locked descriptor goes to bash as well, so the lock lasts while either is alive.
sys.exit(subprocess.call(["bash"] + sys.argv[2:], pass_fds=(lock.fileno(),)))
' "$app/.install.lock" "$0" "$@"
fi

# Dependencies are only added, never upgraded, so an install can't change what the
# installed release runs on.
if [ ! -x "$app/venv/bin/python" ]; then
    echo "Creating the venv with $python..."
    "$python" -m venv "$app/venv"
fi
if ! "$app/venv/bin/python" -c 'import jwt, markdownify' 2>/dev/null; then
    "$app/venv/bin/python" -m pip install -q "pyjwt==2.*" "markdownify==0.13.*"
fi

# Each install is a release of its own, checked where it sits, then switched to
# in one step (the `current` symlink). A failed check leaves the installed job, its
# wrapper and its schedule exactly as they were; a run always uses one release.
release="$app/releases/$(date +%Y%m%d-%H%M%S)-$$"
mkdir -p "$release"
for file in seek_browser.py board_scrape.py config.json; do
    install -m 644 "$repo/daily-scrape/$file" "$release/$file"
done
# A dry run never posts, so prove the live path's settings, secret and account.
if ! SEEK_CODE="$release" bash "$repo/scripts/seekscrape/run.sh" --check; then
    rm -rf "$release"
    echo "The tracker check failed; the installed job is unchanged. Fix it, then run this again." >&2
    exit 1
fi
rm -f "$app/current.new"  # a stale one, from an install that stopped here, would be followed by ln
ln -s "$release" "$app/current.new"
mv -fh "$app/current.new" "$app/current"
# The schedule helper both wrappers source; replaced whole, so a wrapper starting
# mid-install reads the old or the new one, never half of either.
mkdir -p "$HOME/.local/share/jobsearch"
# A temporary file of this install's own, so the two installers never share one.
helper_tmp="$(mktemp "$HOME/.local/share/jobsearch/schedule.sh.XXXXXX")"
install -m 644 "$repo/scripts/lib/schedule.sh" "$helper_tmp"
mv -f "$helper_tmp" "$HOME/.local/share/jobsearch/schedule.sh"
# The records' directory as this install resolves it (absolute, or the install stops),
# given to the job, so the wrapper reads the records seeded here whatever launchd's
# environment is.
schedule_state="$(. "$HOME/.local/share/jobsearch/schedule.sh" && schedule_state_dir)"
(. "$HOME/.local/share/jobsearch/schedule.sh" && SCHEDULE_STATE="$schedule_state" schedule_seed seekscrape 0915)
install -m 755 "$repo/scripts/seekscrape/run.sh" "$HOME/.local/bin/jobsearch-seekscrape.new"
mv -f "$HOME/.local/bin/jobsearch-seekscrape.new" "$HOME/.local/bin/jobsearch-seekscrape"
# The files of installs before releases, and old releases: all but the last two,
# none from the last hour, and none a running wrapper has pinned.
rm -f "$app/seek_browser.py" "$app/board_scrape.py" "$app/config.json"
rm -rf "$app/__pycache__" "$app/next"
# Releases a running wrapper has pinned (app/pins/<pid>, a live pid) are kept too.
pinned=""
for pinfile in "$app"/pins/*; do
    [ -f "$pinfile" ] || continue
    # <pid> is a wrapper's pin, py-<pid> its scrape's own.
    if kill -0 "$(basename "$pinfile" | sed 's/^py-//')" 2>/dev/null; then
        pinned="$pinned|$(cat "$pinfile")|"
    else
        rm -f "$pinfile"  # its wrapper is gone
    fi
done
ls -1d "$app"/releases/*/ | sort | sed '$d' | sed '$d' | while read -r old; do
    old="${old%/}"
    case "$pinned" in *"|$old|"*) continue ;; esac
    if [ -n "$(find "$old" -maxdepth 0 -mmin +60)" ]; then rm -rf "$old"; fi
done

# plistlib writes it, so a path with &, < or > in it is escaped, not broken XML.
LABEL="$label" WRAPPER="$HOME/.local/bin/jobsearch-seekscrape" LOGS="$logs" SCHEDULE_STATE="$schedule_state" \
    "$app/venv/bin/python" -I -c '
import os, plistlib, sys
plistlib.dump({
    "Label": os.environ["LABEL"],
    "ProgramArguments": [os.environ["WRAPPER"], "--scheduled"],
    "EnvironmentVariables": {"SCHEDULE_STATE": os.environ["SCHEDULE_STATE"]},
    "RunAtLoad": False,
    "StandardErrorPath": os.environ["LOGS"] + "/seek_scrape.err.log",
    "StandardOutPath": os.environ["LOGS"] + "/seek_scrape.out.log",
    # Every 15 minutes; the wrapper runs the scrape when 09:15 Melbourne time is due.
    "StartInterval": 900,
    "WorkingDirectory": os.environ["HOME"],
}, sys.stdout.buffer)
' > "$plist.new"

# launchd is only touched when the schedule itself changed: the wrapper it runs was
# replaced in place above.
if cmp -s "$plist.new" "$plist" && launchctl print "gui/$(id -u)/$label" >/dev/null 2>&1; then
    rm -f "$plist.new"
else
    mv -f "$plist.new" "$plist"
    launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
    if ! launchctl bootstrap "gui/$(id -u)" "$plist"; then
        echo "launchctl bootstrap failed: the job is installed but NOT scheduled. Run this again." >&2
        exit 1
    fi
fi
echo "Installed. Runs daily at 09:15 Melbourne time. Try it now with: jobsearch-seekscrape --dry-run"
echo "Logs: $logs/seek_scrape.{out,err}.log"
