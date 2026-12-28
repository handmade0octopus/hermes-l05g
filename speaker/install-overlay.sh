#!/bin/sh
# On-device installer for the flash-free stock service bind-mount masks.
# Run as root on the speaker: sh /data/hermes/install-overlay.sh apply|status|rollback
#
# Persistent writes go ONLY to overlay upper layers:
#   - /usr/bin/hermes-noop_idle and /usr/bin/hermes-noop_exit0 (0755 root:root,
#     upperdir=/cache/.system.overlay/usr/bin — /usr/bin maps to /system/usr/bin)
#   - /chrome/client_auth_indiv (0700 root:root, upperdir=/cache/.chrome.overlay)
# Never touches flash partitions, /boot, ramdisk /init.rc on disk, or U-Boot env.
set -u

BASE="${HERMES_BASE_DIR:-/data/hermes}"
WRAPPER="$BASE/client-auth-indiv-wrapper.sh"
MARKER="hermes-l05g client_auth_indiv wrapper"
CHROME_TARGET="${HERMES_CHROME_HOOK:-/chrome/client_auth_indiv}"
STOCK_BACKUP="${HERMES_CHROME_STOCK:-/chrome/client_auth_indiv.stock}"
BIN_DIR="${HERMES_STUB_BIN_DIR:-/usr/bin}"
IDLE_SRC="${HERMES_NOOP_IDLE:-$BASE/hermes-noop_idle}"
EXIT0_SRC="${HERMES_NOOP_EXIT0:-$BASE/hermes-noop_exit0}"

require_root() {
  if [ "$(id -u)" != "0" ]; then
    echo "Must run as root on the speaker" >&2
    exit 1
  fi
}

install_stub() {
  src="$1"
  dst="$2"
  tmp="$BIN_DIR/.$(basename "$dst").new.$$"
  if [ ! -f "$src" ]; then
    if [ -x "$dst" ]; then return 0; fi
    echo "Missing stub source $src (run deploy.sh first)" >&2
    return 1
  fi
  # Copy to temp + atomic rename: never overwrite a running executable in place (ETXTBSY).
  if ! cp "$src" "$tmp"; then rm -f "$tmp"; return 1; fi
  chmod 0755 "$tmp"
  chown 0:0 "$tmp" 2>/dev/null || true
  if ! mv -f "$tmp" "$dst"; then rm -f "$tmp"; return 1; fi
  return 0
}

is_wrapper() {
  [ -f "$CHROME_TARGET" ] && grep -q "$MARKER" "$CHROME_TARGET" 2>/dev/null
}

apply_all() {
  require_root
  if ! install_stub "$IDLE_SRC" "$BIN_DIR/hermes-noop_idle"; then exit 1; fi
  if ! install_stub "$EXIT0_SRC" "$BIN_DIR/hermes-noop_exit0"; then exit 1; fi
  if [ ! -f "$WRAPPER" ]; then
    echo "Missing $WRAPPER" >&2
    exit 1
  fi

  if [ -e "$STOCK_BACKUP" ]; then
    if [ ! -s "$STOCK_BACKUP" ]; then
      echo "Existing $STOCK_BACKUP is empty; refusing to overwrite or trust it" >&2
      exit 1
    fi
    # Never overwrite an existing .stock backup on re-run.
  else
    if [ ! -f "$CHROME_TARGET" ]; then
      echo "Target $CHROME_TARGET does not exist and no .stock backup exists; refusing" >&2
      exit 1
    fi
    if is_wrapper; then
      echo "$CHROME_TARGET is already the Hermes wrapper but $STOCK_BACKUP is missing; refusing" >&2
      exit 1
    fi
    # On-device backup only. Never download or commit this proprietary stock file.
    tmp_bak="${STOCK_BACKUP}.tmp.$$"
    if ! cp -p "$CHROME_TARGET" "$tmp_bak"; then rm -f "$tmp_bak"; exit 1; fi
    chmod 0700 "$tmp_bak"
    chown 0:0 "$tmp_bak" 2>/dev/null || true
    mv -f "$tmp_bak" "$STOCK_BACKUP"
  fi

  tmp_hook="${CHROME_TARGET}.new.$$"
  if ! cp "$WRAPPER" "$tmp_hook"; then rm -f "$tmp_hook"; exit 1; fi
  chmod 0700 "$tmp_hook"
  chown 0:0 "$tmp_hook" 2>/dev/null || true
  if ! mv -f "$tmp_hook" "$CHROME_TARGET"; then rm -f "$tmp_hook"; exit 1; fi
  sync

  # Ensure music control and helper scripts deployed by deploy.sh are executable.
  for script in music-control.sh music-voice.sh music-loop.sh music-stream-run.sh music-deferred-check.sh; do
    if [ -f "$BASE/$script" ]; then
      chmod 0755 "$BASE/$script"
    fi
  done

  # Also apply bind masks immediately for future execs in this boot.
  sh "$BASE/stock-services.sh" apply || true
  echo "Installed stubs in $BIN_DIR (0755) and wrapper at $CHROME_TARGET (0700)."
  echo "Reboot once so Android init starts all masked services cleanly from line 248."
}

status_all() {
  for f in "$BIN_DIR/hermes-noop_idle" "$BIN_DIR/hermes-noop_exit0"; do
    if [ -x "$f" ]; then echo "$f present"; else echo "$f MISSING"; fi
  done
  if [ -s "$STOCK_BACKUP" ]; then echo "$STOCK_BACKUP present"; else echo "$STOCK_BACKUP MISSING"; fi
  if is_wrapper; then echo "wrapper=installed"; else echo "wrapper=not-installed"; fi
  sh "$BASE/stock-services.sh" status
}

rollback_all() {
  require_root
  if [ ! -s "$STOCK_BACKUP" ]; then
    echo "$STOCK_BACKUP missing or empty; refusing rollback (never delete .stock)" >&2
    exit 1
  fi
  tmp_rb="${CHROME_TARGET}.rb.$$"
  if ! cp "$STOCK_BACKUP" "$tmp_rb"; then rm -f "$tmp_rb"; exit 1; fi
  chmod 0700 "$tmp_rb"
  chown 0:0 "$tmp_rb" 2>/dev/null || true
  if ! mv -f "$tmp_rb" "$CHROME_TARGET"; then rm -f "$tmp_rb"; exit 1; fi
  # Unmount RAM bind mounts (paths as resolved in /proc/mounts).
  for mnt in /system/bin/mute_service /system/bin/input_service /chrome/bin/iot_audio_capture /chrome/cast_cli; do
    if grep -q " $mnt " /proc/mounts; then umount "$mnt" 2>/dev/null || true; fi
  done
  sync
  echo "Restored original hook from $STOCK_BACKUP (backup kept on device) and unmounted bind masks."
  echo "Reboot to return init services to their stock startup state."
}

case "${1:-status}" in
  apply) apply_all ;;
  status) status_all ;;
  rollback) rollback_all ;;
  *) echo "Usage: install-overlay.sh apply|status|rollback" >&2; exit 2 ;;
esac
