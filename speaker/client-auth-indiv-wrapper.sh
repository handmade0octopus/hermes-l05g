#!/bin/sh
# hermes-l05g client_auth_indiv wrapper (installed at /chrome/client_auth_indiv).
# Executed by stock init.rc early (`exec /chrome/client_auth_indiv ...`) before
# `start mute_service`, and before `/` is remounted rw. Bind mounts only change
# the RAM mount table, so they work while `/` is read-only.
# Uses shell builtins plus /bin/mount only; then delegates to the untouched
# on-device backup /chrome/client_auth_indiv.stock (never publish that backup).

IDLE=/usr/bin/hermes-noop_idle
EXIT0=/usr/bin/hermes-noop_exit0
MOUNT=/bin/mount
if [ ! -x "$MOUNT" ]; then MOUNT=mount; fi

is_mounted() {
  key="$1"
  while read -r _dev mnt _rest; do
    if [ "$mnt" = "$key" ]; then return 0; fi
  done < /proc/mounts
  return 1
}

bind_mask() {
  target="$1"
  source="$2"
  # $3 is the resolved mountpoint path expected in /proc/mounts (/bin -> /system/bin).
  mkey="$3"
  if is_mounted "$mkey"; then return 0; fi
  if [ ! -x "$source" ]; then return 0; fi
  "$MOUNT" -o bind "$source" "$target" 2>/dev/null || true
}

bind_mask /bin/mute_service "$IDLE" /system/bin/mute_service
bind_mask /bin/input_service "$IDLE" /system/bin/input_service
bind_mask /chrome/bin/iot_audio_capture "$EXIT0" /chrome/bin/iot_audio_capture
bind_mask /chrome/cast_cli "$EXIT0" /chrome/cast_cli

exec /chrome/client_auth_indiv.stock "$@"
