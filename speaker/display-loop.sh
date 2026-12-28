#!/bin/sh
# Standalone numeric display loop (diagnostic/fallback only).
# Uses direct display-write4-armhf ioctls and display-segments-armhf I2C writes.
# Do NOT run while hermes-control-armhf --daemon is active (both write hardware).
BASE="${HERMES_BASE_DIR:-/data/hermes}"
TMP_DIR="${HERMES_TMP_DIR:-/tmp}"
STATE="$TMP_DIR/hermes-display-state"
BRIGHTNESS=68
last_key=""

show_value() {
  value=$1
  if [ "$value" -lt 0 ]; then value=0; fi
  if [ "$value" -gt 9999 ]; then value=9999; fi
  d0=$((value % 10))
  d1=$(((value / 10) % 10))
  d2=$(((value / 100) % 10))
  d3=$(((value / 1000) % 10))
  "$BASE/display-write4-armhf" "$d0" "$d1" "$d2" "$d3" >/dev/null
}

tick=0
while true; do
  state=CLOCK
  parameter=0
  extra=0
  if [ -f "$STATE" ]; then
    read -r state parameter extra < "$STATE" || true
  fi
  now=$(date +%s)
  case "$state" in
    ARMED)
      value=$((parameter - now))
      if [ "$value" -lt 0 ]; then value=0; fi
      key="ARMED-$value"
      ;;
    BUSY)
      value=$((now - parameter))
      key="BUSY-$value"
      ;;
    PLAY)
      phase=$((tick % 4))
      case "$phase" in
        0) value=1 ;;
        1) value=10 ;;
        2) value=100 ;;
        3) value=1000 ;;
      esac
      tick=$((tick + 1))
      key="PLAY-$phase"
      ;;
    VOLUME)
      text="$parameter"
      value=0
      expires="$extra"
      key="VOLUME-$text"
      case "$expires" in
        ''|*[!0-9]*) expires=0 ;;
      esac
      if [ "$expires" -gt 0 ] && [ "$now" -ge "$expires" ]; then
        sleep 1
        continue
      fi
      ;;
    *)
      hour=$(date +%H)
      hour=${hour#0}
      minute=$(date +%M)
      minute=${minute#0}
      value=$((hour * 100 + minute))
      key="CLOCK-$value"
      ;;
  esac
  if [ "$key" != "$last_key" ]; then
    printf '%s %s\n' "$(date '+%H:%M:%S')" "$key"
    last_key=$key
  fi
  if [ "$state" = VOLUME ]; then
    "$BASE/display-segments-armhf" "$text" "$BRIGHTNESS" >/dev/null
  else
    show_value "$value"
  fi
  sleep 1
done
