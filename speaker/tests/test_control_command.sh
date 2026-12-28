#!/bin/sh
# Unit tests for TCP 8767 command handler control-command.sh using local mocks.
# Performs NO network I/O and touches no real hardware.
set -eu

SCRIPT_DIR="$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' 0 INT TERM

BASE="$TMP/hermes"
TMPD="$TMP/tmp"
MOCKBIN="$TMP/bin"
mkdir -p "$BASE" "$TMPD" "$MOCKBIN"

for s in control-command.sh hermes-env.sh volume-guard.sh display-control.sh; do
  cp "$SCRIPT_DIR/$s" "$BASE/"
done

printf 'TESTTOKEN123\n' > "$BASE/token"
chmod 0600 "$BASE/token"
cat > "$BASE/hermes-speaker.conf" <<EOF
HERMES_SERVER_IP="192.0.2.10"
HERMES_BRIDGE_HTTP_PORT="8765"
HERMES_BRIDGE_PCM_PORT="8766"
HERMES_CONTROL_PORT="8767"
HERMES_CALLBACK_PORT="8768"
HERMES_MUSIC_CTRL_PORT="8770"
HERMES_MUSIC_STREAM_PORT="8794"
HERMES_MUSIC_HTTP_PORT="8795"
HERMES_TOKEN_FILE="$BASE/token"
HERMES_ALSA_PLAYBACK_DEVICE="hw:0,2"
EOF

# Mock led.sh and client binary in BASE.
cat > "$BASE/led.sh" <<EOF
#!/bin/sh
echo "LED \$1" >> "$TMP/actions.log"
EOF
cat > "$BASE/hermes-control-armhf" <<EOF
#!/bin/sh
echo "CLIENT \$*" >> "$TMP/actions.log"
echo "OK mocked"
EOF
chmod 0755 "$BASE/led.sh" "$BASE/hermes-control-armhf"

# Stub music-voice.sh in test sandbox: logs calls to its own log, prints voice_gen on pause.
cat > "$BASE/music-voice.sh" <<EOF
#!/bin/sh
echo "MVOICE \$*" >> "$TMP/mvoice.log"
if [ "\${1:-}" = "pause" ]; then
  echo "voice_gen=77"
fi
exit 0
EOF
chmod 0755 "$BASE/music-voice.sh"

# Mock aplay (in PATH).
cat > "$MOCKBIN/aplay" <<EOF
#!/bin/sh
echo "APLAY \$*" >> "$TMP/actions.log"
exit 0
EOF
chmod 0755 "$MOCKBIN/aplay"

# Mock curl: logs each arg on its own line and counts invocations; writes -o file.
cat > "$MOCKBIN/curl" <<EOF
#!/bin/sh
echo "CALL" >> "$TMP/curl_calls.log"
printf 'CURLARG=%s\n' "\$@" >> "$TMP/curl_args.log"
out=""
prev=""
for a in "\$@"; do
  if [ "\$prev" = "-o" ]; then out="\$a"; fi
  prev="\$a"
done
if [ -f "$TMP/fail_curl" ]; then
  exit 22
fi
[ -n "\$out" ] && printf 'RIFF-mock-wav' > "\$out"
exit 0
EOF
chmod 0755 "$MOCKBIN/curl"

# Mock busybox handling only `nc host port` for playback callbacks.
cat > "$TMP/busybox" <<EOF
#!/bin/sh
if [ "\${1:-}" = "nc" ]; then
  shift
  body=\$(cat)
  echo "NC \$* PAYLOAD=\$body" >> "$TMP/callbacks.log"
  exit 0
fi
if [ "\${1:-}" = "mv" ]; then
  shift
  exec /bin/mv "\$@"
fi
echo "unexpected busybox args: \$*" >&2
exit 99
EOF
chmod 0755 "$TMP/busybox"

export PATH="$MOCKBIN:$PATH"
export HERMES_BASE_DIR="$BASE" HERMES_TMP_DIR="$TMPD" HERMES_BUSYBOX="$TMP/busybox"
CC="$BASE/control-command.sh"

run_cmd() {
  printf '%s\n' "$1" | sh "$CC"
}

