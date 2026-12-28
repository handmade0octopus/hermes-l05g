#!/usr/bin/env bash
# Deploy built Hermes speaker binaries, shell scripts and chime WAVs to a rooted
# Xiaomi L05G speaker over SSH (default port 2222, user root).
#
# Transport uses `ssh ... 'cat > ...'` streaming, so it works with Dropbear on the
# speaker (which has no sftp-server and may not support modern SFTP-mode scp) and
# needs only an `ssh` client on the host.
#
# Safety properties:
#   - Uploads to a staging dir $REMOTE_BASE/.new-<pid> on the same UBIFS filesystem.
#   - Replaced files are backed up to $REMOTE_BASE/.bak-<timestamp> before rename.
#   - Never overwrites an existing hermes-speaker.conf (installs .example only if missing).
#   - Never touches /data/hermes/token contents, mic-muted, volume-state, music-volume or recordings.
#   - Never touches /boot, raw flash partitions, U-Boot env, or stock squashfs.
#   - --dry-run prints the complete plan and performs ZERO network calls.
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd)"

HOST="${HERMES_SSH_HOST:-}"
SSH_PORT="${HERMES_SSH_PORT:-2222}"
SSH_USER="${HERMES_SSH_USER:-root}"
BUILD_DIR="${BUILD_DIR:-$SCRIPT_DIR/build/armhf}"
ASSETS_DIR="${ASSETS_DIR:-$REPO_ROOT/assets}"
REMOTE_BASE="${HERMES_REMOTE_BASE:-/data/hermes}"
STUB_DIR="${HERMES_STUB_BIN_DIR:-/usr/bin}"
RESTART="yes"
DRY_RUN=0

