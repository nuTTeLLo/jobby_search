#!/usr/bin/env bash
# Runs the fit sweep (backend/cmd/fitsweep) unattended, from launchd.
#
# Loads the account and Telegram settings from ~/.config/jobsearch, then gets
# JWT_SECRET from the 1Password Environment behind backend/.env through the
# JOBSEARCH_OP_TOKEN service account, the same route the rejection sweeps use.
# backend/.env itself is a 1Password pipe that is empty while the app is locked,
# so it is never read here. Nothing here touches a synced or network folder,
# which keeps the job clear of the macOS network-volume prompt.
#
# Installed as ~/.local/bin/jobsearch-fitsweep by install.sh. Extra arguments go
# to the sweep, e.g. `jobsearch-fitsweep --dry-run`. launchd runs it every 15 minutes
# with --scheduled, and it only sweeps once a day, from 10:00 Melbourne time (see
# scripts/lib/schedule.sh); run by hand, without it, it sweeps straight away.
set -euo pipefail

scheduled=""
# --scheduled is for the LaunchAgent alone: launchd never starts a job while its last
# run is still going, which is what keeps two wakes from both taking one slot.
if [ "${1:-}" = "--scheduled" ]; then
    shift
    scheduled=1
    # shellcheck source=../lib/schedule.sh
    . "$HOME/.local/share/jobsearch/schedule.sh"
    # Not due: exit quietly, so the logs hold only real runs.
    due=0
    schedule_due fitsweep 1000 || due=$?
    case $due in 0) ;; 1) exit 0 ;; *) exit 1 ;; esac
    # The day's Seek scrape (09:15) adds postings to score: while it is still to finish,
    # wait for it, for up to two hours, then score what is there. Its records are where
    # its own LaunchAgent says; one without SCHEDULE_STATE is from before this schedule
    # and keeps no records, so there is nothing to wait on (rerun its installer).
    seek_state="$(plutil -extract EnvironmentVariables.SCHEDULE_STATE raw -o - \
        "$HOME/Library/LaunchAgents/com.jobbysearch.seekscrape.plist" 2>/dev/null || true)"
    if [ -n "$seek_state" ] && [ "$SCHEDULE_AGE" -lt 7200 ]; then
        pending=0
        SCHEDULE_STATE="$seek_state" schedule_pending seekscrape 0915 || pending=$?
        case $pending in 0) exit 0 ;; 1) ;; *) exit 1 ;; esac
    fi
fi

export PATH="/etc/profiles/per-user/$USER/bin:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"

# Interactive shells get NODE_EXTRA_CA_CERTS from nix-darwin; launchd jobs do
# not. Without it the nix claude cannot verify the API's certificate chain
# (UNABLE_TO_GET_ISSUER_CERT_LOCALLY) and every posting fails to score.
ca_bundle=/etc/ssl/certs/ca-certificates.crt
if [ -z "${NODE_EXTRA_CA_CERTS:-}" ] && [ -r "$ca_bundle" ]; then
    export NODE_EXTRA_CA_CERTS="$ca_bundle"
fi

set -a
# TRACKER_USER_ID, TRACKER_EMAIL, DISCOVERED_URL, OP_ENVIRONMENT
. "$HOME/.config/jobsearch/fitsweep.env"
# TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID (blank means no summary)
. "$HOME/.config/jobsearch/telegram.env"
set +a

# fnox loads ~/.config/fnox/config.toml (its global config) from any directory.
sa_token="$(fnox get JOBSEARCH_OP_TOKEN)"
# The Environment's variables exist only inside the child; it hands back
# JWT_SECRET alone.
JWT_SECRET="$(OP_SERVICE_ACCOUNT_TOKEN="$sa_token" "$HOME/.local/bin/op-beta" run \
    --environment "$OP_ENVIRONMENT" --no-masking -- /bin/sh -c 'printf %s "$JWT_SECRET"')"
unset sa_token
export JWT_SECRET

# Long-lived subscription token from `claude setup-token`. fitsweep refuses to
# run without it, and says so on Telegram, because the keychain login claude
# would otherwise fall back to expires every few weeks. fnox's own error, if any,
# stays on stderr: a decryption or provider failure is not fixed by a new token.
CLAUDE_CODE_OAUTH_TOKEN="$(fnox get CLAUDE_CODE_OAUTH_TOKEN || true)"
export CLAUDE_CODE_OAUTH_TOKEN

if [ -n "$scheduled" ] && [ -z "$CLAUDE_CODE_OAUTH_TOKEN" ]; then
    # No token yet: leave the slot open, so a later wake sweeps once fnox has it again.
    # The sweep's Telegram refusal goes out once a slot, not at every wake.
    if [ "$(cat "$SCHEDULE_STATE/fitsweep.notified" 2>/dev/null)" = "$SCHEDULE_DAY" ]; then
        echo "fitsweep: still no CLAUDE_CODE_OAUTH_TOKEN; trying again at the next wake" >&2
        exit 1
    fi
    # Only once the sweep can run to report it: otherwise the record would stand for a
    # refusal that never went out.
    [ -x "$HOME/.local/bin/fitsweep" ] ||
        { echo "fitsweep: $HOME/.local/bin/fitsweep is missing or not executable" >&2; exit 1; }
    schedule_mark fitsweep notified
    scheduled=""  # this run only reports the missing token
fi

echo "=== fit sweep $(date '+%Y-%m-%d %H:%M %Z')"
# Recorded only now, once setup has worked: a setup failure leaves the slot open for
# the next wake. The sweep itself runs once, pass or fail.
[ -z "$scheduled" ] || schedule_mark fitsweep started
exec "$HOME/.local/bin/fitsweep" "$@"
