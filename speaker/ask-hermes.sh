#!/bin/sh
# Manual one-shot test: record one utterance, POST it to the Hermes audio bridge,
# and play the returned TTS WAV. Run stop-wake.sh first if stream-mic.sh holds hw:0,3.
BASE="${HERMES_BASE_DIR:-/data/hermes}"
# shellcheck source=hermes-env.sh
. "$BASE/hermes-env.sh"

DURATION="${1:-6}"
case "$DURATION" in
  ''|*[!0-9]*) echo "Usage: ask-hermes.sh [seconds]" >&2; exit 2 ;;
esac
if [ -z "$HERMES_SERVER_IP" ]; then
  echo "HERMES_SERVER_IP is not set; edit ${HERMES_CONF:-$BASE/hermes-speaker.conf}" >&2
  exit 1
fi
if [ ! -r "$HERMES_TOKEN_FILE" ]; then
  echo "Token file not readable: $HERMES_TOKEN_FILE" >&2
  exit 1
fi
TOKEN="$(cat "$HERMES_TOKEN_FILE")"
TMP_DIR="${HERMES_TMP_DIR:-/tmp}"
REQUEST="$TMP_DIR/hermes-request-$$.wav"
RESPONSE="$TMP_DIR/hermes-response-$$.wav"
trap 'rm -f "$REQUEST" "$RESPONSE"' 0

arecord -q -D "$HERMES_ALSA_CAPTURE_DEVICE" -f "$HERMES_MIC_FORMAT" -r "$HERMES_MIC_RATE" -c "$HERMES_MIC_CHANNELS" -d "$DURATION" "$REQUEST" || exit 1
curl -fsS --max-time 200 \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: audio/wav' \
  --data-binary "@$REQUEST" \
  "http://$HERMES_SERVER_IP:$HERMES_BRIDGE_HTTP_PORT/v1/audio/query" \
  -o "$RESPONSE" || exit 1
if [ -s "$RESPONSE" ]; then
  aplay -q -D "$HERMES_ALSA_PLAYBACK_DEVICE" "$RESPONSE"
else
  echo 'Speech was not recognized.'
fi