wait_for_line() {
  pattern="$1"
  timeout_n="${2:-100}"
  i=0
  while [ "$i" -lt "$timeout_n" ]; do
    if [ -f "$TMP/callbacks.log" ] && grep -q "$pattern" "$TMP/callbacks.log"; then
      return 0
    fi
    sleep 0.1
    i=$((i + 1))
  done
  echo "FAIL: timed out waiting for pattern: $pattern" >&2
  [ -f "$TMP/callbacks.log" ] && cat "$TMP/callbacks.log" >&2
  exit 1
}

# 1. Authentication: wrong token or empty command is rejected with no side effects.
if printf 'WRONG IDLE\n' | sh "$CC" >/dev/null 2>&1; then
  echo "FAIL: wrong token accepted" >&2; exit 1
fi
if printf '\n' | sh "$CC" >/dev/null 2>&1; then
  echo "FAIL: empty line accepted" >&2; exit 1
fi
[ ! -e "$TMP/actions.log" ] || { echo "FAIL: actions ran for bad token" >&2; exit 1; }

# 2. LED / chime / display state commands.
: > "$TMP/actions.log"
run_cmd "TESTTOKEN123 SESSION" >/dev/null
run_cmd "TESTTOKEN123 WHITE" >/dev/null
run_cmd "TESTTOKEN123 CHIME1" >/dev/null
run_cmd "TESTTOKEN123 CHIME2" >/dev/null
run_cmd "TESTTOKEN123 FOLLOWUP" >/dev/null
run_cmd "TESTTOKEN123 TIMEOUT" >/dev/null
run_cmd "TESTTOKEN123 IDLE" >/dev/null
log=$(cat "$TMP/actions.log")
for want in \
  "LED white" "chime-session.wav" "LED red" "chime-armed.wav" "chime-followup.wav" \
  "chime-timeout.wav" "LED blue" "chime-accepted.wav" "DISPLAY ARMED" "DISPLAY BUSY" "DISPLAY CLOCK"; do
  case "$log" in *"$want"*) ;; *) echo "FAIL: missing '$want' in log: $log" >&2; exit 1 ;; esac
done
case "$log" in *"-D hw:0,2"*) ;; *) echo "FAIL: aplay device not hw:0,2" >&2; exit 1 ;; esac

# 3. Client pass-through commands (including glob safety in TEXT).
: > "$TMP/actions.log"
run_cmd "TESTTOKEN123 MUTE TOGGLE" >/dev/null
run_cmd "TESTTOKEN123 MUTE ON" >/dev/null
run_cmd "TESTTOKEN123 MUTE OFF" >/dev/null
run_cmd "TESTTOKEN123 VOLUME_UP" >/dev/null
run_cmd "TESTTOKEN123 VOLUME_DOWN" >/dev/null
run_cmd "TESTTOKEN123 VOLUME_SET 40" >/dev/null
run_cmd "TESTTOKEN123 VOLUME 30" >/dev/null
run_cmd "TESTTOKEN123 TEXT 5 a*b HELLO" >/dev/null
run_cmd "TESTTOKEN123 DISPLAY_RAW 3 0x77 0x1c 0x78 0x5c" >/dev/null
log=$(cat "$TMP/actions.log")
for want in \
  "CLIENT MUTE TOGGLE" "CLIENT MUTE SET ON" "CLIENT MUTE SET OFF" \
  "CLIENT VOLUME UP" "CLIENT VOLUME DOWN" "CLIENT VOLUME SET 40" \
  "CLIENT VOLUME CANDIDATE 30" "CLIENT DISPLAY TEXT 5 a*b HELLO" \
  "CLIENT DISPLAY RAW 3 0x77 0x1c 0x78 0x5c"; do
  case "$log" in *"$want"*) ;; *) echo "FAIL: missing '$want' in: $log" >&2; exit 1 ;; esac
done

# 4. Unknown command rejected.
if run_cmd "TESTTOKEN123 NOT_A_COMMAND" >/dev/null 2>&1; then
  echo "FAIL: unknown command accepted" >&2; exit 1
fi

