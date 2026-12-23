#!/usr/bin/env bash
# Installs the Seek browser scrape on this Mac: copies daily-scrape's
# seek_browser.py, board_scrape.py and config.json to
# ~/.local/share/jobsearch-seekscrape with a venv of their own, installs run.sh as
# ~/.local/bin/jobsearch-seekscrape, and loads a LaunchAgent that runs it daily at
# 09:15, after the cluster's 09:00 board scrape and before the 10:00 fit sweep. A
# Mac asleep at 09:15 runs it on waking.
#
# Re-run after pulling changes. Needs the fit sweep's ~/.config/jobsearch/fitsweep.env
# (scripts/fitsweep/install.sh creates it) and a terminal-browser kept open in the
# Rex tab `job-browser` (see the README next to this script).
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
# Looked for on the launcher's own PATH (run.sh sets it), not this shell's: a tool
# found only here would be missing when launchd runs the job.
launcher_path="$(sed -n 's/^export PATH="\(.*\)"$/\1/p' "$repo/scripts/seekscrape/run.sh" | head -1)"
launcher_path="${launcher_path//\$USER/$USER}"
launcher_path="${launcher_path//\$HOME/$HOME}"
for tool in terminal-browser rex fnox; do
    PATH="$launcher_path" command -v "$tool" >/dev/null ||
        { echo "$tool is not on the launcher's PATH ($launcher_path)." >&2; exit 1; }
done

python="$(command -v python3)"
mkdir -p "$app" "$logs" "$HOME/.local/bin" "$(dirname "$plist")"
if [ ! -x "$app/venv/bin/python" ]; then
    echo "Creating the venv with $python..."
    "$python" -m venv "$app/venv"
fi
"$app/venv/bin/python" -m pip install -q --upgrade "pyjwt==2.*" "markdownify==0.13.*"

# The new code is staged and checked before anything installed changes: a failed
# check leaves the installed job, and its schedule, exactly as they were.
next="$app/next"
rm -rf "$next"
mkdir -p "$next"
for file in seek_browser.py board_scrape.py config.json; do
    install -m 644 "$repo/daily-scrape/$file" "$next/$file"
done
# A dry run never posts, so prove the live path's settings, secret and account.
if ! SEEK_CODE="$next" bash "$repo/scripts/seekscrape/run.sh" --check; then
    rm -rf "$next"
    echo "The tracker check failed; the installed job is unchanged. Fix it, then run this again." >&2
    exit 1
fi
for file in seek_browser.py board_scrape.py config.json; do
    mv -f "$next/$file" "$app/$file"
done
rm -rf "$next"  # also its __pycache__ from the check
install -m 755 "$repo/scripts/seekscrape/run.sh" "$HOME/.local/bin/jobsearch-seekscrape"

cat > "$plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>Label</key>
	<string>$label</string>
	<key>ProgramArguments</key>
	<array>
		<string>$HOME/.local/bin/jobsearch-seekscrape</string>
	</array>
	<key>RunAtLoad</key>
	<false/>
	<key>StandardErrorPath</key>
	<string>$logs/seek_scrape.err.log</string>
	<key>StandardOutPath</key>
	<string>$logs/seek_scrape.out.log</string>
	<key>StartCalendarInterval</key>
	<dict>
		<key>Hour</key>
		<integer>9</integer>
		<key>Minute</key>
		<integer>15</integer>
	</dict>
	<key>WorkingDirectory</key>
	<string>$HOME</string>
</dict>
</plist>
PLIST

launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$plist"
echo "Installed. Runs daily at 09:15. Try it now with: jobsearch-seekscrape --dry-run"
echo "Logs: $logs/seek_scrape.{out,err}.log"
