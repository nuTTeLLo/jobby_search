#!/usr/bin/env bash
# Installs the fit sweep on this Mac: builds backend/cmd/fitsweep to
# ~/.local/bin/fitsweep, installs run.sh as ~/.local/bin/jobsearch-fitsweep, and
# loads a LaunchAgent that runs it daily at 10:00 Melbourne time, wherever the Mac
# is, an hour after the cluster's 09:00 board scrape and after the Mac's 09:15 Seek
# scrape. A Mac asleep at 10:00 runs it on waking, up to 12 hours late
# (scripts/lib/schedule.sh).
#
# Re-run after pulling changes to rebuild. Needs ~/.config/jobsearch/fitsweep.env
# (see the README next to this script); it is created from a template if missing.
set -euo pipefail

repo="$(cd "$(dirname "$0")/../.." && pwd)"
label="com.jobbysearch.fitsweep"
plist="$HOME/Library/LaunchAgents/$label.plist"
config="$HOME/.config/jobsearch/fitsweep.env"
logs="$HOME/Library/Logs/JobSearch"

if [ ! -f "$config" ]; then
    mkdir -p "$(dirname "$config")"
    cat > "$config" <<'EOF'
# Settings for the fit sweep (scripts/fitsweep in jobby_search). Fill in, no quotes.
# TRACKER_URL is the tracker's base URL; DISCOVERED_URL its /discovered page.
TRACKER_USER_ID=
TRACKER_EMAIL=
TRACKER_URL=
DISCOVERED_URL=
# The 1Password Environment behind backend/.env (holds JWT_SECRET).
OP_ENVIRONMENT=
EOF
    chmod 600 "$config"
    echo "Created $config - fill it in, then run this again."
    exit 1
fi

# Read the settings as the wrapper (run.sh) does, by sourcing the file, so a comment
# or quotes after a value mean the same here as at run time. The file is the user's
# own and runs every morning anyway; a subshell keeps it out of this script.
# The three are cleared first: a value set only in this shell's environment would
# pass here and then be missing from the scheduled job.
setting() {
    (unset TRACKER_URL TRACKER_USER_ID TRACKER_EMAIL; set -a; . "$config" >/dev/null 2>&1
     eval "printf '%s' \"\${$1:-}\"")
}
# fitsweep exits on any of these being blank, so refuse to install a job that
# would fail every run. Only reads the file; never changes it.
blank=()
for name in TRACKER_URL TRACKER_USER_ID TRACKER_EMAIL; do
    [ -n "$(setting "$name")" ] || blank+=("$name")
done
if [ ${#blank[@]} -gt 0 ]; then
    echo "Set ${blank[*]} in $config, then run this again." >&2
    exit 1
fi
# The sweep refuses a tracker it would send its token to in the clear (https only, or
# http on this machine), so refuse to install over a working sweep with one.
tracker_url="$(setting TRACKER_URL)"
# Same rule as checkTrackerURL in cmd/fitsweep: parse the URL, then allow https, or
# http to localhost or any loopback address, however it is spelled.
if ! python3 -I - "$tracker_url" <<'PY'
import ipaddress, sys
from urllib.parse import urlsplit
raw = sys.argv[1]
# urlsplit strips whitespace and control characters that Go's url.Parse refuses.
if any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7f for c in raw):
    sys.exit(1)
try:
    u = urlsplit(raw)
    host = u.hostname or ""
    u.port  # a bad port is an error, as it is to the sweep
except ValueError:
    sys.exit(1)
if not u.netloc:
    sys.exit(1)
if u.scheme == "https":
    sys.exit(0)
try:
    # A zone (fe80::1%lo0) is no loopback to the sweep's net.ParseIP either.
    loopback = host == "localhost" or ("%" not in host and ipaddress.ip_address(host).is_loopback)
except ValueError:
    loopback = False
sys.exit(0 if u.scheme == "http" and loopback else 1)
PY
then
    echo "TRACKER_URL in $config must be https (or http on localhost); the sweep would refuse $tracker_url." >&2
    exit 1
fi

# Reloading the LaunchAgent stops a run in progress, and the first install of this
# schedule would also record that run as done: wait for it to finish instead.
if launchctl print "gui/$(id -u)/$label" 2>/dev/null | grep -q "state = running"; then
    echo "The fit sweep is running now; run this again once it has finished." >&2
    exit 1
fi

echo "Building fitsweep..."
(cd "$repo/backend" && go build -o "$HOME/.local/bin/fitsweep.new" ./cmd/fitsweep)
# Wrapper first, then swap the binary in whole: a new sweep needs the new
# wrapper (it supplies CLAUDE_CODE_OAUTH_TOKEN), while an old sweep runs fine
# under either, so a run that starts mid-install always gets a working pair.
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
(. "$HOME/.local/share/jobsearch/schedule.sh" && SCHEDULE_STATE="$schedule_state" schedule_seed fitsweep 1000)
install -m 755 "$repo/scripts/fitsweep/run.sh" "$HOME/.local/bin/jobsearch-fitsweep"
mv -f "$HOME/.local/bin/fitsweep.new" "$HOME/.local/bin/fitsweep"
mkdir -p "$logs"

cat > "$plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>Label</key>
	<string>$label</string>
	<key>ProgramArguments</key>
	<array>
		<string>$HOME/.local/bin/jobsearch-fitsweep</string>
		<string>--scheduled</string>
	</array>
	<key>EnvironmentVariables</key>
	<dict>
		<key>SCHEDULE_STATE</key>
		<string>$schedule_state</string>
	</dict>
	<key>RunAtLoad</key>
	<false/>
	<key>StandardErrorPath</key>
	<string>$logs/fit_sweep.err.log</string>
	<key>StandardOutPath</key>
	<string>$logs/fit_sweep.out.log</string>
	<!-- Every 15 minutes; the wrapper sweeps when 10:00 Melbourne time is due. -->
	<key>StartInterval</key>
	<integer>900</integer>
	<key>WorkingDirectory</key>
	<string>$HOME</string>
</dict>
</plist>
EOF

launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$plist"
echo "Installed. Runs daily at 10:00 Melbourne time. Try it now with: jobsearch-fitsweep --dry-run"
echo "Logs: $logs/fit_sweep.{out,err}.log"