# 5. PLAY success: HTTP GET on /v1/audio/result/<id> (no .wav), Bearer header,
#    playback on hw:0,2, green LED + PLAY display, callback "<TOKEN> PLAY" to port 8768.
: > "$TMP/actions.log"
: > "$TMP/curl_args.log"
: > "$TMP/curl_calls.log"
rm -f "$TMP/callbacks.log"
run_cmd "TESTTOKEN123 PLAY abcdef0123456789abcdef0123456789"
wait_for_line "^NC 192.0.2.10 8768 PAYLOAD=TESTTOKEN123 PLAY\$" 50
grep -q '^LED green$' "$TMP/actions.log"
grep -q '^APLAY -q -D hw:0,2 ' "$TMP/actions.log"
grep -qx 'CURLARG=http://192.0.2.10:8765/v1/audio/result/abcdef0123456789abcdef0123456789' "$TMP/curl_args.log"
grep -qx 'CURLARG=Authorization: Bearer TESTTOKEN123' "$TMP/curl_args.log"
if ls "$TMPD"/hermes-reply.* >/dev/null 2>&1; then
  echo "FAIL: temporary reply WAV was not cleaned up" >&2
  exit 1
fi

# 6. STATUS <id> success sends callback "<TOKEN> STATUS" (not local status query).
rm -f "$TMP/callbacks.log"
run_cmd "TESTTOKEN123 STATUS 0123456789abcdef0123456789abcdef"
wait_for_line "PAYLOAD=TESTTOKEN123 STATUS" 50

# 7. PLAY failure after 3 download attempts sends "<TOKEN> ERROR".
rm -f "$TMP/callbacks.log"
: > "$TMP/actions.log"
: > "$TMP/curl_calls.log"
touch "$TMP/fail_curl"
run_cmd "TESTTOKEN123 PLAY ffffffffffffffffffffffffffffffff"
wait_for_line "PAYLOAD=TESTTOKEN123 ERROR" 150
curl_calls=$(grep -c '^CALL$' "$TMP/curl_calls.log" || true)
[ "$curl_calls" -eq 3 ] || { echo "FAIL: expected 3 curl attempts, got $curl_calls" >&2; exit 1; }
rm -f "$TMP/fail_curl"

# 8. Unsafe result id (path traversal / shell metachar) rejected.
if run_cmd "TESTTOKEN123 PLAY ../../etc/passwd" >/dev/null 2>&1; then
  echo "FAIL: unsafe result id accepted" >&2; exit 1
fi

# 9. Volume query and music volume commands forwarded to C++ daemon.
: > "$TMP/actions.log"
run_cmd "TESTTOKEN123 VOLUME_GET" >/dev/null
run_cmd "TESTTOKEN123 MUSIC_VOLUME_SET 35" >/dev/null
run_cmd "TESTTOKEN123 MUSIC_VOLUME_UP" >/dev/null
run_cmd "TESTTOKEN123 MUSIC_VOLUME_DOWN" >/dev/null
log=$(cat "$TMP/actions.log")
for want in \
  "CLIENT STATUS" "CLIENT MUSIC SET 35" "CLIENT MUSIC UP" "CLIENT MUSIC DOWN"; do
  case "$log" in *"$want"*) ;; *) echo "FAIL: missing '$want' in: $log" >&2; exit 1 ;; esac
done

# 10. Music-voice hooks per bridge state machine (CHIME1/CHIME2 leave voice active).
check_mvoice() {
  want_line="$1"
  grep -qx "$want_line" "$TMP/mvoice.log" || {
    echo "FAIL: missing '$want_line' in mvoice.log:" >&2; cat "$TMP/mvoice.log" >&2; exit 1;
  }
}
check_no_resume() {
  if grep -q '^MVOICE resume' "$TMP/mvoice.log"; then
    echo "FAIL: unexpected resume in $1 (must keep voice active):" >&2
    cat "$TMP/mvoice.log" >&2
    exit 1
  fi
}
: > "$TMP/mvoice.log"
run_cmd "TESTTOKEN123 CHIME1" >/dev/null
check_mvoice "MVOICE pause"
check_no_resume CHIME1

