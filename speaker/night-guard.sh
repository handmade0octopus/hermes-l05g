#!/bin/sh
# Optional night gate for the Hermes voice stream/control loop.
# Default HERMES_NIGHT_MODE="off": allowed() always succeeds (24/7 listening),
# matching current production behavior. With HERMES_NIGHT_MODE="schedule", voice
# is allowed outside [START_HOUR, END_HOUR) local time and inside the window only
# while a temporary grant in $BASE/night-until is still in the future.
set -u
BASE="${HERMES_BASE_DIR:-/data/hermes}"
# shellcheck source=hermes-env.sh
. "$BASE/hermes-env.sh"
TMP_DIR="${HERMES_TMP_DIR:-/tmp}"
OVERRIDE="$BASE/night-until"
SCHEDULE_PID="$BASE/night-schedule.pid"
LOG="$TMP_DIR/hermes-night-guard.log"

case "$HERMES_NIGHT_MODE" in
  off|schedule) ;;
  *) echo "Invalid HERMES_NIGHT_MODE: $HERMES_NIGHT_MODE (expected off or schedule)" >&2; exit 2 ;;
esac

valid_hour() {
  case "$1" in
    ''|*[!0-9]*) return 1 ;;
    *) [ "$1" -ge 0 ] && [ "$1" -le 23 ] ;;
  esac
}

if ! valid_hour "$HERMES_NIGHT_START_HOUR" || ! valid_hour "$HERMES_NIGHT_END_HOUR"; then
  echo "Night hours must be integers 0..23" >&2
  exit 2
fi
sh_num=${HERMES_NIGHT_START_HOUR#0}
eh_num=${HERMES_NIGHT_END_HOUR#0}
START_HOUR=$((sh_num))
END_HOUR=$((eh_num))

is_night() {
  hour=$(date +%H)
  hour=${hour#0}
  [ -n "$hour" ] || hour=0
  if [ "$START_HOUR" -eq "$END_HOUR" ]; then
    return 1
  elif [ "$START_HOUR" -gt "$END_HOUR" ]; then
    [ "$hour" -ge "$START_HOUR" ] || [ "$hour" -lt "$END_HOUR" ]
  else
    [ "$hour" -ge "$START_HOUR" ] && [ "$hour" -lt "$END_HOUR" ]
  fi
}

override_until() {
  if [ -f "$OVERRIDE" ]; then
    value=$(cat "$OVERRIDE" 2>/dev/null || true)
    case "$value" in
      ''|*[!0-9]*) printf '0\n' ;;
      *) printf '%s\n' "$value" ;;
    esac
  else
    printf '0\n'
  fi
}

allowed() {
  if [ "$HERMES_NIGHT_MODE" != "schedule" ]; then
    return 0
  fi
  if ! is_night; then
    return 0
  fi
  now=$(date +%s)
  until=$(override_until)
  [ "$until" -gt "$now" ]
}

pid_alive() {
  file="$1"
  expected="${2:-}"
  [ -f "$file" ] && kill -0 "$(cat "$file")" 2>/dev/null || return 1
  if [ -n "$expected" ]; then
    cmd=$(tr '\000' ' ' 2>/dev/null < "/proc/$(cat "$file")/cmdline" || true)
    case "$cmd" in
      *"$expected"*) return 0 ;;
      *) return 1 ;;
    esac
  fi
  return 0
}

stream_alive() {
  pid_alive "$BASE/stream.pid" stream-mic.sh
}

grant() {
  seconds="${1:-$HERMES_NIGHT_GRANT_SECONDS}"
  case "$seconds" in
    ''|*[!0-9]*) echo "Seconds must be numeric" >&2; return 2 ;;
  esac
  if ! is_night; then
    return 0
  fi
  now=$(date +%s)
  printf '%s\n' "$((now + seconds))" > "$OVERRIDE"
  printf '%s action button grant: %s seconds\n' "$(date)" "$seconds" >> "$LOG"
}

input_listener() {
  number="${1:-2}"
  exec "$BASE/input-key-listener-armhf" "/dev/input/event$number" 139 "$BASE/night-guard.sh" grant "$HERMES_NIGHT_GRANT_SECONDS"
}

ensure_daemons() {
  "$BASE/hermes-control-daemon.sh" ensure
  if ! pid_alive "$SCHEDULE_PID" 'night-guard.sh daemon'; then
    sh "$BASE/night-guard.sh" daemon >> "$LOG" 2>&1 &
    echo $! > "$SCHEDULE_PID"
  fi
}

stop_daemon() {
  if [ -f "$SCHEDULE_PID" ]; then
    pid=$(cat "$SCHEDULE_PID")
    if pid_alive "$SCHEDULE_PID" 'night-guard.sh' && [ "$pid" != "$$" ]; then
      cmd=$(tr '\000' ' ' 2>/dev/null < "/proc/$pid/cmdline" || true)
      case "$cmd" in *daemon*) kill "$pid" 2>/dev/null || true ;; esac
    fi
    rm -f "$SCHEDULE_PID"
  fi
}

daemon() {
  if allowed; then previous=1; else previous=0; fi
  while true; do
    sleep 5
    if allowed; then current=1; else current=0; fi
    if [ "$current" != "$previous" ]; then
      if [ "$current" = 1 ]; then
        if ! stream_alive; then
          printf '%s night gate opened\n' "$(date)" >> "$LOG"
          sh "$BASE/start-wake.sh"
        fi
      else
        printf '%s night gate closed\n' "$(date)" >> "$LOG"
        sh "$BASE/stop-wake.sh"
        killall aplay 2>/dev/null || true
        sh "$BASE/led.sh" off
        sh "$BASE/display-control.sh" set CLOCK 0
      fi
      previous=$current
    fi
  done
}

status() {
  if is_night; then night=1; else night=0; fi
  if allowed; then active=1; else active=0; fi
  printf 'night=%s allowed=%s now=%s override_until=%s mode=%s\n' "$night" "$active" "$(date +%s)" "$(override_until)" "$HERMES_NIGHT_MODE"
}

case "${1:-status}" in
  is-night) is_night ;;
  allowed) allowed ;;
  grant) grant "${2:-$HERMES_NIGHT_GRANT_SECONDS}" ;;
  input) input_listener "${2:-2}" ;;
  daemon) daemon ;;
  stop) stop_daemon ;;
  ensure-daemons) ensure_daemons ;;
  status) status ;;
  *) echo "Usage: night-guard.sh status|allowed|is-night|grant [seconds]|ensure-daemons|stop" >&2; exit 2 ;;
esac
