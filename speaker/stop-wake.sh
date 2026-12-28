#!/bin/sh
# Stop Hermes PCM streaming and TCP control listener (leaves the C++ control
# daemon running so physical mute/volume buttons and clock keep working).
BASE="${HERMES_BASE_DIR:-/data/hermes}"
# shellcheck source=hermes-env.sh
. "$BASE/hermes-env.sh"

sh "$BASE/led.sh" off || true

NC_LISTEN_MATCH="nc -l -p "
NC_STREAM_MATCH=""
NC_MUSIC_STREAM_MATCH=""
if [ -n "$HERMES_SERVER_IP" ]; then
  NC_STREAM_MATCH="nc $HERMES_SERVER_IP $HERMES_BRIDGE_PCM_PORT"
  NC_MUSIC_STREAM_MATCH="nc $HERMES_SERVER_IP $HERMES_MUSIC_STREAM_PORT"
fi

# Cleanly stop a verified music-loop.sh from its pidfile first (never trust bare PID).
if [ -f "$BASE/music-loop.pid" ]; then
  MPID=$(cat "$BASE/music-loop.pid" 2>/dev/null || true)
  case "$MPID" in
    ''|*[!0-9]*) ;;
    *)
      if [ "$MPID" != "$$" ] && [ "$MPID" != "$PPID" ] && [ -r "/proc/$MPID/cmdline" ]; then
        if tr '\000' ' ' < "/proc/$MPID/cmdline" 2>/dev/null | grep -q 'music-loop\.sh'; then
          kill "$MPID" 2>/dev/null || true
        fi
      fi
      ;;
  esac
fi

for PROC in /proc/[0-9]*; do
  pid="${PROC##*/}"
  case "$pid" in
    ''|*[!0-9]*) continue ;;
  esac
  if [ "$pid" = "$$" ] || [ "$pid" = "$PPID" ]; then continue; fi
  CMD=$(tr '\000' ' ' 2>/dev/null < "$PROC/cmdline" || true)
  [ -n "$CMD" ] || continue
  match=0
  case "$CMD" in
    *control-loop.sh*|*stream-mic.sh*|*auto-volume-local-armhf*) match=1 ;;
  esac
  case "$CMD" in
    *"$NC_LISTEN_MATCH"*control-command.sh*) match=1 ;;
  esac
  # Music control loop / listener / stream only; never matches control-loop.sh,
  # stream-mic.sh, arecord or chime/TTS aplay (which have .wav, not -t raw).
  case "$CMD" in
    *music-loop.sh*|*music-control.sh*|*music-stream-run.sh*) match=1 ;;
  esac
  case "$CMD" in
    *"aplay -q -D "*"-t raw -f S16_LE -r 48000 -c 2"*) match=1 ;;
  esac
  if [ -n "$NC_STREAM_MATCH" ]; then
    case "$CMD" in
      *"$NC_STREAM_MATCH"*) match=1 ;;
    esac
  fi
  if [ -n "$NC_MUSIC_STREAM_MATCH" ]; then
    case "$CMD" in
      *"$NC_MUSIC_STREAM_MATCH"*) match=1 ;;
    esac
  fi
  if [ "$match" -eq 1 ]; then
    kill -9 "$pid" 2>/dev/null || true
  fi
done

sleep 1
killall arecord 2>/dev/null || true
sleep 1
killall -9 arecord 2>/dev/null || true

if [ -r /proc/asound/card0/pcm3c/sub0/status ]; then
  OWNER=$(sed -n 's/^owner_pid *: *//p' /proc/asound/card0/pcm3c/sub0/status 2>/dev/null || true)
  case "$OWNER" in
    ''|*[!0-9]*) ;;
    *) if [ "$OWNER" != "$$" ]; then kill -9 "$OWNER" 2>/dev/null || true; fi ;;
  esac
fi
rm -f "$BASE/control.pid" "$BASE/stream.pid" "$BASE/music-loop.pid"
