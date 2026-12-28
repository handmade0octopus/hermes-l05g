#!/bin/sh
# Unit tests for night-guard.sh policy (default off, schedule window, overrides).
set -eu

SCRIPT_DIR="$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' 0 INT TERM

BASE="$TMP/hermes"
mkdir -p "$BASE" "$TMP/bin"
cp "$SCRIPT_DIR/night-guard.sh" "$SCRIPT_DIR/hermes-env.sh" "$BASE/"

# Fake `date` honoring FAKE_HOUR and FAKE_EPOCH for deterministic clock control.
cat > "$TMP/bin/date" <<'EOF'
#!/bin/sh
case "${1:-}" in
  +%H)
    h="${FAKE_HOUR:-12}"
    case "$h" in [0-9]) h="0$h" ;; esac
    printf '%s\n' "$h"
    ;;
  +%s)
    printf '%s\n' "${FAKE_EPOCH:-1700000000}"
    ;;
  *)
    exec /bin/date "$@"
    ;;
esac
EOF
chmod 0755 "$TMP/bin/date"
PATH="$TMP/bin:$PATH"
export PATH

write_conf() {
  cat > "$BASE/hermes-speaker.conf"
}

expect_allowed() {
  want="$1"
  if HERMES_BASE_DIR="$BASE" HERMES_TMP_DIR="$TMP" sh "$BASE/night-guard.sh" allowed; then got_rc=0; else got_rc=$?; fi
  if [ "$got_rc" -ne "$want" ]; then
    echo "FAIL: allowed expected rc=$want got=$got_rc (conf: $(tr '\n' ' ' < "$BASE/hermes-speaker.conf" 2>/dev/null))" >&2
    exit 1
  fi
}

expect_is_night() {
  want="$1"
  if HERMES_BASE_DIR="$BASE" HERMES_TMP_DIR="$TMP" sh "$BASE/night-guard.sh" is-night; then rc=0; else rc=1; fi
  if [ "$rc" -ne "$want" ]; then
    echo "FAIL: is-night expected $want got $rc" >&2
    exit 1
  fi
}

# 1. Default policy: no config file -> HERMES_NIGHT_MODE defaults to "off".
#    Night hours still reported by is-night/status using default 22..7 window,
#    but allowed() always returns 0 (24/7 listening, matching production).
rm -f "$BASE/hermes-speaker.conf" "$BASE/night-until"
export FAKE_HOUR=23 FAKE_EPOCH=1700000000
expect_allowed 0
expect_is_night 0
status_out=$(HERMES_BASE_DIR="$BASE" HERMES_TMP_DIR="$TMP" sh "$BASE/night-guard.sh" status)
case "$status_out" in
  "night=1 allowed=1 "*) ;;
  *) echo "FAIL: unexpected status output: $status_out" >&2; exit 1 ;;
esac

# 2. Explicit HERMES_NIGHT_MODE="off" allows even with expired/absent override.
write_conf <<EOF
HERMES_NIGHT_MODE="off"
HERMES_NIGHT_START_HOUR="22"
HERMES_NIGHT_END_HOUR="7"
HERMES_NIGHT_GRANT_SECONDS="1800"
EOF
for h in 0 3 21 22 23 7 12; do
  FAKE_HOUR=$h expect_allowed 0
done

# 3. Schedule mode 22..7: overnight window boundaries.
write_conf <<EOF
HERMES_NIGHT_MODE="schedule"
HERMES_NIGHT_START_HOUR="22"
HERMES_NIGHT_END_HOUR="7"
HERMES_NIGHT_GRANT_SECONDS="1800"
EOF
rm -f "$BASE/night-until"
FAKE_HOUR=21; export FAKE_HOUR; expect_is_night 1; expect_allowed 0
FAKE_HOUR=22; export FAKE_HOUR; expect_is_night 0; expect_allowed 1
FAKE_HOUR=23; export FAKE_HOUR; expect_is_night 0; expect_allowed 1
FAKE_HOUR=0;  export FAKE_HOUR; expect_is_night 0; expect_allowed 1
FAKE_HOUR=6;  export FAKE_HOUR; expect_is_night 0; expect_allowed 1
FAKE_HOUR=7;  export FAKE_HOUR; expect_is_night 1; expect_allowed 0
FAKE_HOUR=12; export FAKE_HOUR; expect_is_night 1; expect_allowed 0

