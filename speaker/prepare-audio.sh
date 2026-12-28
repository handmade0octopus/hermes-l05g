#!/bin/sh
# Prepare L05G audio hardware for Hermes without flashing any partition.
BASE="${HERMES_BASE_DIR:-/data/hermes}"
# shellcheck source=hermes-env.sh
. "$BASE/hermes-env.sh"
export HERMES_BASE_DIR="$BASE"

# Stop running stock services cleanly through Android init BEFORE binding stubs.
# Never SIGKILL mute_service/input_service directly: they are non-oneshot init
# services, so init respawns them and they re-grab pcmC0D3c (hw:0,3).
for svc in mute_service input_service iot_audio cast_receiver; do
  if command -v setprop >/dev/null 2>&1; then
    setprop ctl.stop "$svc" 2>/dev/null || true
  elif command -v stop >/dev/null 2>&1; then
    stop "$svc" 2>/dev/null || true
  fi
done

# Keep stock time_show running so CLOCK mode has its /tmp/12778 IPC endpoint.
if command -v getprop >/dev/null 2>&1; then
  if [ "$(getprop init.svc.time_show 2>/dev/null)" != "running" ] && command -v start >/dev/null 2>&1; then
    start time_show 2>/dev/null || true
  fi
fi

# Bind-mount inert stubs over stock binaries so future starts exec stubs.
sh "$BASE/stock-services.sh" apply

# Hardware ALSA controls (playback PCM is hw:0,2; capture PCM is hw:0,3).
# Note: amixer 'Master' is an OEM softvol with a null slave and is NOT set here;
# real playback gain is TAS5805 register 0x4C applied by the C++ daemon below.
amixer -c "$HERMES_ALSA_CARD" sset 'SPK unmute' on
sh "$BASE/volume-guard.sh" restore || true
amixer -c "$HERMES_ALSA_CARD" sset 'Audio In Source' 'VAD'
amixer -c "$HERMES_ALSA_CARD" sset 'pdm gain' "$HERMES_MIC_GAIN"
