#!/bin/sh
# Compatibility wrapper for volume; state, TAS5805 gain and input are owned by
# the C++ control daemon.
set -u
BASE="${HERMES_BASE_DIR:-/data/hermes}"
CLIENT="$BASE/hermes-control-armhf"
case "${1:-status}" in
  up) "$CLIENT" VOLUME UP ;;
  down) "$CLIENT" VOLUME DOWN ;;
  set) "$CLIENT" VOLUME SET "${2:-}" ;;
  restore) "$CLIENT" VOLUME RESTORE ;;
  set-auto) "$CLIENT" VOLUME CANDIDATE "${2:-}" ;;
  ensure-daemons) "$BASE/hermes-control-daemon.sh" ensure ;;
  status)
    response=$("$CLIENT" STATUS) || exit 1
    mode=$(printf '%s\n' "$response" | sed -n 's/.* mode=\([^ ]*\).*/\1/p')
    target=$(printf '%s\n' "$response" | sed -n 's/.*auto_target=\([^ ]*\).*/\1/p')
    inputs=$(printf '%s\n' "$response" | sed -n 's/.*inputs=\([01]\).*/\1/p')
    printf 'mode=%s auto_target=%s volume_up=%s volume_down=%s\n' "$mode" "$target" "$inputs" "$inputs"
    ;;
  status-full) "$CLIENT" STATUS ;;
  *) echo 'Usage: volume-guard.sh status|up|down|set 0..100|AUTO|restore|set-auto 0..100|ensure-daemons' >&2; exit 2 ;;
esac
