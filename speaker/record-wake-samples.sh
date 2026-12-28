#!/bin/sh
# Record a short, labelled batch of wake-word samples without flashing anything.
BASE="${HERMES_BASE_DIR:-/data/hermes}"
# shellcheck source=hermes-env.sh
. "$BASE/hermes-env.sh"
set -u
LABEL="${1:-}"
COUNT="${2:-3}"
case "$LABEL" in
  ''|*[!a-zA-Z0-9_-]*) echo "Usage: record-wake-samples.sh label-position [count]" >&2; exit 2 ;;
esac
case "$COUNT" in
  ''|*[!0-9]*) echo "Count must be numeric" >&2; exit 2 ;;
esac
if [ "$COUNT" -lt 1 ] || [ "$COUNT" -gt 20 ]; then echo "Count must be 1-20" >&2; exit 2; fi
DIR="$BASE/wake-enrollment/$LABEL"
mkdir -p "$DIR"

restart_audio() {
  sh "$BASE/start-wake.sh"
}
trap restart_audio 0
sh "$BASE/stop-wake.sh"
sleep 1

i=1
while [ "$i" -le "$COUNT" ]; do
  echo "Sample $i/$COUNT: say Hermes once after the quiet chime"
  sh "$BASE/led.sh" white
  aplay -q -D "$HERMES_ALSA_PLAYBACK_DEVICE" "$BASE/chime-session.wav"
  sleep 0.2
  FILE="$DIR/$LABEL-$i.wav"
  arecord -q -D "$HERMES_ALSA_CAPTURE_DEVICE" -f "$HERMES_MIC_FORMAT" -r "$HERMES_MIC_RATE" -c "$HERMES_MIC_CHANNELS" -d 2 "$FILE"
  if [ ! -s "$FILE" ]; then
    echo "Recording failed: $FILE" >&2
    exit 1
  fi
  sh "$BASE/led.sh" off
  sleep 0.5
  i=$((i+1))
done
sync
echo "Saved $COUNT samples in $DIR"
