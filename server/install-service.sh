#!/usr/bin/env bash
# Render and install the systemd --user unit (and optional KWS drop-in) for the
# Hermes L05G speaker bridge. Safe by default: without --apply it prints the unit
# (and KWS drop-in, if selected) to stdout and touches nothing.
#
# Usage:
#   ./install-service.sh --speaker-ip 192.0.2.20 [options]            # print to stdout
#   ./install-service.sh --speaker-ip 192.0.2.20 --apply [options]    # install
# Options:
#   --python PATH        Python interpreter of bridge venv (auto-detect)
#   --state-dir DIR      Bridge state/token/cache dir (default ~/.local/share/hermes-l05g)
#   --bind-ip IP         Address server sockets bind to (default 0.0.0.0)
#   --gateway-url URL    Hermes gateway URL (default http://127.0.0.1:8642)
#   --asr-device DEV     ASR/KWS compute device: cuda or cpu (default cuda)
#   --kws-backend NAME   whisper_win | pyopen_wakeword | raven | none (default none)
#   --kws-config PATH    deploy_config.json for whisper_win (required for whisper_win)
#   --with-music-service Also render/install hermes-music.service (music + /api/volumes API)
#   --enable-linger      With --apply also run `loginctl enable-linger "$USER"`
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN=""
STATE_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/hermes-l05g"
SPEAKER_IP="${HERMES_SPEAKER_IP:-}"
BIND_IP="${HERMES_SPEAKER_BIND:-0.0.0.0}"
GATEWAY_URL="${HERMES_SPEAKER_GATEWAY_URL:-http://127.0.0.1:8642}"
ASR_DEVICE="${HERMES_SPEAKER_LIVE_DEVICE:-cuda}"
KWS_BACKEND="none"
KWS_CONFIG="${HERMES_SPEAKER_KWS_CONFIG:-}"
APPLY=0
ENABLE_LINGER=0
WITH_MUSIC=0

while [ $# -gt 0 ]; do
    case "$1" in
        --python) PYTHON_BIN="$2"; shift 2 ;;
        --state-dir) STATE_DIR="$2"; shift 2 ;;
        --speaker-ip) SPEAKER_IP="$2"; shift 2 ;;
        --bind-ip) BIND_IP="$2"; shift 2 ;;
        --gateway-url) GATEWAY_URL="$2"; shift 2 ;;
        --asr-device) ASR_DEVICE="$2"; shift 2 ;;
        --kws-backend) KWS_BACKEND="$2"; shift 2 ;;
        --kws-config) KWS_CONFIG="$2"; shift 2 ;;
        --with-music-service) WITH_MUSIC=1; shift ;;
        --apply) APPLY=1; shift ;;
        --dry-run) APPLY=0; shift ;;
        --enable-linger) ENABLE_LINGER=1; shift ;;
        -h|--help) sed -n '2,23p' "$0"; exit 0 ;;
        *) echo "Unknown option: $1" >&2; exit 2 ;;
    esac
done

if [ -z "$SPEAKER_IP" ]; then
    echo "ERROR: --speaker-ip <IP> (or HERMES_SPEAKER_IP) is required." >&2
    exit 2
fi
case "$KWS_BACKEND" in
    whisper_win)
        if [ -z "$KWS_CONFIG" ]; then
            echo "ERROR: --kws-config PATH is required for --kws-backend whisper_win" >&2
            exit 2
        fi
        ;;
    pyopen_wakeword|raven|none) ;;
    *) echo "ERROR: unknown --kws-backend '$KWS_BACKEND' (expected whisper_win, pyopen_wakeword, raven, none)" >&2; exit 2 ;;
esac

if [ -z "$PYTHON_BIN" ]; then
    for cand in "$HOME/.local/share/hermes-l05g/venv/bin/python" "$HERE/../.venv/bin/python" "$HOME/.hermes/venvs/wilga/bin/python"; do
        if [ -x "$cand" ]; then PYTHON_BIN="$cand"; break; fi
    done
    [ -n "$PYTHON_BIN" ] || PYTHON_BIN="$(command -v python3)"
