#!/bin/sh
# Start Hermes speaker runtime (control daemon, night gate, TCP control, mic stream,
# and optionally the tokenized music control listener when HERMES_MUSIC_ENABLED != 0).
BASE="${HERMES_BASE_DIR:-/data/hermes}"
# shellcheck source=hermes-env.sh
. "$BASE/hermes-env.sh"
export HERMES_BASE_DIR="$BASE"
TMP_DIR="${HERMES_TMP_DIR:-/tmp}"
BUSYBOX="${HERMES_BUSYBOX:-/sbin/busybox}"

sh "$BASE/night-guard.sh" ensure-daemons
# Stop stock mic/audio services and prepare ALSA before any night-gate exit so
# stock services never own PCM even when the night gate is closed.
sh "$BASE/prepare-audio.sh"
"$BASE/hermes-control-armhf" DISPLAY CLOCK || true

if ! sh "$BASE/night-guard.sh" allowed; then
  sh "$BASE/stop-wake.sh"
  exit 0
fi

sh "$BASE/led.sh" off
sh "$BASE/stop-wake.sh"
sh "$BASE/control-loop.sh" &
echo $! > "$BASE/control.pid"

# Singleton music-loop.sh (port HERMES_MUSIC_CTRL_PORT): never start a duplicate.
music_loop_running() {
  # 1. Check pidfile with /proc/<pid>/cmdline verification.
  if [ -f "$BASE/music-loop.pid" ]; then
    mpid=$(cat "$BASE/music-loop.pid" 2>/dev/null || true)
    case "$mpid" in
      ''|*[!0-9]*) ;;
      *)
        if [ "$mpid" != "$$" ] && [ -r "/proc/$mpid/cmdline" ]; then
          if tr '\000' ' ' < "/proc/$mpid/cmdline" 2>/dev/null | grep -q 'music-loop\.sh'; then
            return 0
          fi
        fi
        ;;
    esac
  fi
  # 2. Fallback single busybox ps snapshot for a music-loop.sh started without pidfile.
  "$BUSYBOX" ps -o pid,args 2>/dev/null | while IFS= read -r M_LINE; do
    case "$M_LINE" in
      *start-wake.sh*|*stop-wake.sh*|*"ps -o "*) continue ;;
      *music-loop.sh*)
        M_REST=${M_LINE#"${M_LINE%%[! ]*}"}
        M_PID=${M_REST%% *}
        case "$M_PID" in ''|*[!0-9]*) continue ;; esac
        if [ "$M_PID" != "$$" ] && [ "$M_PID" != "$PPID" ]; then
          echo found
          break
        fi
        ;;
    esac
  done | grep -q found
}

if [ "$HERMES_MUSIC_ENABLED" != "0" ] && [ -f "$BASE/music-loop.sh" ]; then
  if ! music_loop_running; then
    sh "$BASE/music-loop.sh" >>"$TMP_DIR/hermes-music-loop.log" 2>&1 &
    MLPID=$!
    printf '%s\n' "$MLPID" > "$BASE/music-loop.pid.tmp.$$"
    if [ -x "$BUSYBOX" ] && "$BUSYBOX" mv -f "$BASE/music-loop.pid.tmp.$$" "$BASE/music-loop.pid" 2>/dev/null; then
      :
    else
      mv -f "$BASE/music-loop.pid.tmp.$$" "$BASE/music-loop.pid"
    fi
  fi
else
  rm -f "$BASE/music-loop.pid"
fi

if [ ! -f "$BASE/mic-muted" ]; then
  sh "$BASE/stream-mic.sh" &
  echo $! > "$BASE/stream.pid"
else
  sh "$BASE/led.sh" orange
fi
exit 0
