#!/usr/bin/env bash
# Runs the Seek browser scrape (daily-scrape/seek_browser.py) unattended, from launchd.
#
# The tracker account and URL come from the fit sweep's settings file, Telegram from
# the shared one, and JWT_SECRET from the 1Password Environment behind backend/.env
# through the JOBSEARCH_OP_TOKEN service account, as the fit sweep gets it.
#
# Installed as ~/.local/bin/jobsearch-seekscrape by install.sh. Extra arguments go
# to the scrape, e.g. `jobsearch-seekscrape --dry-run`. launchd runs it every 15
# minutes with --scheduled, and it only scrapes once a day, from 09:15 Melbourne time
# (see scripts/lib/schedule.sh); run by hand, without it, it scrapes straight away.
set -uo pipefail

app="$HOME/.local/share/jobsearch-seekscrape"
# terminal-browser and rex live in /opt/homebrew/bin; fnox in the nix profile.
export PATH="/opt/homebrew/bin:/etc/profiles/per-user/$USER/bin:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"

scheduled=""
# --scheduled is for the LaunchAgent alone: launchd never starts a job while its last
# run is still going, which is what keeps two wakes from both taking one slot.
if [ "${1:-}" = "--scheduled" ]; then
    shift
    # shellcheck source=../lib/schedule.sh
    . "$HOME/.local/share/jobsearch/schedule.sh" || exit 1
    # Not due: exit quietly, so the logs hold only real runs.
    schedule_due seekscrape 0915
    case $? in 0) ;; 1) exit 0 ;; *) exit 1 ;; esac
    # Marked before the work, so a failing run is not started again every 15 minutes;
    # the retry below is its second go.
    schedule_mark seekscrape started || exit 1
    scheduled=1
fi

load_settings() {
    # Nothing here exits on a failure: a setting that can't be loaded is passed on blank,
    # and the scrape reports it on Telegram, which a shell exit here could not.
    # Cleared first, so a retry never reuses what an earlier load left behind.
    unset TELEGRAM_BOT_TOKEN TELEGRAM_CHAT_ID TRACKER_URL TRACKER_USER_ID TRACKER_EMAIL \
        DISCOVERED_URL OP_ENVIRONMENT
    set -a
    # TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID (optional; no file means no summary)
    telegram="$HOME/.config/jobsearch/telegram.env"
    [ -r "$telegram" ] && . "$telegram"
    # TRACKER_URL, TRACKER_USER_ID, TRACKER_EMAIL, DISCOVERED_URL, OP_ENVIRONMENT
    settings="$HOME/.config/jobsearch/fitsweep.env"
    [ -r "$settings" ] && . "$settings" || echo "seekscrape: cannot read $settings" >&2
    set +a

    # The retry finishes the first attempt's work: the same tracker, account and secret
    # source, even if the settings file changed in the meantime. Restored before the
    # secret is fetched, so the secret matches the tracker; its value is still fetched
    # afresh, for a rotation or a 1Password failure that has since cleared.
    if [ -n "${PINNED_URL:-}" ]; then
        if [ "${TRACKER_URL:-}" != "$PINNED_URL" ] || [ "${TRACKER_USER_ID:-}" != "$PINNED_USER" ] ||
            [ "${TRACKER_EMAIL:-}" != "$PINNED_EMAIL" ] || [ "${OP_ENVIRONMENT:-}" != "$PINNED_ENV" ]; then
            echo "seekscrape: tracker settings changed since the first attempt; the retry keeps the first attempt's" >&2
        fi
        # Separate variables, so no character in a setting can split it.
        TRACKER_URL="$PINNED_URL" TRACKER_USER_ID="$PINNED_USER"
        TRACKER_EMAIL="$PINNED_EMAIL" OP_ENVIRONMENT="$PINNED_ENV"
        export TRACKER_URL TRACKER_USER_ID TRACKER_EMAIL OP_ENVIRONMENT
    elif [ -n "${TRACKER_URL:-}" ] && [ -n "${TRACKER_USER_ID:-}" ] && [ -n "${TRACKER_EMAIL:-}" ] &&
        [ -n "${OP_ENVIRONMENT:-}" ]; then
        # Only a complete first read is pinned: blanks from an unreadable file are not,
        # so a retry after the file is back uses what it now says.
        PINNED_URL="$TRACKER_URL" PINNED_USER="$TRACKER_USER_ID"
        PINNED_EMAIL="$TRACKER_EMAIL" PINNED_ENV="$OP_ENVIRONMENT"
    fi

    # fnox loads ~/.config/fnox/config.toml (its global config) from any directory.
    # The Environment's variables exist only inside the child; it hands back
    # JWT_SECRET alone.
    JWT_SECRET=""
    if sa_token="$(fnox get JOBSEARCH_OP_TOKEN)"; then
        JWT_SECRET="$(OP_SERVICE_ACCOUNT_TOKEN="$sa_token" "$HOME/.local/bin/op-beta" run \
            --environment "${OP_ENVIRONMENT:-}" --no-masking -- /bin/sh -c 'printf %s "$JWT_SECRET"')" ||
            { JWT_SECRET=""; echo "seekscrape: could not get JWT_SECRET from 1Password" >&2; }
    else
        echo "seekscrape: fnox has no JOBSEARCH_OP_TOKEN" >&2
    fi
    unset sa_token
    export JWT_SECRET
}