fi
if [ ! -x "$PYTHON_BIN" ]; then
    echo "ERROR: Python interpreter not found or not executable: $PYTHON_BIN" >&2
    exit 1
fi

ASR_COMPUTE="int8"
SITE_PACKAGES="$("$PYTHON_BIN" -c 'import site; print(site.getsitepackages()[0])' 2>/dev/null || true)"
CUDA_LIBS=""
if [ -n "$SITE_PACKAGES" ]; then
    for sub in nvidia/cublas/lib nvidia/cudnn/lib; do
        if [ -d "$SITE_PACKAGES/$sub" ]; then
            if [ -z "$CUDA_LIBS" ]; then CUDA_LIBS="$SITE_PACKAGES/$sub"; else CUDA_LIBS="$CUDA_LIBS:$SITE_PACKAGES/$sub"; fi
        fi
    done
fi

export UNIT_SERVER_DIR="$HERE" UNIT_STATE_DIR="$STATE_DIR" UNIT_SPEAKER_IP="$SPEAKER_IP"
export UNIT_BIND_IP="$BIND_IP" UNIT_GATEWAY_URL="$GATEWAY_URL" UNIT_ASR_DEVICE="$ASR_DEVICE"
export UNIT_ASR_COMPUTE="$ASR_COMPUTE" UNIT_PYTHON_BIN="$PYTHON_BIN" UNIT_CUDA_LIB_PATH="$CUDA_LIBS"
export UNIT_HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"

UNIT_TEXT="$(python3 - "$HERE/systemd/hermes-speaker-audio.service.in" <<'PYEOF'
import os, sys
with open(sys.argv[1], encoding="utf-8") as fh:
    text = fh.read()
mapping = {
    "__SERVER_DIR__": os.environ["UNIT_SERVER_DIR"],
    "__STATE_DIR__": os.environ["UNIT_STATE_DIR"],
    "__SPEAKER_IP__": os.environ["UNIT_SPEAKER_IP"],
    "__BIND_IP__": os.environ["UNIT_BIND_IP"],
    "__GATEWAY_URL__": os.environ["UNIT_GATEWAY_URL"],
    "__ASR_DEVICE__": os.environ["UNIT_ASR_DEVICE"],
    "__ASR_COMPUTE__": os.environ["UNIT_ASR_COMPUTE"],
    "__PYTHON_BIN__": os.environ["UNIT_PYTHON_BIN"],
    "__CUDA_LIB_PATH__": os.environ["UNIT_CUDA_LIB_PATH"],
    "__HERMES_HOME__": os.environ["UNIT_HERMES_HOME"],
}
for key, val in mapping.items():
    text = text.replace(key, val)
leftover = [line for line in text.splitlines() if "__" in line]
if leftover:
    raise SystemExit(f"Unsubstituted placeholders remain: {leftover}")
print(text, end="")
PYEOF
)"

DROPIN_TEXT=""
if [ "$KWS_BACKEND" != "none" ]; then
    if [ "$KWS_BACKEND" = "whisper_win" ]; then
        DROPIN_TEXT="[Service]
Environment=HERMES_SPEAKER_KWS_BACKEND=whisper_win
Environment=HERMES_SPEAKER_KWS_CONFIG=$KWS_CONFIG
Environment=HERMES_SPEAKER_ASR_PRESET=improved_prompt"
    elif [ "$KWS_BACKEND" = "pyopen_wakeword" ]; then
        DROPIN_TEXT="[Service]
Environment=HERMES_SPEAKER_WAKE_LANGUAGE=en
Environment=HERMES_SPEAKER_TTS_LANG=en
Environment=HERMES_SPEAKER_VOICE=emma
Environment=HERMES_SPEAKER_KWS_BACKEND=pyopen_wakeword
Environment=HERMES_SPEAKER_KWS_THRESHOLD=0.6
Environment=HERMES_SPEAKER_KWS_CONFIRM_FRAMES=3"
    elif [ "$KWS_BACKEND" = "raven" ]; then
        DROPIN_TEXT="[Service]
