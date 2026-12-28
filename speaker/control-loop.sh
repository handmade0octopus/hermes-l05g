#!/bin/sh
# Tokenized TCP command listener on the speaker (server -> speaker).
# Each accepted connection runs control-command.sh with stdin/stdout on socket.
BASE="${HERMES_BASE_DIR:-/data/hermes}"
# shellcheck source=hermes-env.sh
. "$BASE/hermes-env.sh"

case "$HERMES_CONTROL_PORT" in
  ''|*[!0-9]*) echo "Invalid HERMES_CONTROL_PORT: $HERMES_CONTROL_PORT" >&2; exit 2 ;;
esac

TMP_DIR="${HERMES_TMP_DIR:-/tmp}"
BUSYBOX="${HERMES_BUSYBOX:-/sbin/busybox}"
ERROR="$TMP_DIR/hermes-control-error.log"
while true; do
  # Truncate per attempt: never append unboundedly to a tmpfs file on bind errors.
  "$BUSYBOX" nc -l -p "$HERMES_CONTROL_PORT" -e "$BASE/control-command.sh" 2>"$ERROR"
  status=$?
  if [ "$status" -ne 0 ] && [ -s "$ERROR" ]; then
    sleep 1
  fi
done
