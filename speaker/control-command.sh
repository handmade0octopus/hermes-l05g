#!/bin/sh
# Executed by `nc -l -p $HERMES_CONTROL_PORT -e .../control-command.sh`.
# Wire format: "<TOKEN> <COMMAND>[ <ARG>]\n". Stdout goes back to the TCP peer.
# PLAY and STATUS run asynchronously in a background subshell and send a separate
# completion callback to server port HERMES_CALLBACK_PORT.
#
# Music/voice arbitration hooks (via music-voice.sh; all non-fatal):
#  - SESSION / FOLLOWUP / TIMEOUT: pause (VOICE START), chime, resume with returned gen.
#  - WHITE / IDLE: resume voice (VOICE END without gen).
#  - CHIME1 (ARMED) / CHIME2 (BUSY): pause and leave VOICE active while listening/thinking
#    so AUTO cannot drive the DAC and music does not resume mid-interaction.
BASE="${HERMES_BASE_DIR:-/data/hermes}"
# shellcheck source=hermes-env.sh
. "$BASE/hermes-env.sh"
TMP_DIR="${HERMES_TMP_DIR:-/tmp}"
BUSYBOX="${HERMES_BUSYBOX:-/sbin/busybox}"
CLIENT="$BASE/hermes-control-armhf"

if [ ! -r "$HERMES_TOKEN_FILE" ]; then
  echo "Token file not readable" >&2
  exit 1
fi
TOKEN="$(cat "$HERMES_TOKEN_FILE")"
read -r AUTH COMMAND ARG
if [ -z "$TOKEN" ] || [ "$AUTH" != "$TOKEN" ] || [ -z "$COMMAND" ]; then
  exit 1
fi

# Non-fatal music-voice helpers (never let a music hook failure break LED/chime flow).
mv_pause() {
  MV_OUT=$(sh "$BASE/music-voice.sh" pause 2>/dev/null || true)
  MV_GEN=${MV_OUT#voice_gen=}
  case "$MV_GEN" in ''|*[!0-9]*) MV_GEN="" ;; esac
}

mv_resume_gen() {
  if [ -n "${1:-}" ]; then
    sh "$BASE/music-voice.sh" resume "$1" >/dev/null 2>&1 || true
  else
    sh "$BASE/music-voice.sh" resume >/dev/null 2>&1 || true
  fi
}

mv_resume_plain() {
  sh "$BASE/music-voice.sh" resume >/dev/null 2>&1 || true
}

mv_pause_quiet() {
  sh "$BASE/music-voice.sh" pause >/dev/null 2>&1 || true
}

mv_atomic() {
  if [ -x "$BUSYBOX" ]; then
    "$BUSYBOX" mv -f "$1" "$2" 2>/dev/null && return 0
  fi
  mv -f "$1" "$2"
}