usage() {
  cat <<EOF
Usage: $0 [options]
  --host HOST          Speaker IP/hostname (or user@host), or HERMES_SSH_HOST env.
  --ssh-port PORT      SSH port (default 2222, or HERMES_SSH_PORT env).
  --ssh-user USER      SSH user when --host has no user@ (default root, or HERMES_SSH_USER).
  --build-dir DIR      Cross-compiled binaries dir (default: speaker/build/armhf or BUILD_DIR).
  --assets-dir DIR     Chime WAV directory (default: assets/).
  --remote-base DIR    Remote install dir (default: /data/hermes, or HERMES_REMOTE_BASE).
  --stub-dir DIR       Directory for no-op stubs (default: /usr/bin, or HERMES_STUB_BIN_DIR).
  --no-restart         Install files without stopping/restarting services.
  --dry-run            Print actions only; never invoke ssh or touch the network.
  -h, --help           Show this help.

Examples:
  $0 --host <SPEAKER_IP> --build-dir speaker/build/armhf
  HERMES_SSH_HOST=<SPEAKER_IP> $0 --dry-run
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host)         [[ $# -ge 2 ]] || { echo "--host requires a value" >&2; exit 2; }; HOST="$2"; shift 2 ;;
    --ssh-port)     [[ $# -ge 2 ]] || { echo "--ssh-port requires a value" >&2; exit 2; }; SSH_PORT="$2"; shift 2 ;;
    --ssh-user)     [[ $# -ge 2 ]] || { echo "--ssh-user requires a value" >&2; exit 2; }; SSH_USER="$2"; shift 2 ;;
    --build-dir)    [[ $# -ge 2 ]] || { echo "--build-dir requires a value" >&2; exit 2; }; BUILD_DIR="$2"; shift 2 ;;
    --assets-dir)   [[ $# -ge 2 ]] || { echo "--assets-dir requires a value" >&2; exit 2; }; ASSETS_DIR="$2"; shift 2 ;;
    --remote-base)  [[ $# -ge 2 ]] || { echo "--remote-base requires a value" >&2; exit 2; }; REMOTE_BASE="$2"; shift 2 ;;
    --stub-dir)     [[ $# -ge 2 ]] || { echo "--stub-dir requires a value" >&2; exit 2; }; STUB_DIR="$2"; shift 2 ;;
    --no-restart)   RESTART="no"; shift ;;
    --dry-run)      DRY_RUN=1; shift ;;
    -h|--help)      usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -z "$HOST" ]]; then
  echo "ERROR: speaker host is required (--host or HERMES_SSH_HOST)" >&2
  exit 2
fi
if [[ ! "$SSH_PORT" =~ ^[0-9]+$ ]] || (( SSH_PORT < 1 || SSH_PORT > 65535 )); then
  echo "ERROR: invalid SSH port: $SSH_PORT" >&2
  exit 2
fi
if [[ ! "$REMOTE_BASE" =~ ^/[A-Za-z0-9._/-]+$ ]]; then
  echo "ERROR: unsafe --remote-base: $REMOTE_BASE" >&2
  exit 2
fi
if [[ ! "$STUB_DIR" =~ ^/[A-Za-z0-9._/-]+$ ]]; then
  echo "ERROR: unsafe stub dir: $STUB_DIR" >&2
  exit 2
fi

if [[ "$HOST" == *@* ]]; then
  DEST="$HOST"
else
  [[ "$SSH_USER" =~ ^[A-Za-z0-9._-]+$ ]] || { echo "ERROR: invalid ssh user: $SSH_USER" >&2; exit 2; }
  DEST="$SSH_USER@$HOST"
fi

# Canonical file sets deployed into $REMOTE_BASE.
SCRIPT_FILES=(
  hermes-env.sh
  start-wake.sh stop-wake.sh control-loop.sh control-command.sh prepare-audio.sh stream-mic.sh
  ask-hermes.sh led.sh stock-services.sh hermes-control-daemon.sh mute-guard.sh volume-guard.sh
  display-control.sh display-loop.sh night-guard.sh record-wake-samples.sh record-walkaround-30s.sh
  install-overlay.sh client-auth-indiv-wrapper.sh
  music-control.sh music-voice.sh music-loop.sh music-stream-run.sh music-deferred-check.sh
)
CONFIG_FILES=(hermes-speaker.conf.example)
BINARIES=(
  hermes-control-armhf auto-volume-local-armhf display-segments-armhf input-key-listener-armhf
  stock-display-net-armhf stock-display-ipc-armhf display-write4-armhf is31fl3236-dump-armhf
  input-event-logger-armhf hermes-noop_idle hermes-noop_exit0
)
WAVS=(chime-accepted.wav chime-armed.wav chime-followup.wav chime-timeout.wav chime-session.wav)

LOCAL_PATHS=()
REMOTE_NAMES=()
for f in "${SCRIPT_FILES[@]}" "${CONFIG_FILES[@]}"; do
  LOCAL_PATHS+=("$SCRIPT_DIR/$f"); REMOTE_NAMES+=("$f")
done
for b in "${BINARIES[@]}"; do
  LOCAL_PATHS+=("$BUILD_DIR/$b"); REMOTE_NAMES+=("$b")
done
for w in "${WAVS[@]}"; do
  LOCAL_PATHS+=("$ASSETS_DIR/$w"); REMOTE_NAMES+=("$w")
done

missing=0
for i in "${!LOCAL_PATHS[@]}"; do
  p="${LOCAL_PATHS[$i]}"
  if [[ ! -s "$p" ]]; then
    echo "MISSING local file: $p" >&2
    missing=$((missing + 1))
  fi
done
if (( missing > 0 )); then
  echo "ERROR: $missing required file(s) missing or empty. Run speaker/build-armhf.sh first." >&2
  exit 1
fi

# Verify cross-compiled binaries are ARM ELF when `file` is available (real deploy only warning).
if command -v file >/dev/null 2>&1; then
  for b in "${BINARIES[@]}"; do
    desc="$(file -b "$BUILD_DIR/$b" 2>/dev/null || true)"
    if [[ "$desc" != *"ELF 32-bit"*ARM* ]]; then
      if [[ "$DRY_RUN" -eq 1 ]]; then
        echo "WARNING: $b does not look like 32-bit ARM ELF: $desc" >&2
      else
        echo "ERROR: $b is not a 32-bit ARM ELF binary ($desc). Build with build-armhf.sh." >&2
        exit 1
      fi
    fi
  done
fi

STAGE="$REMOTE_BASE/.new-$$"
BK_TAG="$(date +%Y%m%d-%H%M%S)"
SSH_OPTS=(-p "$SSH_PORT" -o ConnectTimeout=10)

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "DRY RUN - no ssh commands will be executed, no network calls made."
  echo "Target destination : $DEST (port $SSH_PORT)"
  echo "Remote base dir    : $REMOTE_BASE"
  echo "Staging dir        : $STAGE"
  echo "Backup dir         : $REMOTE_BASE/.bak-$BK_TAG (only files being replaced)"
  echo "Stub install dir   : $STUB_DIR/hermes-noop_idle and $STUB_DIR/hermes-noop_exit0 (0755 root:root)"
  echo "Config policy      : install hermes-speaker.conf from .example ONLY if missing; never overwrite token"
  echo "Transport          : ssh + remote 'cat >' streaming (no sftp-server/scp required)"
  echo ""
  echo "Planned commands:"
  printf '[dry-run] '; printf '%q ' ssh "${SSH_OPTS[@]}" "$DEST" "mkdir -p '$STAGE'"; printf '\n'
  for i in "${!LOCAL_PATHS[@]}"; do
    printf '[dry-run] '; printf '%q ' ssh "${SSH_OPTS[@]}" "$DEST" "cat > '$STAGE/${REMOTE_NAMES[$i]}'"
    printf '< %q\n' "${LOCAL_PATHS[$i]}"
  done
  printf '[dry-run] '; printf '%q ' ssh "${SSH_OPTS[@]}" "$DEST" sh -s -- \
    --base "$REMOTE_BASE" --stage "$STAGE" --stub-dir "$STUB_DIR" --backup-tag "$BK_TAG" --restart "$RESTART"
  printf '< %q\n' "$SCRIPT_DIR/deploy-remote.sh"
  if [[ "$RESTART" == "yes" ]]; then
    echo "[dry-run] remote will stop old wake loops/daemon and run: sh $REMOTE_BASE/start-wake.sh"
  else
    echo "[dry-run] --no-restart: remote services left untouched."
  fi
  exit 0
fi

command -v ssh >/dev/null 2>&1 || { echo "ERROR: ssh client not found in PATH" >&2; exit 1; }

cleanup_remote_stage() {
  # shellcheck disable=SC2029 # STAGE is constructed locally and regex-validated above
  ssh "${SSH_OPTS[@]}" "$DEST" "rm -rf '$STAGE'" >/dev/null 2>&1 || true
}
on_deploy_exit() {
  local rc=$?
  if (( rc != 0 )); then cleanup_remote_stage; fi
  exit "$rc"
}
trap on_deploy_exit EXIT

echo "Creating staging directory $STAGE on $DEST ..."
# shellcheck disable=SC2029 # STAGE is constructed locally and regex-validated above
ssh "${SSH_OPTS[@]}" "$DEST" "mkdir -p '$STAGE'"

for i in "${!LOCAL_PATHS[@]}"; do
  src="${LOCAL_PATHS[$i]}"
  name="${REMOTE_NAMES[$i]}"
  echo "Uploading $name ..."
  # shellcheck disable=SC2029 # STAGE/name are regex-validated local identifiers
  ssh "${SSH_OPTS[@]}" "$DEST" "cat > '$STAGE/$name'" < "$src"
done

echo "Running atomic install on $DEST ..."
ssh "${SSH_OPTS[@]}" "$DEST" sh -s -- \
  --base "$REMOTE_BASE" --stage "$STAGE" --stub-dir "$STUB_DIR" --backup-tag "$BK_TAG" --restart "$RESTART" \
  < "$SCRIPT_DIR/deploy-remote.sh"

trap - EXIT
