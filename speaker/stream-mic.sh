#!/bin/sh
# Continuous microphone PCM stream to the server bridge.
# Sends "<token>\n" first, then raw S32_LE PCM bytes unchanged.
# Local C++ AUTO volume taps one channel in the middle of the pipe and forwards
# every PCM byte unmodified to nc.
BASE="${HERMES_BASE_DIR:-/data/hermes}"
# shellcheck source=hermes-env.sh
. "$BASE/hermes-env.sh"
export HERMES_BASE_DIR="$BASE"

if [ -z "$HERMES_SERVER_IP" ]; then
  echo "HERMES_SERVER_IP is not set; edit ${HERMES_CONF:-$BASE/hermes-speaker.conf}" >&2
  exit 1
fi
if [ ! -r "$HERMES_TOKEN_FILE" ]; then
  echo "Token file not readable: $HERMES_TOKEN_FILE" >&2
  exit 1
fi

while true; do
  (
    cat "$HERMES_TOKEN_FILE"
    echo
    if [ -x "$BASE/auto-volume-local-armhf" ]; then
      arecord -q -D "$HERMES_ALSA_CAPTURE_DEVICE" -f "$HERMES_MIC_FORMAT" -r "$HERMES_MIC_RATE" -c "$HERMES_MIC_CHANNELS" -t raw \
        | "$BASE/auto-volume-local-armhf"
    else
      arecord -q -D "$HERMES_ALSA_CAPTURE_DEVICE" -f "$HERMES_MIC_FORMAT" -r "$HERMES_MIC_RATE" -c "$HERMES_MIC_CHANNELS" -t raw
    fi
  ) | "${HERMES_BUSYBOX:-/sbin/busybox}" nc "$HERMES_SERVER_IP" "$HERMES_BRIDGE_PCM_PORT"
  sleep 1
done
