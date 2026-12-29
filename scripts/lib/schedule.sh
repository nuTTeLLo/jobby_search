# shellcheck shell=bash
# Sourced by the launchd wrappers (scripts/seekscrape/run.sh, scripts/fitsweep/run.sh)
# to run their job once a day at a fixed Melbourne time, wherever the Mac is.
#
# launchd's StartCalendarInterval follows the Mac's local timezone, and a launchd
# started before a timezone change keeps the old one, so a job set for 09:15 ran at
# 09:15 Singapore time once the Mac was back in Melbourne. Instead launchd wakes each
# wrapper every 15 minutes (StartInterval, which has no timezone), and the wrapper
# asks schedule_due whether its Melbourne slot has come round. Melbourne, not UTC, so
# the jobs keep their place after the cluster's 09:00 board scrape (a Melbourne-time
# CronJob) through daylight saving changes.
#
# Installed as ~/.local/share/jobsearch/schedule.sh by either job's install.sh.

SCHEDULE_TZ="Australia/Melbourne"
SCHEDULE_STATE="${SCHEDULE_STATE:-${XDG_STATE_HOME:-$HOME/.local/state}/jobsearch}"

# The current time, in epoch seconds; SCHEDULE_NOW sets it for tests.
schedule_now() { printf '%s\n' "${SCHEDULE_NOW:-$(date +%s)}"; }

# schedule_slot HHMM prints the Melbourne date and the epoch second of the latest
# HH:MM in Melbourne at or before now, and now itself: one clock reading for both the
# slot and its age. Prints nothing, and fails, when the clock can't be read.
schedule_slot() {
    local now day slot
    now="$(schedule_now)"
    case "$now" in "" | *[!0-9]*) return 2 ;; esac
    day="$(TZ="$SCHEDULE_TZ" date -r "$now" +%Y-%m-%d)"
    slot="$(TZ="$SCHEDULE_TZ" date -j -f "%Y-%m-%d %H%M%S" "$day ${1}00" +%s)"
    if [ "$slot" -gt "$now" ]; then
        day="$(TZ="$SCHEDULE_TZ" date -j -v-1d -f "%Y-%m-%d %H%M%S" "$day 120000" +%Y-%m-%d)"
        slot="$(TZ="$SCHEDULE_TZ" date -j -f "%Y-%m-%d %H%M%S" "$day ${1}00" +%s)"
    fi
    printf '%s %s %s\n' "$day" "$slot" "$now"
}

# schedule_read_slot NAME HHMM sets SCHEDULE_DAY, SCHEDULE_SLOT and SCHEDULE_AT (the
# clock reading they came from) from schedule_slot, or prints why not and returns 2:
# an undetermined slot is an error, never "not due".
schedule_read_slot() {
    read -r SCHEDULE_DAY SCHEDULE_SLOT SCHEDULE_AT <<<"$(schedule_slot "$2")"
    case "$SCHEDULE_DAY:$SCHEDULE_SLOT:$SCHEDULE_AT" in
        *[!0-9:-]* | *::* | :* | *:) ;;
        [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]:[0-9]*:[0-9]*) return 0 ;;
    esac
    echo "schedule: cannot work out the $2 $SCHEDULE_TZ slot for $1" >&2
    return 2
}

# schedule_due NAME HHMM [HOURS] succeeds when NAME's latest HH:MM slot has not been
# started and began at most HOURS (default 12) ago: a Mac asleep through it catches up
# on waking, but not so late that it runs twice close together. Sets SCHEDULE_DAY,
# SCHEDULE_SLOT and SCHEDULE_AGE (seconds since the slot). Status 2, with a message,
# when the slot cannot be worked out: a wrapper must not take that for "not due", or
# its job would stop running without a word.
schedule_due() {
    local name="$1" at="$2" hours="${3:-12}"
    schedule_read_slot "$name" "$at" || return 2
    SCHEDULE_AGE=$((SCHEDULE_AT - SCHEDULE_SLOT))
    [ "$(cat "$SCHEDULE_STATE/$name.started" 2>/dev/null)" != "$SCHEDULE_DAY" ] &&
        [ "$SCHEDULE_AGE" -le $((hours * 3600)) ]
}

# schedule_state_dir prints the records' directory, which must be absolute: a relative
# one would mean one place to the installer and another to launchd (working directory
# $HOME). Status 2, with a message, otherwise.
schedule_state_dir() {
    case "$SCHEDULE_STATE" in
        /*) printf '%s\n' "$SCHEDULE_STATE" ;;
        *) echo "schedule: the records' directory must be an absolute path, not '$SCHEDULE_STATE' (see SCHEDULE_STATE and XDG_STATE_HOME)" >&2
           return 2 ;;
    esac
}

# schedule_mark NAME started|done records that NAME's current slot (SCHEDULE_DAY,
# from schedule_due) has started or finished.
schedule_mark() {
    schedule_state_dir >/dev/null || return 2
    mkdir -p "$SCHEDULE_STATE" && printf '%s\n' "$SCHEDULE_DAY" > "$SCHEDULE_STATE/$1.$2"
}

# schedule_pending NAME HHMM succeeds while NAME's latest slot is still to finish:
# started and not done, or not yet started while it can still start. Status 2 when
# its slot cannot be worked out. Leaves the caller's SCHEDULE_* alone.
schedule_pending() {
    local name="$1" at="$2" day SCHEDULE_DAY SCHEDULE_SLOT SCHEDULE_AT SCHEDULE_AGE
    schedule_read_slot "$name" "$at" || return 2
    day="$SCHEDULE_DAY"
    [ "$(cat "$SCHEDULE_STATE/$name.done" 2>/dev/null)" = "$day" ] && return 1
    [ "$(cat "$SCHEDULE_STATE/$name.started" 2>/dev/null)" = "$day" ] && return 0
    schedule_due "$name" "$at"
}

# schedule_seed NAME HHMM, for install.sh: with no record yet (a first install, or one
# from before this schedule), counts NAME's latest slot as run, so installing does not
# set off a catch-up run of a slot the old calendar schedule already ran.
schedule_seed() {
    [ -e "$SCHEDULE_STATE/$1.started" ] && return 0
    schedule_read_slot "$1" "$2" || return 2
    # done first: if writing started then fails, there is still no started record, so
    # the next install seeds again rather than leave a run that never finishes.
    schedule_mark "$1" "done" && schedule_mark "$1" "started"
}