# Settings and the secret are read again for each attempt, so a retry also gets
# past a 1Password or fnox failure that has since cleared.
scrape() {
    load_settings
    echo "=== seek scrape $(date '+%Y-%m-%d %H:%M %Z')${1:+ ($1)}"
    shift
    [ -d "$code" ] && touch "$code"
    # The scrape checks it is still this wrapper's child before any live work.
    SEEK_WRAPPER_PID=$$ "$app/venv/bin/python" "$code/seek_browser.py" --config "$code/config.json" "$@"
}

# launchd has no retry of its own (the CronJob it replaces does), so a failed run
# gets one more go a little later; every POST is an upsert, so a repeat is safe.
# Not for a dry run or a --check, which someone is watching.
RETRY_AFTER_SECONDS="${SEEK_RETRY_AFTER_SECONDS:-900}"
# The release, resolved once so both attempts use it, even if an install switches
# `current` in between; SEEK_CODE lets install.sh check a release before switching.
# Pinned from the moment it is chosen until this wrapper exits, retry wait included:
# install.sh never removes a release a live wrapper has pinned. An install can prune
# it between choosing and pinning, so it is checked after pinning, and chosen again
# if it went.
pin="$app/pins/$$"
mkdir -p "$app/pins" 2>/dev/null && trap 'rm -f "$pin"' EXIT
pinned=""
for _ in 1 2 3; do
    code="${SEEK_CODE:-$(readlink "$app/current" || echo "$app")}"
    { printf '%s\n' "$code" > "$pin"; } 2>/dev/null && pinned=1 || pinned=""
    [ -d "$code" ] && break
done
# Without its pin a run is invisible to the README's rollback steps: the scrape then
# refuses live work, and says so on Telegram.
[ -n "$pinned" ] || export SEEK_PIN_FAILED=1
scrape "" "$@"
status=$?
case " $* " in *" --dry-run "* | *" --check "*) exit "$status" ;; esac
if [ "$status" -ne 0 ]; then
    echo "seekscrape: exit $status; trying once more in $((RETRY_AFTER_SECONDS / 60))m" >&2
    sleep "$RETRY_AFTER_SECONDS"
    SEEK_ATTEMPT=retry scrape "retry" "$@"
    status=$?
fi
# Done, pass or fail: the fit sweep waits for this before scoring the day's postings.
if [ -n "$scheduled" ] && ! schedule_mark seekscrape "done"; then
    echo "seekscrape: could not record the run as done; the fit sweep will wait for its two-hour limit" >&2
fi
exit "$status"
