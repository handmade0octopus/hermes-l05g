#!/usr/bin/env bash
# Pilot sanity-check pipeline (subset of streams; NOT for final model or final thresholds).
#
# Environment:
#   WORK_DIR           Workspace with streams/ and manifests/ (default: $PWD/kws_work)
#   KWS_ENCODE_PYTHON  Python with faster-whisper, numpy (default: python3)
#   KWS_TRAIN_PYTHON   Python with torch, numpy (default: python3)
#   WHISPER_MODEL      HF repo id or local path (default: mobiuslabsgmbh/faster-whisper-large-v3-turbo)
#   LOCK_FILE          Optional holdout lock JSON to verify
#   CUDA_LIB_PATH      Optional colon-separated extra CUDA lib dirs

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORK_DIR="${WORK_DIR:-$PWD/kws_work}"
KWS_ENCODE_PYTHON="${KWS_ENCODE_PYTHON:-python3}"
KWS_TRAIN_PYTHON="${KWS_TRAIN_PYTHON:-python3}"
WHISPER_MODEL="${WHISPER_MODEL:-mobiuslabsgmbh/faster-whisper-large-v3-turbo}"
LOCK_FILE="${LOCK_FILE:-}"

found_libs="$("$KWS_ENCODE_PYTHON" - <<'PY'
import site
from pathlib import Path

dirs = []
for root in list(site.getsitepackages()) + ([site.getusersitepackages()] if site.getusersitepackages() else []):
    for rel in ("nvidia/cublas/lib", "nvidia/cudnn/lib"):
        p = Path(root) / rel
        if p.is_dir():
            dirs.append(str(p))
print(":".join(dict.fromkeys(dirs)))
PY
)"
if [[ -n "${CUDA_LIB_PATH:-}" ]]; then
  found_libs="${CUDA_LIB_PATH}${found_libs:+:$found_libs}"
fi
if [[ -n "$found_libs" ]]; then
  export LD_LIBRARY_PATH="${found_libs}${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
fi

lock_args=()
if [[ -n "$LOCK_FILE" ]]; then
  lock_args=(--lock-file "$LOCK_FILE")
fi

"$KWS_ENCODE_PYTHON" -u "$SCRIPT_DIR/whisper_win_kws.py" encode \
  --mode pilot \
  --work-dir "$WORK_DIR" \
  --whisper-model "$WHISPER_MODEL" \
  --encode-bs 8 \
  "${lock_args[@]}"

"$KWS_TRAIN_PYTHON" -u "$SCRIPT_DIR/whisper_win_kws.py" fit_pilot \
  --work-dir "$WORK_DIR" \
  "${lock_args[@]}"

echo "WIN KWS PILOT SANITY CHECK DONE (not final model or thresholds)"
