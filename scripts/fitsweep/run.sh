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
# to the sweep, e.g. `jobsearch-fitsweep --dry-run`.
set -euo pipefail

export PATH="/etc/profiles/per-user/$USER/bin:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"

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

# Long-lived subscription token from `claude setup-token`. Without it claude
# falls back to the keychain login, which expires every few weeks and would
# leave every unattended run failing to score.
# fnox's own error, if any, stays on stderr: a decryption or provider failure is
# not fixed by making a new token.
CLAUDE_CODE_OAUTH_TOKEN="$(fnox get CLAUDE_CODE_OAUTH_TOKEN || true)"
if [ -z "$CLAUDE_CODE_OAUTH_TOKEN" ]; then
    msg="Fit sweep did not run: fnox gave no CLAUDE_CODE_OAUTH_TOKEN. Run 'claude setup-token', then 'fnox set --global --provider age CLAUDE_CODE_OAUTH_TOKEN'."
    echo "$msg" >&2
    # The sweep would have reported its failures on Telegram; this one stops it
    # before it starts, so say so here (best effort, and not on a dry run).
    # Read -dry-run the way Go's flag package does: one or two dashes, an
    # optional boolean value, the last one winning, and nothing after "--".
    dry_run=false
    for arg in "$@"; do
        case "$arg" in
            --) break ;;
            -dry-run | --dry-run) dry_run=true ;;
            -dry-run=* | --dry-run=*)
                case "${arg#*=}" in
                    1 | t | T | true | TRUE | True) dry_run=true ;;
                    *) dry_run=false ;;
                esac ;;
        esac
    done
    if [ "$dry_run" = false ] &&
        [ -n "${TELEGRAM_BOT_TOKEN:-}" ] && [ -n "${TELEGRAM_CHAT_ID:-}" ]; then
        # The URL holds the bot token, so it goes to curl on stdin as config,
        # never on its command line where other processes could read it.
        printf 'url = "https://api.telegram.org/bot%s/sendMessage"\n' "$TELEGRAM_BOT_TOKEN" |
            curl -fsS -m 20 -o /dev/null -K - \
                --data-urlencode "chat_id=${TELEGRAM_CHAT_ID}" \
                --data-urlencode "text=⚠️ ${msg}" ||
            echo "Telegram: could not send the failure notice" >&2
    fi
    exit 1
fi
export CLAUDE_CODE_OAUTH_TOKEN

echo "=== fit sweep $(date '+%Y-%m-%d %H:%M %Z')"
exec "$HOME/.local/bin/fitsweep" "$@"