Environment=HERMES_SPEAKER_KWS_BACKEND=raven
Environment=HERMES_SPEAKER_WAKE_TEMPLATES=$STATE_DIR/wake-templates"
    fi
fi

MUSIC_UNIT_TEXT=""
if [ "$WITH_MUSIC" -eq 1 ]; then
    export UNIT_SERVER_DIR UNIT_STATE_DIR UNIT_PYTHON_BIN UNIT_SPEAKER_IP
    MUSIC_UNIT_TEXT="$(python3 - "$HERE/systemd/hermes-music.service.in" <<'PYEOF'
import os, sys
with open(sys.argv[1], encoding="utf-8") as fh:
    text = fh.read()
mapping = {
    "__SERVER_DIR__": os.environ["UNIT_SERVER_DIR"],
    "__STATE_DIR__": os.environ["UNIT_STATE_DIR"],
    "__PYTHON_BIN__": os.environ["UNIT_PYTHON_BIN"],
    "__SPEAKER_IP__": os.environ["UNIT_SPEAKER_IP"],
}
for key, val in mapping.items():
    text = text.replace(key, val)
leftover = [line for line in text.splitlines() if "__" in line]
if leftover:
    raise SystemExit(f"Unsubstituted placeholders remain: {leftover}")
print(text, end="")
PYEOF
)"
fi

if [ "$APPLY" -eq 0 ]; then
    printf '%s\n' "$UNIT_TEXT"
    if [ -n "$DROPIN_TEXT" ]; then
        echo
        echo "# --- drop-in: 90-kws-backend.conf ---"
        printf '%s\n' "$DROPIN_TEXT"
    fi
    if [ -n "$MUSIC_UNIT_TEXT" ]; then
        echo
        echo "# --- music unit: hermes-music.service ---"
        printf '%s\n' "$MUSIC_UNIT_TEXT"
    fi
    exit 0
fi

UNIT_DIR="$HOME/.config/systemd/user"
DROPIN_DIR="$UNIT_DIR/hermes-speaker-audio.service.d"
mkdir -p "$UNIT_DIR" "$STATE_DIR"
chmod 700 "$STATE_DIR" || true
printf '%s\n' "$UNIT_TEXT" > "$UNIT_DIR/hermes-speaker-audio.service"
echo "Installed $UNIT_DIR/hermes-speaker-audio.service"

if [ -n "$DROPIN_TEXT" ]; then
    mkdir -p "$DROPIN_DIR"
    printf '%s\n' "$DROPIN_TEXT" > "$DROPIN_DIR/90-kws-backend.conf"
    echo "Installed $DROPIN_DIR/90-kws-backend.conf"
fi

if [ "$ENABLE_LINGER" -eq 1 ] && [ -n "${USER:-}" ]; then
    loginctl enable-linger "$USER" || echo "WARNING: loginctl enable-linger failed; run it manually if needed." >&2
fi

if [ -n "$MUSIC_UNIT_TEXT" ]; then
    printf '%s\n' "$MUSIC_UNIT_TEXT" > "$UNIT_DIR/hermes-music.service"
    echo "Installed $UNIT_DIR/hermes-music.service"
fi

systemctl --user daemon-reload
echo "Next steps:"
echo "  1. systemctl --user enable --now hermes-speaker-audio.service"
echo "  2. systemctl --user status hermes-speaker-audio.service"
echo "  3. journalctl --user -u hermes-speaker-audio.service -f"
if [ -n "$MUSIC_UNIT_TEXT" ]; then
    echo "Music service (shares bridge token via state-dir/token; set HERMES_YTDLP_BIN in a drop-in for YouTube):"
    echo "  systemctl --user enable --now hermes-music.service"
fi