# 4. Grant override: written to night-until, expires strictly at epoch == until.
FAKE_HOUR=23 FAKE_EPOCH=1000000; export FAKE_HOUR FAKE_EPOCH
HERMES_BASE_DIR="$BASE" HERMES_TMP_DIR="$TMP" sh "$BASE/night-guard.sh" grant 600
until_val=$(cat "$BASE/night-until")
[ "$until_val" = "1000600" ] || { echo "FAIL: night-until=$until_val expected 1000600" >&2; exit 1; }
FAKE_EPOCH=1000599 expect_allowed 0
FAKE_EPOCH=1000600 expect_allowed 1   # boundary: until > now is false when equal
FAKE_EPOCH=1000601 expect_allowed 1

# 5. grant uses configured HERMES_NIGHT_GRANT_SECONDS when no arg given.
FAKE_HOUR=23 FAKE_EPOCH=2000000
HERMES_BASE_DIR="$BASE" HERMES_TMP_DIR="$TMP" sh "$BASE/night-guard.sh" grant
[ "$(cat "$BASE/night-until")" = "2001800" ] || { echo "FAIL: default grant seconds wrong" >&2; exit 1; }

# 6. Daytime grant is a no-op (does not overwrite override file).
FAKE_HOUR=12 FAKE_EPOCH=2001000
before=$(cat "$BASE/night-until")
HERMES_BASE_DIR="$BASE" HERMES_TMP_DIR="$TMP" sh "$BASE/night-guard.sh" grant 9999
[ "$(cat "$BASE/night-until")" = "$before" ] || { echo "FAIL: daytime grant modified night-until" >&2; exit 1; }

# 7. Corrupt override file treated as 0 (denied at night).
printf 'garbage\n' > "$BASE/night-until"
FAKE_HOUR=23 FAKE_EPOCH=2002000 expect_allowed 1

# 8. Same-day window (01..06) and empty window (start == end).
write_conf <<EOF
HERMES_NIGHT_MODE="schedule"
HERMES_NIGHT_START_HOUR="1"
HERMES_NIGHT_END_HOUR="6"
EOF
rm -f "$BASE/night-until"
FAKE_HOUR=3 expect_is_night 0; FAKE_HOUR=3 expect_allowed 1
FAKE_HOUR=22 expect_is_night 1; FAKE_HOUR=22 expect_allowed 0

write_conf <<EOF
HERMES_NIGHT_MODE="schedule"
HERMES_NIGHT_START_HOUR="5"
HERMES_NIGHT_END_HOUR="5"
EOF
FAKE_HOUR=5 expect_is_night 1
FAKE_HOUR=5 expect_allowed 0

# 9. Invalid configuration fails loudly with non-zero status (not silent allow/deny).
write_conf <<EOF
HERMES_NIGHT_MODE="sometimes"
EOF
if HERMES_BASE_DIR="$BASE" HERMES_TMP_DIR="$TMP" sh "$BASE/night-guard.sh" allowed 2>/dev/null; then
  echo "FAIL: invalid HERMES_NIGHT_MODE accepted" >&2; exit 1
fi

write_conf <<EOF
HERMES_NIGHT_MODE="schedule"
HERMES_NIGHT_START_HOUR="25"
EOF
if HERMES_BASE_DIR="$BASE" HERMES_TMP_DIR="$TMP" sh "$BASE/night-guard.sh" allowed 2>/dev/null; then
  echo "FAIL: HERMES_NIGHT_START_HOUR=25 accepted" >&2; exit 1
fi

# 10. Invalid grant duration rejected with rc=2.
write_conf <<EOF
HERMES_NIGHT_MODE="schedule"
EOF
if HERMES_BASE_DIR="$BASE" HERMES_TMP_DIR="$TMP" sh "$BASE/night-guard.sh" grant abc 2>/dev/null; then
  echo "FAIL: non-numeric grant accepted" >&2; exit 1
fi

echo "ALL NIGHT GUARD TESTS PASSED"
