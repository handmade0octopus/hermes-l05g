#!/bin/sh
# Apply or inspect in-RAM bind-mount masks over stock mic/audio service binaries.
# Stock binaries on flash are never modified and stock services are not killed
# with SIGKILL loops here (Android init would respawn non-oneshot services).
# Persistent early-boot hook lives at /chrome/client_auth_indiv (see
# install-overlay.sh); stubs live in /usr/bin on the persistent /system overlay.
set -u

IDLE="${HERMES_NOOP_IDLE:-/usr/bin/hermes-noop_idle}"
EXIT0="${HERMES_NOOP_EXIT0:-/usr/bin/hermes-noop_exit0}"

# Mountpoint comparison: /bin is a symlink to /system/bin, and /proc/mounts
# records the resolved path (/system/bin/...). Compare field 2 exactly.
is_mounted() {
  target="$1"
  while read -r _dev mnt _rest; do
    if [ "$mnt" = "$target" ]; then return 0; fi
  done < /proc/mounts
  return 1
}

mount_key() {
  case "$1" in
    /bin/*) printf '/system%s' "$1" ;;
    *) printf '%s' "$1" ;;
  esac
}

apply_mask() {
  target="$1"
  source="$2"
  if [ ! -x "$source" ]; then
    printf 'Missing executable stub: %s\n' "$source" >&2
    return 1
  fi
  mkey=$(mount_key "$target")
  if is_mounted "$mkey"; then
    return 0
  fi
  if mount -o bind "$source" "$target"; then
    return 0
  fi
  printf 'Failed to bind %s over %s\n' "$source" "$target" >&2
  return 1
}

case "${1:-apply}" in
  apply)
    rc=0
    apply_mask /bin/mute_service "$IDLE" || rc=1
    apply_mask /bin/input_service "$IDLE" || rc=1
    apply_mask /chrome/bin/iot_audio_capture "$EXIT0" || rc=1
    apply_mask /chrome/cast_cli "$EXIT0" || rc=1
    exit "$rc"
    ;;
  status)
    for target in /bin/mute_service /bin/input_service /chrome/bin/iot_audio_capture /chrome/cast_cli; do
      mkey=$(mount_key "$target")
      if is_mounted "$mkey"; then masked=1; else masked=0; fi
      printf '%s masked=%s\n' "$target" "$masked"
    done
    for svc in mute_service input_service iot_audio cast_receiver; do
      printf '%s=%s\n' "$svc" "$(getprop "init.svc.$svc" 2>/dev/null)"
    done
    ;;
  *)
    echo "Usage: stock-services.sh apply|status" >&2
    exit 2
    ;;
esac
