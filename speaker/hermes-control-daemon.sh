#!/bin/sh
# Supervisor for the single C++ Hermes button/display/volume daemon.
BASE="${HERMES_BASE_DIR:-/data/hermes}"
# shellcheck source=hermes-env.sh
. "$BASE/hermes-env.sh"
export HERMES_BASE_DIR="$BASE"
export HERMES_TMP_DIR="${HERMES_TMP_DIR:-/tmp}"

CLIENT="$BASE/hermes-control-armhf"
PIDFILE="$BASE/hermes-control-daemon.pid"
export HERMES_CONTROL_SOCKET="${HERMES_CONTROL_SOCKET:-$HERMES_TMP_DIR/hermes-control.sock}"
SOCKET="$HERMES_CONTROL_SOCKET"
LOG="$HERMES_TMP_DIR/hermes-control-daemon.log"

cmdline() {
  tr '\000' ' ' 2>/dev/null < "/proc/$1/cmdline" || true
}

alive() {
  [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null || return 1
  cmd=$(cmdline "$(cat "$PIDFILE")")
  case "$cmd" in
    *'hermes-control-armhf --daemon'*) return 0 ;;
    *) return 1 ;;
  esac
}

stop_pidfile() {
  file="$1"
  expected="$2"
  expected2="${3:-}"
  [ -f "$file" ] || return 0
  pid=$(cat "$file")
  cmd=$(cmdline "$pid")
  matched=0
  case "$cmd" in *"$expected"*) matched=1 ;; esac
  if [ -n "$expected2" ]; then
    case "$cmd" in *"$expected2"*) matched=1 ;; esac
  fi
  if [ "$matched" = 1 ] && [ "$pid" != "$$" ]; then kill "$pid" 2>/dev/null || true; fi
  rm -f "$file"
}

# Clean up leftover listeners from pre-daemon versions (by pidfile AND cmdline).
stop_legacy() {
  stop_pidfile "$BASE/mute-input.pid" 'input-key-listener-armhf /dev/input/event0 116' 'mute-guard.sh input'
  stop_pidfile "$BASE/night-input2.pid" 'input-key-listener-armhf /dev/input/event2 139' 'night-guard.sh input 2'
  stop_pidfile "$BASE/volume-up.pid" 'input-key-listener-armhf /dev/input/event2 115'
  stop_pidfile "$BASE/volume-down.pid" 'input-key-listener-armhf /dev/input/event2 114'
  stop_pidfile "$BASE/display.pid" 'display-loop.sh'
}

ensure() {
  if alive; then
    pid=$(cat "$PIDFILE")
    cmd=$(cmdline "$pid")
    case "$cmd" in
      *'--no-input'*)
        kill "$pid" 2>/dev/null || true
        sleep 1
        rm -f "$PIDFILE" "$SOCKET"
        ;;
      *) return 0 ;;
    esac
  fi
  stop_legacy
  "$CLIENT" --daemon >> "$LOG" 2>&1 &
  echo $! > "$PIDFILE"
  count=0
  while ! "$CLIENT" PING >/dev/null 2>&1; do
    count=$((count + 1))
    if [ "$count" -gt 50 ]; then
      echo 'Hermes control daemon did not start' >&2
      return 1
    fi
    sleep 0.1
  done
}

case "${1:-status}" in
  ensure) ensure ;;
  status)
    if alive; then echo "daemon=running pid=$(cat "$PIDFILE")"; "$CLIENT" STATUS; else echo 'daemon=stopped'; exit 1; fi
    ;;
  stop)
    if alive; then kill "$(cat "$PIDFILE")" 2>/dev/null || true; fi
    rm -f "$PIDFILE" "$SOCKET"
    ;;
  *) echo 'Usage: hermes-control-daemon.sh ensure|status|stop' >&2; exit 2 ;;
esac