: > "$TMP/mvoice.log"
run_cmd "TESTTOKEN123 CHIME2" >/dev/null
check_mvoice "MVOICE pause"
check_no_resume CHIME2

for rcmd in WHITE IDLE; do
  : > "$TMP/mvoice.log"
  run_cmd "TESTTOKEN123 $rcmd" >/dev/null
  check_mvoice "MVOICE resume"
  if grep -q '^MVOICE pause' "$TMP/mvoice.log"; then
    echo "FAIL: $rcmd called pause unexpectedly" >&2; exit 1
  fi
done

for pcmd in SESSION FOLLOWUP TIMEOUT; do
  : > "$TMP/mvoice.log"
  run_cmd "TESTTOKEN123 $pcmd" >/dev/null
  # Pause must come first and resume with matching generation after the chime.
  first=$(head -n 1 "$TMP/mvoice.log")
  last=$(tail -n 1 "$TMP/mvoice.log")
  [ "$first" = "MVOICE pause" ] || { echo "FAIL: $pcmd first hook '$first'" >&2; exit 1; }
  [ "$last" = "MVOICE resume 77" ] || { echo "FAIL: $pcmd last hook '$last' (expected gen resume)" >&2; exit 1; }
done

# 11. PLAY worker calls music-voice pause/resume with gen, cleans temp WAV/pid files.
rm -f "$TMP/fail_curl" "$TMP/callbacks.log"
: > "$TMP/mvoice.log"
: > "$TMP/actions.log"
run_cmd "TESTTOKEN123 PLAY 11111111111111111111111111111111"
wait_for_line "PAYLOAD=TESTTOKEN123 PLAY" 50
i=0
while [ "$i" -lt 50 ]; do
  if grep -q '^MVOICE resume' "$TMP/mvoice.log" 2>/dev/null; then break; fi
  sleep 0.1
  i=$((i + 1))
done
check_mvoice "MVOICE pause"
check_mvoice "MVOICE resume 77"
grep -q '^APLAY -q -D hw:0,2 ' "$TMP/actions.log"
[ ! -e "$TMPD/hermes-aplay.pid" ] || { echo "FAIL: hermes-aplay.pid left behind" >&2; exit 1; }
i=0
while ls "$TMPD"/hermes-reply-*.wav >/dev/null 2>&1 && [ "$i" -lt 30 ]; do
  sleep 0.1
  i=$((i + 1))
done
if ls "$TMPD"/hermes-reply-*.wav >/dev/null 2>&1; then
  echo "FAIL: hermes-reply-<pid>.wav temp file not cleaned up" >&2
  exit 1
fi
if [ -e "$TMPD/hermes-play-worker.pid" ]; then
  echo "FAIL: hermes-play-worker.pid not cleaned up" >&2
  exit 1
fi

# 12. Empty / missing ARG for PLAY rejected safely with zero music-voice side effects.
: > "$TMP/mvoice.log"
if run_cmd "TESTTOKEN123 PLAY" >/dev/null 2>&1; then
  echo "FAIL: PLAY with empty ARG accepted" >&2; exit 1
fi
if run_cmd "TESTTOKEN123 STATUS bad/id" >/dev/null 2>&1; then
  echo "FAIL: STATUS with slash in ARG accepted" >&2; exit 1
fi
[ ! -s "$TMP/mvoice.log" ] || { echo "FAIL: invalid PLAY/STATUS triggered music-voice hooks" >&2; exit 1; }

# 13. PLAY when HERMES_SERVER_IP is unset fails cleanly with English stderr error.
printf 'HERMES_SERVER_IP=""\n' > "$TMP/noip.conf"
if printf 'TESTTOKEN123 PLAY abcdef\n' | HERMES_CONF="$TMP/noip.conf" HERMES_SERVER_IP="" sh "$CC" >/dev/null 2>"$TMP/noip.err"; then
  echo "FAIL: PLAY without HERMES_SERVER_IP succeeded" >&2; exit 1
fi
grep -q 'HERMES_SERVER_IP is not set' "$TMP/noip.err" || {
  echo "FAIL: missing English error for unset HERMES_SERVER_IP" >&2; exit 1;
}

echo "ALL CONTROL-COMMAND WIRE TESTS PASSED"
