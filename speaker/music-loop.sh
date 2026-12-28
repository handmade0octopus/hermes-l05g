#!/bin/sh
# Tokenized listener loop for local music control on HERMES_MUSIC_CTRL_PORT (default 8770).
# Never touches port 8767 / control-loop.sh. Also runs ONE lightweight background
# deferred-music supervisor (~1 s tick) guarded by an atomic mkdir lock so repeated
# music-loop.sh invocations never duplicate supervisors. The supervisor exits as
# soon as its parent music-loop.sh dies.
BASE="${HERMES_BASE_DIR:-/data/hermes}"
if [ -r "$BASE/hermes-env.sh" ]; then
  # shellcheck source=hermes-env.sh
  . "$BASE/hermes-env.sh"
fi

TMP_DIR="${HERMES_TMP_DIR:-/tmp}"
BUSYBOX="${HERMES_BUSYBOX:-/sbin/busybox}"
ERROR="$TMP_DIR/hermes-music-ctrl-error.log"
WLOCK="$TMP_DIR/hermes-music-loop-watch.lock"
DEFER_FILE="$TMP_DIR/hermes-music-deferred"
LOOP_PID=$$

case "$HERMES_MUSIC_CTRL_PORT" in
  ''|*[!0-9]*) echo "Invalid HERMES_MUSIC_CTRL_PORT: $HERMES_MUSIC_CTRL_PORT" >&2; exit 2 ;;
esac
if [ "$HERMES_MUSIC_CTRL_PORT" -lt 1 ] || [ "$HERMES_MUSIC_CTRL_PORT" -gt 65535 ]; then
  echo "Invalid HERMES_MUSIC_CTRL_PORT: $HERMES_MUSIC_CTRL_PORT" >&2
  exit 2
fi

# Acquire mkdir lock, reclaiming it only if its recorded owner PID is dead.
acquire_watch_lock() {
  if mkdir "$WLOCK" 2>/dev/null; then
    return 0
  fi
  opid=""
  if [ -f "$WLOCK/owner" ]; then
    opid=$(cat "$WLOCK/owner" 2>/dev/null || true)
  fi
  case "$opid" in
    ''|*[!0-9]*) return 1 ;;
  esac
  if ! kill -0 "$opid" 2>/dev/null; then
    rm -f "$WLOCK/owner" 2>/dev/null || true
    if rmdir "$WLOCK" 2>/dev/null; then
      if mkdir "$WLOCK" 2>/dev/null; then
        return 0
      fi
    fi
  fi
  return 1
}

if acquire_watch_lock; then
  (
    # Busybox ash on L05G: EXIT trap (0) + explicit exit 0 only.
    trap 'rm -f "$WLOCK/owner" 2>/dev/null; rmdir "$WLOCK" 2>/dev/null || true' 0
    echo "$LOOP_PID" > "$WLOCK/owner" 2>/dev/null || true
    while true; do
      kill -0 "$LOOP_PID" 2>/dev/null || break
      if [ -f "$DEFER_FILE" ] && [ -f "$BASE/music-deferred-check.sh" ]; then
        sh "$BASE/music-deferred-check.sh" >/dev/null 2>&1 || true
      fi
      sleep 1
    done
    rm -f "$WLOCK/owner" 2>/dev/null || true
    rmdir "$WLOCK" 2>/dev/null || true
    exit 0
  ) </dev/null >/dev/null 2>&1 &
fi

while true; do
  "$BUSYBOX" nc -l -p "$HERMES_MUSIC_CTRL_PORT" -e "$BASE/music-control.sh" 2>"$ERROR"
  status=$?
  if [ "$status" -ne 0 ] && [ -s "$ERROR" ]; then
    sleep 1
  fi
done
