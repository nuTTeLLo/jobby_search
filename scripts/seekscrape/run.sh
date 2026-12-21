#!/usr/bin/env bash
# Runs the Seek browser scrape (daily-scrape/seek_browser.py) unattended, from launchd.
#
# The tracker account and URL come from the fit sweep's settings file, Telegram from
# the shared one, and JWT_SECRET from the 1Password Environment behind backend/.env
# through the JOBSEARCH_OP_TOKEN service account, as the fit sweep gets it.
#
# Installed as ~/.local/bin/jobsearch-seekscrape by install.sh. Extra arguments go
# to the scrape, e.g. `jobsearch-seekscrape --dry-run`.
set -euo pipefail

app="$HOME/.local/share/jobsearch-seekscrape"
# terminal-browser and rex live in /opt/homebrew/bin; fnox in the nix profile.
export PATH="/opt/homebrew/bin:/etc/profiles/per-user/$USER/bin:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"

set -a
# TRACKER_URL, TRACKER_USER_ID, TRACKER_EMAIL, DISCOVERED_URL, OP_ENVIRONMENT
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

echo "=== seek scrape $(date '+%Y-%m-%d %H:%M %Z')"
exec "$app/venv/bin/python" "$app/seek_browser.py" --config "$app/config.json" "$@"
