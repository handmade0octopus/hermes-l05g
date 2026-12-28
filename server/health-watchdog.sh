#!/bin/sh
# Optional health watchdog: restart the user bridge service when /healthz fails
# (including 503 "degraded" from a dead KWS worker after CUDA OOM), with a
# cooldown so a persistently broken service is not restarted in a tight loop.
# POSIX sh. Intended for cron or a systemd user timer (see docs/SERVER.md).

set -u

HEALTH_URL="${HERMES_SPEAKER_HEALTH_URL:-http://127.0.0.1:8765/healthz}"
UNIT="${HERMES_SPEAKER_SERVICE:-hermes-speaker-audio.service}"
STATE_DIR="${HERMES_SPEAKER_STATE_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/hermes-l05g}"
COOLDOWN="${HERMES_SPEAKER_WATCHDOG_COOLDOWN:-180}"
STAMP="$STATE_DIR/watchdog-last-restart"

mkdir -p "$STATE_DIR" 2>/dev/null || true

if curl -fsS --max-time 5 "$HEALTH_URL" >/dev/null 2>&1; then
    exit 0
fi

now="$(date +%s)"
last=0
if [ -f "$STAMP" ]; then
    last="$(cat "$STAMP" 2>/dev/null || echo 0)"
    case "$last" in
        ''|*[!0-9]*) last=0 ;;
    esac
fi
age=$((now - last))
if [ "$last" -gt 0 ] && [ "$age" -lt "$COOLDOWN" ]; then
    echo "Bridge unhealthy ($HEALTH_URL); last restart ${age}s ago (< ${COOLDOWN}s cooldown), skipping" >&2
    exit 1
fi

printf '%s\n' "$now" > "$STAMP"
echo "Bridge health check failed ($HEALTH_URL); restarting $UNIT" >&2
exec systemctl --user restart "$UNIT"
