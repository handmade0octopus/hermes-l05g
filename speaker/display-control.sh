#!/bin/sh
# Compatibility wrapper for the four-digit display; transitions are serialized
# in the C++ control daemon.
set -u
BASE="${HERMES_BASE_DIR:-/data/hermes}"
TMP_DIR="${HERMES_TMP_DIR:-/tmp}"
CLIENT="$BASE/hermes-control-armhf"
case "${1:-status}" in
  set)
    state="${2:-CLOCK}"
    value="${3:-}"
    case "$state" in
      CLOCK) "$CLIENT" DISPLAY CLOCK ;;
      ARMED|BUSY|PLAY) "$CLIENT" DISPLAY "$state" "${value:-$(date +%s)}" ;;
      VOLUME)
        text=${value%% *}
        "$CLIENT" DISPLAY VOLUME 2 "$text"
        ;;
      TEXT)
        text=${value%% *}
        "$CLIENT" DISPLAY TEXT 2 "$text"
        ;;
      *) echo "Unknown display state: $state" >&2; exit 2 ;;
    esac
    ;;
  ensure-daemon|rollback)
    "$BASE/hermes-control-daemon.sh" ensure
    "$CLIENT" DISPLAY CLOCK
    ;;
  expire-volume) exit 0 ;;
  status)
    "$CLIENT" STATUS
    if command -v getprop >/dev/null 2>&1; then
      printf 'time_show='; getprop init.svc.time_show
    fi
    if [ -f "$TMP_DIR/hermes-display-state" ]; then cat "$TMP_DIR/hermes-display-state"; fi
    ;;
  *) echo 'Usage: display-control.sh status|ensure-daemon|rollback|set CLOCK|ARMED|BUSY|PLAY|VOLUME|TEXT [value]' >&2; exit 2 ;;
esac