case "$COMMAND" in
  SESSION)
    mv_pause
    sh "$BASE/led.sh" white
    sh "$BASE/display-control.sh" set CLOCK 0
    aplay -q -D "$HERMES_ALSA_PLAYBACK_DEVICE" "$BASE/chime-session.wav"
    mv_resume_gen "$MV_GEN"
    ;;
  WHITE)
    sh "$BASE/led.sh" white
    sh "$BASE/display-control.sh" set CLOCK 0
    mv_resume_plain
    ;;
  CHIME1)
    mv_pause_quiet
    sh "$BASE/led.sh" red
    sh "$BASE/display-control.sh" set ARMED "$(( $(date +%s) + 20 ))"
    aplay -q -D "$HERMES_ALSA_PLAYBACK_DEVICE" "$BASE/chime-armed.wav"
    ;;
  CHIME2)
    mv_pause_quiet
    sh "$BASE/led.sh" blue
    sh "$BASE/display-control.sh" set BUSY "$(date +%s)"
    aplay -q -D "$HERMES_ALSA_PLAYBACK_DEVICE" "$BASE/chime-accepted.wav"
    ;;
  IDLE)
    sh "$BASE/led.sh" off
    sh "$BASE/display-control.sh" set CLOCK 0
    mv_resume_plain
    ;;
  FOLLOWUP)
    mv_pause
    sh "$BASE/led.sh" red
    sh "$BASE/display-control.sh" set ARMED "$(( $(date +%s) + 10 ))"
    aplay -q -D "$HERMES_ALSA_PLAYBACK_DEVICE" "$BASE/chime-followup.wav"
    mv_resume_gen "$MV_GEN"
    ;;
  TIMEOUT)
    mv_pause
    sh "$BASE/led.sh" off
    sh "$BASE/display-control.sh" set CLOCK 0
    aplay -q -D "$HERMES_ALSA_PLAYBACK_DEVICE" "$BASE/chime-timeout.wav"
    mv_resume_gen "$MV_GEN"
    ;;
  MUTE)
    if [ "$ARG" = "TOGGLE" ]; then
      "$CLIENT" MUTE TOGGLE
    else
      "$CLIENT" MUTE SET "$ARG"
    fi
    ;;
  VOLUME_UP)
    "$CLIENT" VOLUME UP
    ;;
  VOLUME_DOWN)
    "$CLIENT" VOLUME DOWN
    ;;
  VOLUME_SET)
    "$CLIENT" VOLUME SET "$ARG"
    ;;
  VOLUME_GET)
    "$CLIENT" STATUS
    ;;
  MUSIC_VOLUME_SET)
    "$CLIENT" MUSIC SET "$ARG"
    ;;
  MUSIC_VOLUME_UP)
    "$CLIENT" MUSIC UP
    ;;
  MUSIC_VOLUME_DOWN)
    "$CLIENT" MUSIC DOWN
    ;;
  TEXT)
    # ARG = "<seconds> <text words...>"
    set -f
    # shellcheck disable=SC2086 # intentional whitespace split of "<seconds> <text>" (globbing off)
    set -- $ARG
    set +f
    "$CLIENT" DISPLAY TEXT "$@"
    ;;
  DISPLAY_RAW)
    # ARG = "<seconds> <m0> <m1> <m2> <m3>"
    set -f
    # shellcheck disable=SC2086 # intentional whitespace split of raw mask list (globbing off)
    set -- $ARG
    set +f
    "$CLIENT" DISPLAY RAW "$@"
    ;;
  VOLUME)
    # Legacy remote AUTO candidate only; use VOLUME_SET for manual/AUTO mode.
    sh "$BASE/volume-guard.sh" set-auto "$ARG"
    ;;
  PLAY|STATUS)
    if [ -z "$HERMES_SERVER_IP" ]; then
      echo "HERMES_SERVER_IP is not set" >&2
      exit 1
    fi
    case "$ARG" in
      ''|*[!0-9A-Za-z-]*)
        echo "Invalid result id" >&2
        exit 2
        ;;
    esac
    # Play asynchronously so port 8767 keeps accepting VOLUME/MUTE commands during speech.
    # Only signal PIDs that still belong to the expected process (PID-reuse safe).
    WTOKEN=""
    if [ -r /proc/sys/kernel/random/uuid ]; then
      IFS= read -r WTOKEN < /proc/sys/kernel/random/uuid 2>/dev/null || WTOKEN=""
    fi
    if [ -z "$WTOKEN" ]; then
      WTOKEN="w-$(date +%s)-$$"
    fi
    printf '%s\n' "$WTOKEN" > "$TMP_DIR/hermes-play-worker.token.tmp.$$"
    mv_atomic "$TMP_DIR/hermes-play-worker.token.tmp.$$" "$TMP_DIR/hermes-play-worker.token"

    OLDA=""
    if [ -f "$TMP_DIR/hermes-aplay.pid" ]; then
      OLDA=$(cat "$TMP_DIR/hermes-aplay.pid" 2>/dev/null || true)
    fi
    case "$OLDA" in ''|*[!0-9]*) OLDA="" ;; esac
    if [ -n "$OLDA" ] && [ "$OLDA" != "$$" ] && [ -r "/proc/$OLDA/cmdline" ]; then
      if tr '\000' ' ' < "/proc/$OLDA/cmdline" 2>/dev/null | grep -q 'aplay'; then
        kill "$OLDA" 2>/dev/null || true
      fi
    fi
    OLDW=""
    if [ -f "$TMP_DIR/hermes-play-worker.pid" ]; then
      OLDW=$(cat "$TMP_DIR/hermes-play-worker.pid" 2>/dev/null || true)
    fi
    case "$OLDW" in ''|*[!0-9]*) OLDW="" ;; esac
    if [ -n "$OLDW" ] && [ "$OLDW" != "$$" ] && [ -r "/proc/$OLDW/cmdline" ]; then
      if tr '\000' ' ' < "/proc/$OLDW/cmdline" 2>/dev/null | grep -q 'control-command.sh'; then
        kill "$OLDW" 2>/dev/null || true
      fi
    fi
    # Remove orphaned reply WAVs from superseded workers (busybox ash does not run
    # trap 0 on SIGTERM default termination, so a killed worker can leave its $OUT).
    rm -f "$TMP_DIR"/hermes-reply-*.wav
    (
      APID=""
      VGEN=""
      OUT="$TMP_DIR/hermes-reply-$$.wav"
      rm -f "$OUT"
      # shellcheck disable=SC2317 # invoked via `trap cleanup_play 0` inside subshell
      cleanup_play() {
        if [ -n "$APID" ] && [ "$(cat "$TMP_DIR/hermes-aplay.pid" 2>/dev/null)" = "$APID" ]; then
          kill "$APID" 2>/dev/null || true
          rm -f "$TMP_DIR/hermes-aplay.pid"
        fi
        # Only the newest PLAY/STATUS worker (matching token) may release voice and
        # resume music; stale workers never unpause over a newer chime/TTS. Also
        # generation-guarded via VGEN (daemon ignores stale VOICE END <gen>).
        if [ "$(cat "$TMP_DIR/hermes-play-worker.token" 2>/dev/null)" = "$WTOKEN" ]; then
          rm -f "$TMP_DIR/hermes-play-worker.pid"
          if [ -n "$VGEN" ]; then
            sh "$BASE/music-voice.sh" resume "$VGEN" >/dev/null 2>&1 || true
          else
            sh "$BASE/music-voice.sh" resume >/dev/null 2>&1 || true
          fi
        fi
        rm -f "$OUT"
      }
      # Busybox ash on L05G supports EXIT trap (0) only; pair it with explicit exit 0.
      trap 'cleanup_play' 0

      VGEN=$(sh "$BASE/music-voice.sh" pause 2>/dev/null || true)
      VGEN=${VGEN#voice_gen=}
      case "$VGEN" in ''|*[!0-9]*) VGEN="" ;; esac
      sh "$BASE/led.sh" green
      sh "$BASE/display-control.sh" set PLAY "$(date +%s)"
      played=0
      attempt=0
      while [ "$attempt" -lt 3 ]; do
        attempt=$((attempt + 1))
        rm -f "$OUT"
        if curl -fsS --max-time 40 \
          -H "Authorization: Bearer $TOKEN" \
          "http://$HERMES_SERVER_IP:$HERMES_BRIDGE_HTTP_PORT/v1/audio/result/$ARG" \
          -o "$OUT" && [ -s "$OUT" ]; then
          aplay -q -D "$HERMES_ALSA_PLAYBACK_DEVICE" "$OUT" &
          APID=$!
          echo "$APID" > "$TMP_DIR/hermes-aplay.pid"
          if wait "$APID"; then
            played=1
            rm -f "$TMP_DIR/hermes-aplay.pid"
            APID=""
            break
          fi
          rm -f "$TMP_DIR/hermes-aplay.pid"
          APID=""
        fi
        sleep 1
      done
      if [ "$played" -eq 1 ]; then
        echo "$TOKEN $COMMAND" | "$BUSYBOX" nc "$HERMES_SERVER_IP" "$HERMES_CALLBACK_PORT" || true
      else
        echo "$TOKEN ERROR" | "$BUSYBOX" nc "$HERMES_SERVER_IP" "$HERMES_CALLBACK_PORT" || true
      fi
      # 1 s handoff grace for server next state (FOLLOWUP/WHITE/IDLE arriving via 8767):
      # background only, port 8767 is never blocked by this sleep. Then explicit exit 0
      # so cleanup_play() (generation-guarded VOICE END + temp WAV cleanup) always runs
      # on busybox ash (which does not run EXIT traps at natural subshell end).
      sleep 1
      exit 0
    ) </dev/null >"$TMP_DIR/hermes-play.log" 2>&1 &
    echo $! > "$TMP_DIR/hermes-play-worker.pid"
    ;;
  *)
    echo "Unknown control command" >&2
    exit 2
    ;;
esac
exit 0
