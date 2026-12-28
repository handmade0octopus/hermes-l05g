#!/bin/sh
# One-shot deferred music start check (used by music-voice.sh resume, music-loop.sh
# supervisor and the singleton background watcher spawned by music-control.sh).
#
# Starts deferred music ONLY when ALL of these hold:
#   1. $TMP_DIR/hermes-music-deferred marker exists,
#   2. C++ daemon STATUS confirms voice=0 (never start during voice=1 or unknown voice),
#   3. C++ daemon STATUS confirms music_active=1 (if music_active=0, stale marker removed).
# Actual start is delegated to music-control.sh DEFER_START via tokenized stdin pipe,
# which re-checks marker + daemon voice=0/music_active=1 inside the single mkdir lock
# and verifies music_stream_running() before spawning a single music-stream-run.sh.
BASE="${HERMES_BASE_DIR:-/data/hermes}"
if [ -r "$BASE/hermes-env.sh" ]; then
  # shellcheck source=hermes-env.sh
  . "$BASE/hermes-env.sh"
fi
export HERMES_BASE_DIR="$BASE"
TMP_DIR="${HERMES_TMP_DIR:-/tmp}"
CLIENT="$BASE/hermes-control-armhf"
DEFER_FILE="$TMP_DIR/hermes-music-deferred"

field_from() {
  case " $1 " in
    *" $2="*) F_REST=${1#* $2=}; printf '%s' "${F_REST%% *}" ;;
  esac
}

if [ ! -f "$DEFER_FILE" ]; then
  exit 0
fi

ST=$("$CLIENT" STATUS 2>/dev/null || true)
V=$(field_from "$ST" voice)
MA=$(field_from "$ST" music_active)

if [ "$MA" = "0" ]; then
  rm -f "$DEFER_FILE"
  exit 0
fi
if [ "$V" != "0" ] || [ "$MA" != "1" ]; then
  exit 0
fi

# Re-check marker still present right before invoking DEFER_START (STOP may have raced).
if [ ! -f "$DEFER_FILE" ]; then
  exit 0
fi

TOKEN=""
if [ -r "$HERMES_TOKEN_FILE" ]; then
  TOKEN=$(cat "$HERMES_TOKEN_FILE" 2>/dev/null || true)
fi
if [ -n "$TOKEN" ]; then
  printf '%s DEFER_START\n' "$TOKEN" | sh "$BASE/music-control.sh" >/dev/null 2>&1 || true
fi
exit 0
