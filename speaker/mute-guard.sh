#!/bin/sh
# Compatibility wrapper for mic mute; state and physical input are owned by the
# C++ control daemon (event0, EV_KEY 116).
set -u
BASE="${HERMES_BASE_DIR:-/data/hermes}"
CLIENT="$BASE/hermes-control-armhf"
case "${1:-status}" in
  toggle) "$CLIENT" MUTE TOGGLE ;;
  set) "$CLIENT" MUTE SET "${2:-}" ;;
  ensure-daemon) "$BASE/hermes-control-daemon.sh" ensure ;;
  status)
    response=$("$CLIENT" STATUS) || exit 1
    muted=$(printf '%s\n' "$response" | sed -n 's/.*muted=\([01]\).*/\1/p')
    inputs=$(printf '%s\n' "$response" | sed -n 's/.* inputs=\([01]\).*/\1/p')
    printf 'muted=%s listener=%s\n' "${muted:-0}" "${inputs:-0}"
    ;;
  status-full) "$CLIENT" STATUS ;;
  input) echo 'Physical mute input is owned by hermes-control-armhf --daemon' >&2; exit 1 ;;
  *) echo 'Usage: mute-guard.sh status|toggle|set 0|1|ensure-daemon|status-full' >&2; exit 2 ;;
esac
