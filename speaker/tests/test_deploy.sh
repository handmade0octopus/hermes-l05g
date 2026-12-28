#!/usr/bin/env bash
# Tests for speaker/deploy.sh and speaker/deploy-remote.sh.
# Verifies:
#   - --dry-run performs ZERO network calls (ssh/scp PATH shims never executed).
#   - --dry-run exits non-zero on missing host/port/build files and still makes no network calls.
#   - deploy-remote.sh staging/rename install, .bak-<tag> backups, config-only-if-missing,
#     token preservation, 0700 scripts / 0755 ELF / 0755 stubs, and start-wake.sh restart.
#   - If ARM cross-built binaries are supplied in BUILD_DIR (or found at speaker/build/armhf),
#     runs full end-to-end deploy.sh against a fake local `ssh` runner (no network).
set -euo pipefail

SPEAKER_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT INT TERM

fail() { echo "FAIL: $*" >&2; exit 1; }

# --- 1. Dry-run tests with ssh/scp tripwires in PATH ---
SHIM="$TMP/shim"
mkdir -p "$SHIM" "$TMP/fake-bin" "$TMP/fake-assets"
for tool in ssh scp; do
  cat > "$SHIM/$tool" <<EOF
#!/bin/sh
echo "NETWORK_TOOL_INVOKED: $tool \$*" >> "$TMP/net-calls.log"
exit 99
EOF
  chmod 0755 "$SHIM/$tool"
done

# Populate minimal dummy binaries + WAVs so preflight passes in dry-run.
BINS=(hermes-control-armhf auto-volume-local-armhf display-segments-armhf input-key-listener-armhf
      stock-display-net-armhf stock-display-ipc-armhf display-write4-armhf is31fl3236-dump-armhf
      input-event-logger-armhf hermes-noop_idle hermes-noop_exit0)
for b in "${BINS[@]}"; do printf 'dummy-binary-%s\n' "$b" > "$TMP/fake-bin/$b"; done
WAVS=(chime-accepted.wav chime-armed.wav chime-followup.wav chime-timeout.wav chime-session.wav)
for w in "${WAVS[@]}"; do printf 'RIFFdummy\n' > "$TMP/fake-assets/$w"; done

out=$(PATH="$SHIM:$PATH" "$SPEAKER_DIR/deploy.sh" \
  --host 192.0.2.20 --ssh-port 2222 --build-dir "$TMP/fake-bin" --assets-dir "$TMP/fake-assets" --dry-run 2>"$TMP/dry.err")
[[ ! -e "$TMP/net-calls.log" ]] || fail "dry-run invoked network tools"
[[ "$out" == *"DRY RUN"* ]] || fail "missing DRY RUN banner"
[[ "$out" == *"192.0.2.20"* ]] || fail "target host missing in dry-run plan"
[[ "$out" == *"/data/hermes/.new-"* ]] || fail "staging path missing in dry-run plan"
[[ "$out" == *"start-wake.sh"* ]] || fail "restart step missing in dry-run plan"
for ms in music-control.sh music-voice.sh music-loop.sh music-stream-run.sh music-deferred-check.sh; do
  [[ "$out" == *"$ms"* ]] || fail "music script $ms missing in dry-run plan"
done

# Via HERMES_SSH_HOST env and custom port.
out2=$(PATH="$SHIM:$PATH" HERMES_SSH_HOST="192.0.2.21" HERMES_SSH_PORT="2200" \
  "$SPEAKER_DIR/deploy.sh" --build-dir "$TMP/fake-bin" --assets-dir "$TMP/fake-assets" --dry-run 2>/dev/null)
[[ "$out2" == *"192.0.2.21"* && "$out2" == *"2200"* ]] || fail "env host/port ignored in dry-run"

# Failure cases must exit non-zero and still invoke zero network tools.
if PATH="$SHIM:$PATH" HERMES_SSH_HOST="" "$SPEAKER_DIR/deploy.sh" --build-dir "$TMP/fake-bin" --dry-run >/dev/null 2>&1; then
  fail "missing host accepted in dry-run"
fi
if PATH="$SHIM:$PATH" "$SPEAKER_DIR/deploy.sh" --host 192.0.2.20 --ssh-port abc --build-dir "$TMP/fake-bin" --assets-dir "$TMP/fake-assets" --dry-run >/dev/null 2>&1; then
  fail "invalid port accepted in dry-run"
fi
if PATH="$SHIM:$PATH" "$SPEAKER_DIR/deploy.sh" --host 192.0.2.20 --ssh-port 70000 --build-dir "$TMP/fake-bin" --assets-dir "$TMP/fake-assets" --dry-run >/dev/null 2>&1; then
  fail "out-of-range port accepted in dry-run"
fi
if PATH="$SHIM:$PATH" "$SPEAKER_DIR/deploy.sh" --host 192.0.2.20 --build-dir "$TMP/does-not-exist" --assets-dir "$TMP/fake-assets" --dry-run >/dev/null 2>&1; then
  fail "missing build dir accepted in dry-run"
