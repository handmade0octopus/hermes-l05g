#!/bin/sh
# Called from control-command.sh before/after speaker sounds so music never occupies
# the playback DAC during chimes or Hermes speech, and DAC uses voice volume while
# VOICE owns the speaker. Fast and non-fatal: ALWAYS exits 0 and never hangs.
#   music-voice.sh pause          -> VOICE START in daemon + local music stream stop
#                                    + non-fatal HTTP POST /api/voice/pause to server.
#                                    Prints "voice_gen=<N>" on stdout (empty if unknown).
#                                    Never clears deferred-start marker.
#   music-voice.sh resume [gen]   -> VOICE END [gen] in daemon (generation-safe: a stale
#                                    resume never ends a newer chime/TTS). Proceeds only
#                                    when daemon confirms voice=0; then runs local
#                                    deferred check and non-fatal HTTP /api/voice/resume.
BASE="${HERMES_BASE_DIR:-/data/hermes}"
if [ -r "$BASE/hermes-env.sh" ]; then
  # shellcheck source=hermes-env.sh
  . "$BASE/hermes-env.sh"
fi
export HERMES_BASE_DIR="$BASE"
TMP_DIR="${HERMES_TMP_DIR:-/tmp}"
BUSYBOX="${HERMES_BUSYBOX:-/sbin/busybox}"
SERVER_IP="$HERMES_SERVER_IP"
PLAYBACK_DEV="${HERMES_ALSA_PLAYBACK_DEVICE:-hw:0,2}"
MUSIC_STREAM_PORT="${HERMES_MUSIC_STREAM_PORT:-8794}"
MUSIC_HTTP_PORT="${HERMES_MUSIC_HTTP_PORT:-8795}"
ACTION="${1:-}"
CLIENT="$BASE/hermes-control-armhf"
DEFER_FILE="$TMP_DIR/hermes-music-deferred"
PGID_FILE="$TMP_DIR/hermes-music.pgid"
RAW_APLAY_MATCH="aplay -q -D $PLAYBACK_DEV -t raw -f S16_LE -r 48000 -c 2"
NC_STREAM_MATCH=""
if [ -n "$SERVER_IP" ]; then
  NC_STREAM_MATCH="nc $SERVER_IP $MUSIC_STREAM_PORT"
fi

field_from() {
  case " $1 " in
    *" $2="*) F_REST=${1#* $2=}; printf '%s' "${F_REST%% *}" ;;
  esac
}

local_stop_music() {
  # ONE `busybox ps` snapshot; matches only music stream argv, never arecord,
  # never control-loop.sh/8767, never TTS/chime *.wav aplay. Keeps deferred marker.
  if [ -f "$PGID_FILE" ]; then
    PGID=$(cat "$PGID_FILE" 2>/dev/null || true)
    case "$PGID" in
      ''|*[!0-9]*) ;;
      *)
        if [ "$PGID" -gt 1 ] && [ "$PGID" != "$$" ] && [ "$PGID" != "$PPID" ]; then
          kill -9 -"$PGID" 2>/dev/null || true
        fi
        ;;
    esac
    rm -f "$PGID_FILE"
  fi
  "$BUSYBOX" ps -o pid,args 2>/dev/null | while IFS= read -r L_LINE; do
    case "$L_LINE" in
      *music-control.sh*|*music-voice.sh*|*music-deferred-check.sh*|*music-loop.sh*) continue ;;
      *control-loop.sh*|*stream-mic.sh*|*auto-volume-local*|*arecord*|*"ps -o "*) continue ;;
    esac
    L_MATCH=0
    case "$L_LINE" in
      *music-stream-run.sh*) L_MATCH=1 ;;
      *"$RAW_APLAY_MATCH"*) L_MATCH=1 ;;
    esac
    if [ "$L_MATCH" -eq 0 ] && [ -n "$NC_STREAM_MATCH" ]; then
      case "$L_LINE" in
        *"$NC_STREAM_MATCH"*) L_MATCH=1 ;;
      esac
    fi
    if [ "$L_MATCH" -eq 1 ]; then
      L_REST=${L_LINE#"${L_LINE%%[! ]*}"}
      L_PID=${L_REST%% *}
      case "$L_PID" in ''|*[!0-9]*) continue ;; esac
      if [ "$L_PID" != "$$" ] && [ "$L_PID" != "$PPID" ]; then
        kill -9 "$L_PID" 2>/dev/null || true
      fi
    fi
  done
}

TOKEN=""
if [ -r "$HERMES_TOKEN_FILE" ]; then
  TOKEN=$(cat "$HERMES_TOKEN_FILE" 2>/dev/null || true)
fi

case "$ACTION" in
  pause)
    RESP=$("$CLIENT" VOICE START 2>/dev/null || true)
    GEN=$(field_from "$RESP" voice_gen)
    case "$GEN" in ''|*[!0-9]*) GEN="" ;; esac
    # Stop music locally on the speaker FIRST (~50 ms, frees DAC immediately), then
    # inform the server HTTP service (non-fatal, 1 s timeout, skipped if IP unset).
    local_stop_music
    if [ -n "$SERVER_IP" ]; then
      curl -fsS --max-time 1 -X POST \
        -H "Authorization: Bearer $TOKEN" \
        "http://$SERVER_IP:$MUSIC_HTTP_PORT/api/voice/pause" >/dev/null 2>&1 || true
    fi
    local_stop_music
    if [ -n "$GEN" ]; then
      echo "voice_gen=$GEN"
    fi
    ;;
  resume)
    GEN="${2:-}"
    GEN=${GEN#voice_gen=}
    case "$GEN" in
      ''|*[!0-9]*)
        RESP=$("$CLIENT" VOICE END 2>/dev/null || true)
        ;;
      *)
        RESP=$("$CLIENT" VOICE END "$GEN" 2>/dev/null || true)
        ;;
    esac
    VOICE_STATE=$(field_from "$RESP" voice)
    if [ "$VOICE_STATE" != "0" ]; then
      # Confirm with daemon STATUS (stale resume gen or non-STATUS reply).
      ST=$("$CLIENT" STATUS 2>/dev/null || true)
      VOICE_STATE=$(field_from "$ST" voice)
    fi
    if [ "$VOICE_STATE" != "0" ]; then
      # Voice still active (or unconfirmed): never start/resume music during voice=1.
      exit 0
    fi
    # Daemon confirmed voice=0. Start deferred local stream even if server HTTP fails
    # or HERMES_SERVER_IP is unset; then best-effort server HTTP voice resume.
    if [ -f "$DEFER_FILE" ] && [ -f "$BASE/music-deferred-check.sh" ]; then
      sh "$BASE/music-deferred-check.sh" >/dev/null 2>&1 || true
    fi
    if [ -n "$SERVER_IP" ]; then
      curl -fsS --max-time 1 -X POST \
        -H "Authorization: Bearer $TOKEN" \
        "http://$SERVER_IP:$MUSIC_HTTP_PORT/api/voice/resume" >/dev/null 2>&1 || true
    fi
    ;;
esac
exit 0
