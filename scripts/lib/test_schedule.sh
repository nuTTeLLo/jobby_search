#!/usr/bin/env bash
# shellcheck disable=SC2034  # SCHEDULE_NOW and SCHEDULE_DAY are read by the sourced functions
# Tests for schedule.sh: bash scripts/lib/test_schedule.sh (macOS date). Each case gets
# a fresh state directory under one temporary directory, which the system clears.
set -uo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
base="$(mktemp -d)"
. "$here/schedule.sh"
fresh() { SCHEDULE_STATE="$(mktemp -d "$base/state.XXXXXX")"; }
failures=0
fail() { echo "FAIL: $1"; failures=$((failures + 1)); }
expect() {  # expect 0|1 DESCRIPTION COMMAND...: the command's status
    local want="$1" desc="$2"; shift 2
    "$@"; local got=$?
    [ "$got" -eq "$want" ] || fail "$desc (got $got, want $want)"
}
# Epoch seconds of a Melbourne wall-clock time.
mel() { TZ=Australia/Melbourne date -j -f "%Y-%m-%d %H:%M:%S" "$1:00" +%s; }

# Whatever the Mac's own timezone, the slot is 09:15 Melbourne.
for tz in Australia/Melbourne Asia/Singapore UTC America/Los_Angeles; do
    SCHEDULE_NOW="$(mel "2026-12-29 09:20")"
    read -r day slot _ <<<"$(TZ="$tz" schedule_slot 0915)"
    [ "$day" = 2026-12-29 ] && [ "$slot" = "$(mel "2026-12-29 09:15")" ] || fail "slot with the Mac in $tz is $day $slot"
done

# Before 09:15 the latest slot is the day before, across a month end too.
SCHEDULE_NOW="$(mel "2027-01-01 08:00")"
read -r day _ _ <<<"$(schedule_slot 0915)"
[ "$day" = 2026-12-31 ] || fail "before the slot on 1 January got $day"

# Due once from the slot, then not again until the next day's.
fresh
SCHEDULE_DAY=2026-12-28 schedule_mark seekscrape started
SCHEDULE_NOW="$(mel "2026-12-29 09:14")"
expect 1 "not due before 09:15" schedule_due seekscrape 0915
SCHEDULE_NOW="$(mel "2026-12-29 09:15")"
expect 0 "due at 09:15" schedule_due seekscrape 0915
schedule_mark seekscrape started
SCHEDULE_NOW="$(mel "2026-12-29 09:30")"
expect 1 "not due again once started" schedule_due seekscrape 0915
SCHEDULE_NOW="$(mel "2026-12-30 09:16")"
expect 0 "due the next day" schedule_due seekscrape 0915

# A Mac asleep through the slot catches up within 12 hours, not later.
fresh
SCHEDULE_NOW="$(mel "2026-12-29 21:10")"
expect 0 "catch-up within 12 hours" schedule_due seekscrape 0915
SCHEDULE_NOW="$(mel "2026-12-29 21:20")"
expect 1 "no catch-up after 12 hours" schedule_due seekscrape 0915

# Daylight saving ends on 4 April 2027: the slot stays 09:15 Melbourne, now 23:15 UTC.
SCHEDULE_NOW="$(mel "2027-04-04 09:20")"
read -r day slot _ <<<"$(schedule_slot 0915)"
[ "$slot" = "$(mel "2027-04-04 09:15")" ] || fail "slot on the DST change is $day $slot"
[ "$(TZ=UTC date -r "$slot" +%H:%M)" = 23:15 ] || fail "09:15 AEST is not 23:15 UTC"

# The fit sweep waits while the day's Seek scrape is still to finish.
fresh
SCHEDULE_NOW="$(mel "2026-12-29 10:00")"
expect 0 "Seek not yet run: pending" schedule_pending seekscrape 0915
SCHEDULE_DAY=2026-12-29 schedule_mark seekscrape started
expect 0 "Seek running: pending" schedule_pending seekscrape 0915
SCHEDULE_DAY=2026-12-29 schedule_mark seekscrape "done"
expect 1 "Seek done: not pending" schedule_pending seekscrape 0915
fresh
SCHEDULE_NOW="$(mel "2026-12-29 22:00")"
expect 1 "Seek past its catch-up window: not pending" schedule_pending seekscrape 0915

# Seeding counts the latest slot as run, and leaves an existing record alone.
fresh
SCHEDULE_NOW="$(mel "2026-12-29 13:00")"
schedule_seed seekscrape 0915
expect 1 "seeded: not due" schedule_due seekscrape 0915
expect 1 "seeded: not pending" schedule_pending seekscrape 0915
fresh
SCHEDULE_DAY=2026-12-20 schedule_mark seekscrape started
schedule_seed seekscrape 0915
[ "$(cat "$SCHEDULE_STATE/seekscrape.started")" = 2026-12-20 ] || fail "seeding replaced a record"

# A slot that cannot be worked out is an error, not "not due".
fresh
SCHEDULE_NOW="not-a-time"
expect 2 "unworkable slot: status 2" schedule_due seekscrape 0915 2>/dev/null
SCHEDULE_NOW="$(mel "2026-12-29 09:20")"
expect 2 "malformed slot time: status 2" schedule_due seekscrape 9x15 2>/dev/null

fresh
expect 2 "unworkable slot: seeding fails" schedule_seed seekscrape 9x15 2>/dev/null
[ -e "$SCHEDULE_STATE/seekscrape.started" ] || [ -e "$SCHEDULE_STATE/seekscrape.done" ] &&
    fail "a failed seed wrote a record"
expect 2 "unworkable slot: pending is an error" schedule_pending seekscrape 9x15 2>/dev/null
# schedule_pending leaves the caller's slot alone.
SCHEDULE_DAY=keep SCHEDULE_AGE=keep
schedule_pending seekscrape 0915
[ "$SCHEDULE_DAY:$SCHEDULE_AGE" = keep:keep ] || fail "schedule_pending changed the caller's slot"

# The age comes from the same clock reading as the slot: a clock that can't be read
# is an error, never a negative age that passes the catch-up limit.
fresh
SCHEDULE_NOW="17x"
expect 2 "unreadable clock: status 2" schedule_due seekscrape 0915 2>/dev/null
SCHEDULE_NOW="$(mel "2026-12-29 21:20")"
schedule_due seekscrape 0915
[ "$SCHEDULE_AGE" = $((12 * 3600 + 5 * 60)) ] || fail "age is $SCHEDULE_AGE"

# A seed that wrote done but not started is retried by the next install.
fresh
SCHEDULE_NOW="$(mel "2026-12-29 13:00")"
SCHEDULE_DAY=2026-12-20 schedule_mark seekscrape "done"
schedule_seed seekscrape 0915
[ "$(cat "$SCHEDULE_STATE/seekscrape.started")" = 2026-12-29 ] || fail "a half seed was not retried"

# A relative records directory is refused: it would differ between install and launchd.
SCHEDULE_STATE="relative/dir"
expect 2 "relative directory: status 2" schedule_state_dir 2>/dev/null
expect 2 "relative directory: nothing marked" schedule_mark seekscrape "started" 2>/dev/null
[ -e relative/dir ] && fail "a relative directory was created"
fresh

[ "$failures" -eq 0 ] && echo "schedule.sh: all tests passed"
exit "$failures"