fi
[[ ! -e "$TMP/net-calls.log" ]] || fail "error-path dry-run invoked network tools"
echo "deploy.sh --dry-run (zero network, validation) OK"

# --- 2. Direct deploy-remote.sh sandbox tests ---
check_mode() {
  local path="$1" want="$2" got
  got="$(stat -c '%a' "$path")"
  [[ "$got" == "$want" ]] || fail "$path mode=$got expected $want"
}

B="$TMP/base"
S="$TMP/stubs"
mkdir -p "$B" "$S"
printf 'KEEP-THIS-TOKEN\n' > "$B/token"
chmod 0600 "$B/token"
printf 'HERMES_SERVER_IP="198.51.100.77"\n' > "$B/hermes-speaker.conf"
printf 'OLD-CONTROL-BINARY\n' > "$B/hermes-control-armhf"

STAGE="$B/.new-4242"
mkdir -p "$STAGE"
# Stage a complete realistic file set.
cp "$SPEAKER_DIR"/*.sh "$STAGE/"
cp "$SPEAKER_DIR/hermes-speaker.conf.example" "$STAGE/"
# Override staged start-wake.sh and stop-wake.sh with harmless markers for test.
printf '#!/bin/sh\necho NEW_START_WAKE >> "%s/restart.log"\n' "$TMP" > "$STAGE/start-wake.sh"
printf '#!/bin/sh\necho OLD_STOP_WAKE >> "%s/restart.log"\n' "$TMP" > "$STAGE/stop-wake.sh"
cp "$STAGE/stop-wake.sh" "$B/stop-wake.sh"
printf '#!/bin/sh\nexit 0\n' > "$STAGE/hermes-control-daemon.sh"
cp "$STAGE/hermes-control-daemon.sh" "$B/hermes-control-daemon.sh"
chmod 0755 "$B/stop-wake.sh" "$B/hermes-control-daemon.sh"
for b in "${BINS[@]}"; do printf 'NEW-BINARY-%s\n' "$b" > "$STAGE/$b"; done
for w in "${WAVS[@]}"; do printf 'WAV-%s\n' "$w" > "$STAGE/$w"; done

sh "$SPEAKER_DIR/deploy-remote.sh" \
  --base "$B" --stage "$STAGE" --stub-dir "$S" --backup-tag "20261228-120000" --restart yes >/dev/null

[[ "$(cat "$B/token")" == "KEEP-THIS-TOKEN" ]] || fail "token content changed"
check_mode "$B/token" 600
[[ "$(cat "$B/hermes-speaker.conf")" == 'HERMES_SERVER_IP="198.51.100.77"' ]] || fail "user config overwritten"
[[ "$(cat "$B/.bak-20261228-120000/hermes-control-armhf")" == "OLD-CONTROL-BINARY" ]] || fail "old binary not backed up"
[[ "$(cat "$B/hermes-control-armhf")" == "NEW-BINARY-hermes-control-armhf" ]] || fail "new binary not installed"
check_mode "$B/hermes-control-armhf" 755
check_mode "$B/start-wake.sh" 700
check_mode "$B/led.sh" 700
for ms in music-control.sh music-voice.sh music-loop.sh music-stream-run.sh music-deferred-check.sh; do
  check_mode "$B/$ms" 700
  [[ -x "$B/$ms" ]] || fail "$ms not executable after deploy-remote.sh"
done
check_mode "$B/chime-armed.wav" 644
check_mode "$B/hermes-speaker.conf.example" 600
check_mode "$S/hermes-noop_idle" 755
check_mode "$S/hermes-noop_exit0" 755
[[ ! -d "$STAGE" ]] || fail "staging dir not cleaned up"
[[ -f "$TMP/restart.log" ]] || fail "services not restarted"
grep -q '^OLD_STOP_WAKE$' "$TMP/restart.log" || fail "pre-update stop-wake.sh not run"
grep -q '^NEW_START_WAKE$' "$TMP/restart.log" || fail "new start-wake.sh not run"

# Second update with --restart no preserves config/token and backs up new->old binaries.
STAGE2="$B/.new-4243"
mkdir -p "$STAGE2"
printf 'SECOND-BINARY\n' > "$STAGE2/hermes-control-armhf"
sh "$SPEAKER_DIR/deploy-remote.sh" \
  --base "$B" --stage "$STAGE2" --stub-dir "$S" --backup-tag "20261228-120100" --restart no >/dev/null
[[ "$(cat "$B/.bak-20261228-120100/hermes-control-armhf")" == "NEW-BINARY-hermes-control-armhf" ]] || fail "second backup wrong"
[[ "$(cat "$B/token")" == "KEEP-THIS-TOKEN" ]] || fail "token touched on second deploy"
[[ "$(cat "$B/hermes-speaker.conf")" == 'HERMES_SERVER_IP="198.51.100.77"' ]] || fail "config touched on second deploy"

# Fresh install creates hermes-speaker.conf from example, never creates token.
B2="$TMP/base-fresh"
S2="$TMP/stubs-fresh"
STAGE3="$B2/.new-4244"
mkdir -p "$STAGE3" "$S2"
printf 'example config line\n' > "$STAGE3/hermes-speaker.conf.example"
printf 'stub1\n' > "$STAGE3/hermes-noop_idle"
printf 'stub2\n' > "$STAGE3/hermes-noop_exit0"
sh "$SPEAKER_DIR/deploy-remote.sh" \
  --base "$B2" --stage "$STAGE3" --stub-dir "$S2" --backup-tag "20261228-120200" --restart no 2>/dev/null >/dev/null
[[ "$(cat "$B2/hermes-speaker.conf")" == "example config line" ]] || fail "fresh config not created from example"
check_mode "$B2/hermes-speaker.conf" 600
[[ ! -e "$B2/token" ]] || fail "deploy created a token file unexpectedly"

# Path safety checks reject traversal / unsafe arguments.
if sh "$SPEAKER_DIR/deploy-remote.sh" --base /data/hermes --stage /tmp/evil-stage --stub-dir /usr/bin --backup-tag ok --restart no >/dev/null 2>&1; then
  fail "stage outside base accepted"
fi
if sh "$SPEAKER_DIR/deploy-remote.sh" --base /data/hermes --stage /data/hermes/.new-1 --stub-dir /usr/bin --backup-tag '../../x' --restart no >/dev/null 2>&1; then
  fail "path traversal in backup-tag accepted"
fi
echo "deploy-remote.sh sandbox behavior OK"

# --- 3. Full deploy.sh end-to-end with a fake local ssh when ARM binaries exist ---
REAL_BUILD="${BUILD_DIR:-$SPEAKER_DIR/build/armhf}"
if [[ -f "$REAL_BUILD/hermes-control-armhf" ]] && file -b "$REAL_BUILD/hermes-control-armhf" | grep -q 'ELF 32-bit.*ARM'; then
  FAKESSH="$TMP/fakessh"
  mkdir -p "$FAKESSH"
  cat > "$FAKESSH/ssh" <<'EOF'
#!/usr/bin/env bash
# Minimal ssh CLI emulator: parses -p PORT -o Opt=Val DEST CMD..., then executes
# CMD... locally (so `cat > file` and `sh -s -- args` run against sandbox paths).
set -euo pipefail
args=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    -p) shift 2 ;;
    -o) shift 2 ;;
    *) args+=("$1"); shift ;;
  esac
done
# First remaining element is destination host (discard); rest is remote command.
# Real ssh concatenates remote argv into a shell command string: mimic both forms.
cmd=("${args[@]:1}")
if [[ ${#cmd[@]} -eq 0 ]]; then
  exec sh
elif [[ ${#cmd[@]} -eq 1 ]]; then
  exec sh -c "${cmd[0]}"
else
  exec "${cmd[@]}"
fi
EOF
  chmod 0755 "$FAKESSH/ssh"

  E2EBASE="$TMP/e2e-base"
  E2ESTUB="$TMP/e2e-stubs"
  mkdir -p "$E2EBASE" "$E2ESTUB"
  printf 'E2E-SECRET-TOKEN\n' > "$E2EBASE/token"
  chmod 0600 "$E2EBASE/token"
  printf 'HERMES_SERVER_IP="203.0.113.55"\n' > "$E2EBASE/hermes-speaker.conf"

  PATH="$FAKESSH:$PATH" HERMES_SSH_HOST="" "$SPEAKER_DIR/deploy.sh" \
    --host 192.0.2.99 --ssh-port 2222 \
    --build-dir "$REAL_BUILD" --assets-dir "$SPEAKER_DIR/../assets" \
    --remote-base "$E2EBASE" --stub-dir "$E2ESTUB" --no-restart >/dev/null

  [[ "$(cat "$E2EBASE/token")" == "E2E-SECRET-TOKEN" ]] || fail "E2E token modified"
  [[ "$(cat "$E2EBASE/hermes-speaker.conf")" == 'HERMES_SERVER_IP="203.0.113.55"' ]] || fail "E2E config overwritten"
  [[ -x "$E2EBASE/hermes-control-armhf" ]] || fail "E2E binary missing or not executable"
  [[ -x "$E2ESTUB/hermes-noop_idle" && -x "$E2ESTUB/hermes-noop_exit0" ]] || fail "E2E stubs not installed"
  [[ -f "$E2EBASE/chime-session.wav" ]] || fail "E2E chime-session.wav missing"
  for ms in music-control.sh music-voice.sh music-loop.sh music-stream-run.sh music-deferred-check.sh; do
    [[ -x "$E2EBASE/$ms" ]] || fail "E2E $ms missing or not executable"
  done
  if compgen -G "$E2EBASE/.new-*" >/dev/null; then fail "E2E staging dirs left behind"; fi
  echo "Full deploy.sh E2E against fake local ssh (ARM binaries) OK"
else
  echo "Skipping ARM deploy.sh fake-ssh E2E (no ARM cross binaries at $REAL_BUILD)"
fi

echo "ALL DEPLOY TESTS PASSED"
