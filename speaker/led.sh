#!/bin/sh
# Top RGB indicator LED via sysfs LED class (0..255 scale; active level 48).
# While /data/hermes/mic-muted exists, orange mute indication overrides color.
BASE="${HERMES_BASE_DIR:-/data/hermes}"
color="${1:-off}"
if [ -f "$BASE/mic-muted" ]; then
  color=orange
fi
case "$color" in
  red)
    r=48; g=0; b=0 ;;
  green)
    r=0; g=48; b=0 ;;
  blue|on)
    r=0; g=0; b=48 ;;
  white)
    r=48; g=48; b=48 ;;
  orange)
    r=48; g=16; b=0 ;;
  off)
    r=0; g=0; b=0 ;;
  *)
    echo "Usage: led.sh off|red|green|blue|white|orange" >&2
    exit 2
    ;;
esac
echo "$r" > /sys/class/leds/red/brightness
echo "$g" > /sys/class/leds/green/brightness
echo "$b" > /sys/class/leds/blue/brightness
