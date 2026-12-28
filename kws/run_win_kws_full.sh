#!/usr/bin/env bash
# Full WhisperWinKws feature encoding + probe fitting / calibration / ONNX export pipeline.
#
# Environment variables (all optional unless noted):
#   WORK_DIR             Workspace directory with streams/ and manifests/ (default: $PWD/kws_work)
#   KWS_ENCODE_PYTHON    Python interpreter with faster-whisper, numpy (default: python3)
#   KWS_TRAIN_PYTHON     Python interpreter with torch, onnxruntime, numpy (default: python3)
#   WHISPER_MODEL        HF repo id or local snapshot path (default: mobiuslabsgmbh/faster-whisper-large-v3-turbo)
#   LOCK_FILE            Optional holdout lock JSON path passed to encode and fit for verification
#   CUDA_LIB_PATH        Optional colon-separated extra CUDA library dirs prepended to LD_LIBRARY_PATH
#                        (otherwise nvidia/cublas/lib and nvidia/cudnn/lib are auto-discovered via Python site)
#   N_D2_FIT / N_D2_IV / N_LEGACY_FIT   Stream counts (defaults: 48 / 16 / 16)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

WORK_DIR="${WORK_DIR:-$PWD/kws_work}"
KWS_ENCODE_PYTHON="${KWS_ENCODE_PYTHON:-python3}"
KWS_TRAIN_PYTHON="${KWS_TRAIN_PYTHON:-python3}"
WHISPER_MODEL="${WHISPER_MODEL:-mobiuslabsgmbh/faster-whisper-large-v3-turbo}"
LOCK_FILE="${LOCK_FILE:-}"
N_D2_FIT="${N_D2_FIT:-48}"
N_D2_IV="${N_D2_IV:-16}"
N_LEGACY_FIT="${N_LEGACY_FIT:-16}"

append_cuda_libs() {
  local py="$1"
  local found
  found="$("$py" - <<'PY'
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
    found="${CUDA_LIB_PATH}${found:+:$found}"
  fi
  if [[ -n "$found" ]]; then
    export LD_LIBRARY_PATH="${found}${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
  fi
}

append_cuda_libs "$KWS_ENCODE_PYTHON"
append_cuda_libs "$KWS_TRAIN_PYTHON"

lock_args=()
if [[ -n "$LOCK_FILE" ]]; then
  lock_args=(--lock-file "$LOCK_FILE")
fi

echo "=== 1/2 Encoding B features (encode_bs=8, int8) into $WORK_DIR/feat ==="
"$KWS_ENCODE_PYTHON" -u "$SCRIPT_DIR/whisper_win_kws.py" encode \
  --mode full \
  --work-dir "$WORK_DIR" \
  --whisper-model "$WHISPER_MODEL" \
  --encode-bs 8 \
  --n-d2-fit "$N_D2_FIT" \
  --n-d2-iv "$N_D2_IV" \
  --n-legacy-fit "$N_LEGACY_FIT" \
  "${lock_args[@]}"

echo "=== 2/2 Fitting probe ensemble, selecting offs on IV, calibrating on calA, exporting raw-logit ONNX ==="
"$KWS_TRAIN_PYTHON" -u "$SCRIPT_DIR/whisper_win_kws.py" fit \
  --work-dir "$WORK_DIR" \
  --whisper-model "$WHISPER_MODEL" \
  --encode-bs 8 \
  --n-d2-fit "$N_D2_FIT" \
  --n-d2-iv "$N_D2_IV" \
  --n-legacy-fit "$N_LEGACY_FIT" \
  "${lock_args[@]}"

echo "WIN KWS FULL PIPELINE DONE. Outputs in $WORK_DIR/model"
echo "Next steps (in order, never tune on frozen/holdout):"
echo "  1. python kws/test_win_kws_streaming.py --onnx $WORK_DIR/model/hermes_win_linear_dyn.onnx --wav <test.wav>"
echo "  2. WORK_DIR=$WORK_DIR FLEURS_DIR=<frozen_fleurs_train> AUDIOSET_DIR=<frozen_audioset> bash kws/run_frozen_win_kws.sh"
echo "  3. python kws/eval_holdout_win.py --lock-file <lock.json> --ch0-wav <ch0.wav> --onnx $WORK_DIR/model/hermes_win_linear_dyn.onnx --thresh <locked_T> --out-dir $WORK_DIR/holdout"
