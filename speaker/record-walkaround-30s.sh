#!/bin/sh
# Record one raw 30-second wake-word walkaround with a 5-second green warning.
# Expected size at defaults: 30 s * 16000 Hz * 2 ch * 4 B = 3,840,000 data bytes + 44 header.
BASE="${HERMES_BASE_DIR:-/data/hermes}"
# shellcheck source=hermes-env.sh
. "$BASE/hermes-env.sh"
set -u
LABEL="${1:-}"
case "$LABEL" in
  ''|*[!a-zA-Z0-9_-]*) echo "Usage: record-walkaround-30s.sh label" >&2; exit 2 ;;
esac
FILE="$BASE/walkaround-$LABEL.wav"
EXPECTED_BYTES=$((30 * HERMES_MIC_RATE * HERMES_MIC_CHANNELS * 4 + 44))
if [ "$HERMES_MIC_FORMAT" != "S32_LE" ]; then
  EXPECTED_BYTES=$((30 * HERMES_MIC_RATE * HERMES_MIC_CHANNELS * 2 + 44))
fi

restart_audio() {
  sh "$BASE/led.sh" off
  sh "$BASE/start-wake.sh"
}
trap restart_audio 0
sh "$BASE/stop-wake.sh"
sleep 1

sh "$BASE/led.sh" green
sleep 5
sh "$BASE/led.sh" red
arecord -q -D "$HERMES_ALSA_CAPTURE_DEVICE" -f "$HERMES_MIC_FORMAT" -r "$HERMES_MIC_RATE" -c "$HERMES_MIC_CHANNELS" -d 30 "$FILE"
sh "$BASE/led.sh" off

ACTUAL_BYTES=$(wc -c < "$FILE" | tr -d ' ')
if [ "$ACTUAL_BYTES" -ne "$EXPECTED_BYTES" ]; then
  echo "Recording has $ACTUAL_BYTES bytes; expected $EXPECTED_BYTES" >&2
  exit 1
fi
sync
echo "Saved verified 30-second recording: $FILE"
