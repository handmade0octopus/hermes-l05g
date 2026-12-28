#!/bin/sh
# Runs ON the target (piped via `ssh ... sh -s -- ARGS < deploy-remote.sh`).
# Installs files from a staging directory into $BASE atomically (rename on the
# same filesystem), backs up replaced files to $BASE/.bak-<tag>, installs the
# two no-op stubs into $STUB_DIR with 0755 root:root, creates hermes-speaker.conf
# only if missing, never touches token or user state files, and optionally
# restarts services via start-wake.sh. All staged *.sh (including music-*.sh) are
# installed with mode 0700 so nc -e and subshells can execute them directly.
set -eu

BASE="/data/hermes"
STAGE=""
STUB_DIR="/usr/bin"
BACKUP_TAG=""
RESTART="yes"

while [ $# -gt 0 ]; do
  case "$1" in
    --base) BASE="$2"; shift 2 ;;
    --stage) STAGE="$2"; shift 2 ;;
    --stub-dir) STUB_DIR="$2"; shift 2 ;;
    --backup-tag) BACKUP_TAG="$2"; shift 2 ;;
    --restart) RESTART="$2"; shift 2 ;;
    *) echo "Unknown remote-install option: $1" >&2; exit 2 ;;
  esac
done

case "$BASE" in
  /*) ;;
  *) echo "--base must be an absolute path" >&2; exit 2 ;;
esac
case "$STAGE" in
  "$BASE"/.new-*) ;;
  *) echo "--stage must be a .new-* directory directly inside $BASE" >&2; exit 2 ;;
esac
case "$STAGE" in
  *..*|*[!A-Za-z0-9._/-]*)
    echo "Unsafe --stage path" >&2
    exit 2
    ;;
esac
case "$STUB_DIR" in
  /*) ;;
  *) echo "--stub-dir must be absolute" >&2; exit 2 ;;
esac
case "$STUB_DIR" in
  *[!A-Za-z0-9._/-]*) echo "Unsafe --stub-dir path" >&2; exit 2 ;;
esac
case "$BACKUP_TAG" in
  ''|*[!0-9A-Za-z-]*) echo "Invalid --backup-tag" >&2; exit 2 ;;
esac
case "$RESTART" in
  yes|no) ;;
  *) echo "--restart must be yes or no" >&2; exit 2 ;;
esac
if [ ! -d "$STAGE" ]; then
  echo "Staging directory missing: $STAGE" >&2
  exit 1
fi

BK="$BASE/.bak-$BACKUP_TAG"

backup_if_exists() {
  target="$1"
  if [ -f "$target" ]; then
    if [ ! -d "$BK" ]; then
      mkdir -p "$BK"
      chmod 0700 "$BK" 2>/dev/null || true
    fi
    cp -p "$target" "$BK/$(basename "$target")" 2>/dev/null || cp "$target" "$BK/$(basename "$target")"
  fi
}

stop_schedule_daemon() {
  pidfile="$BASE/night-schedule.pid"
  if [ -f "$pidfile" ]; then
    pid=$(cat "$pidfile" 2>/dev/null || true)
    case "$pid" in
      ''|*[!0-9]*) ;;
      *)
        if [ "$pid" != "$$" ] && [ -r "/proc/$pid/cmdline" ]; then
          cmd=$(tr '\000' ' ' 2>/dev/null < "/proc/$pid/cmdline" || true)
          case "$cmd" in
            *night-guard.sh*daemon*) kill "$pid" 2>/dev/null || true ;;
          esac
        fi
        ;;
    esac
    rm -f "$pidfile"
  fi
}

install_stub_atomic() {
  src="$1"
  dst="$2"
  tmp="$STUB_DIR/.$(basename "$dst").new.$$"
  if ! cp "$src" "$tmp"; then rm -f "$tmp"; return 1; fi
  chmod 0755 "$tmp"
  if [ "$(id -u)" = "0" ]; then chown 0:0 "$tmp" 2>/dev/null || true; fi
  if ! mv -f "$tmp" "$dst"; then rm -f "$tmp"; return 1; fi
}

# 1. Stop running Hermes processes cleanly using the pre-update scripts so new
#    binaries are never started half-updated. Never touch the daemon socket client
#    for non-runtime commands. Also restart control daemon + schedule loop below.
if [ "$RESTART" = "yes" ]; then
  if [ -f "$BASE/stop-wake.sh" ]; then sh "$BASE/stop-wake.sh" >/dev/null 2>&1 || true; fi
  if [ -f "$BASE/hermes-control-daemon.sh" ]; then sh "$BASE/hermes-control-daemon.sh" stop >/dev/null 2>&1 || true; fi
  stop_schedule_daemon
fi

# 2. Atomically install staged files (mv within the same filesystem -> rename(2)).
for staged in "$STAGE"/*; do
  [ -f "$staged" ] || continue
  name="${staged##*/}"
  dest="$BASE/$name"
  backup_if_exists "$dest"
  mv -f "$staged" "$dest"
  case "$name" in
    *.sh)
      chmod 0700 "$dest"
      ;;
    hermes-speaker.conf.example)
      chmod 0600 "$dest"
      ;;
    *.wav)
      chmod 0644 "$dest"
      ;;
    hermes-noop_idle|hermes-noop_exit0)
      chmod 0755 "$dest"
      ;;
    *)
      # Compiled ELF binaries (-armhf and any future static binaries).
      chmod 0755 "$dest"
      ;;
  esac
  if [ "$(id -u)" = "0" ]; then chown 0:0 "$dest" 2>/dev/null || true; fi
done

# 3. Install stubs into /usr/bin (or --stub-dir) with 0755 so chrome user can exec.
install_stub_atomic "$BASE/hermes-noop_idle" "$STUB_DIR/hermes-noop_idle"
install_stub_atomic "$BASE/hermes-noop_exit0" "$STUB_DIR/hermes-noop_exit0"

# 4. Install config example as active config ONLY if user has none.
if [ ! -e "$BASE/hermes-speaker.conf" ] && [ -f "$BASE/hermes-speaker.conf.example" ]; then
  cp "$BASE/hermes-speaker.conf.example" "$BASE/hermes-speaker.conf"
  chmod 0600 "$BASE/hermes-speaker.conf"
  if [ "$(id -u)" = "0" ]; then chown 0:0 "$BASE/hermes-speaker.conf" 2>/dev/null || true; fi
  echo "Created default $BASE/hermes-speaker.conf - set HERMES_SERVER_IP before use."
fi

# 5. Harden token permissions if present; NEVER create, overwrite or back up token.
if [ -f "$BASE/token" ]; then
  chmod 0600 "$BASE/token"
else
  echo "WARNING: $BASE/token does not exist. Create it (mode 0600) matching the server token." >&2
fi

# 6. Remove now-empty staging directory, sync UBIFS, restart via start-wake.sh.
rmdir "$STAGE" 2>/dev/null || true
sync

if [ "$RESTART" = "yes" ]; then
  sh "$BASE/start-wake.sh"
fi

echo "Hermes speaker deployment complete in $BASE (backups of replaced files in $BK)."
