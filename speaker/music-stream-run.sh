#!/bin/sh
# Runs one music PCM session from the Hermes server to the speaker DAC.
# Managed by music-control.sh (spawned via setsid in its own session/process group).
# Payload on HERMES_MUSIC_STREAM_PORT is raw S16_LE 48 kHz stereo PCM (no token header).
BASE="${HERMES_BASE_DIR:-/data/hermes}"
if [ -r "$BASE/hermes-env.sh" ]; then
  # shellcheck source=hermes-env.sh
  . "$BASE/hermes-env.sh"
fi

BUSYBOX="${HERMES_BUSYBOX:-/sbin/busybox}"
HERMES_MUSIC_STREAM_PORT="${HERMES_MUSIC_STREAM_PORT:-8794}"
HERMES_ALSA_PLAYBACK_DEVICE="${HERMES_ALSA_PLAYBACK_DEVICE:-hw:0,2}"

if [ -z "$HERMES_SERVER_IP" ]; then
  echo "HERMES_SERVER_IP is not set; cannot start music stream" >&2
  exit 1
fi

case "$HERMES_MUSIC_STREAM_PORT" in
  ''|*[!0-9]*) echo "Invalid HERMES_MUSIC_STREAM_PORT: $HERMES_MUSIC_STREAM_PORT" >&2; exit 2 ;;
esac

"$BUSYBOX" nc "$HERMES_SERVER_IP" "$HERMES_MUSIC_STREAM_PORT" | aplay -q -D "$HERMES_ALSA_PLAYBACK_DEVICE" -t raw -f S16_LE -r 48000 -c 2
