#!/usr/bin/env bash
# Frozen negative-corpus evaluation using thresholds locked verbatim from results_win_kws.json.
# NEVER run before model and thresholds are locked on calA, and NEVER re-tune thresholds on outputs.
#
# Required environment (or positional args 1 and 2):
#   FLEURS_DIR     Directory of frozen FLEURS train negative WAVs (or arg 1)
#   AUDIOSET_DIR   Directory of frozen AudioSet clips (or arg 2)
#
# Optional environment:
#   WORK_DIR          Workspace root (default: $PWD/kws_work)
#   MODEL_DIR         Directory containing results_win_kws.json and hermes_win_linear_dyn.onnx (default: $WORK_DIR/model)
#   KWS_EVAL_PYTHON   Python with faster-whisper, onnxruntime, numpy (default: ${KWS_ENCODE_PYTHON:-python3})
#   WHISPER_MODEL     Override whisper_model_path from results if needed (default: read from results JSON)
#   LABEL             Run label (default: win_kws_calA_frozen)
#   OUT_JSON          Output report JSON (default: $MODEL_DIR/frozen_eval_report.json)
#   GATE_FA_PER_H     Optional gate threshold (e.g. 0.1) recorded/reported by eval_frozen_win.py
#   LOCK_FILE         Optional holdout lock JSON to verify before running
#   CUDA_LIB_PATH     Optional extra CUDA library dirs for LD_LIBRARY_PATH

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORK_DIR="${WORK_DIR:-$PWD/kws_work}"
MODEL_DIR="${MODEL_DIR:-$WORK_DIR/model}"
KWS_EVAL_PYTHON="${KWS_EVAL_PYTHON:-${KWS_ENCODE_PYTHON:-python3}}"
FLEURS_DIR="${FLEURS_DIR:-${1:-}}"
AUDIOSET_DIR="${AUDIOSET_DIR:-${2:-}}"
LABEL="${LABEL:-win_kws_calA_frozen}"
OUT_JSON="${OUT_JSON:-$MODEL_DIR/frozen_eval_report.json}"
GATE_FA_PER_H="${GATE_FA_PER_H:-}"
LOCK_FILE="${LOCK_FILE:-}"

if [[ -z "$FLEURS_DIR" || -z "$AUDIOSET_DIR" ]]; then
  echo "Usage: FLEURS_DIR=/path/to/fleurs_train AUDIOSET_DIR=/path/to/audioset_frozen bash $0" >&2
  echo "   or: bash $0 /path/to/fleurs_train /path/to/audioset_frozen" >&2
  exit 2
fi

RES_JSON="$MODEL_DIR/results_win_kws.json"
ONNX_PATH="$MODEL_DIR/hermes_win_linear_dyn.onnx"
if [[ ! -f "$RES_JSON" || ! -f "$ONNX_PATH" ]]; then
  echo "Missing model artifacts in $MODEL_DIR (expected results_win_kws.json and hermes_win_linear_dyn.onnx). Run run_win_kws_full.sh first." >&2
  exit 2
fi

# Discover CUDA libs via Python site-packages (no hardcoded user paths).
found_libs="$("$KWS_EVAL_PYTHON" - <<'PY'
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

# Read locked offs and calA budget thresholds verbatim from results_win_kws.json (one per line).
mapfile -t CFG < <("$KWS_EVAL_PYTHON" -c '
import json
import sys

d = json.load(open(sys.argv[1], encoding="utf-8"))
offs = d["offs"]
print(len(offs))
for x in offs:
    print(x)
for b in ("0.0", "0.33", "1.0"):
    print(repr(float(d["tables"][b]["T_logit_exact"])))
wh = d.get("whisper_model_path", "")
if wh:
    print(wh)
' "$RES_JSON")

NOFFS="${CFG[0]}"
OFFS=("${CFG[@]:1:NOFFS}")
THRESH=("${CFG[@]:$((1 + NOFFS)):3}")
CFG_WHISPER=""
if (( ${#CFG[@]} > 4 + NOFFS )); then
  CFG_WHISPER="${CFG[$((4 + NOFFS))]}"
fi
WHISPER_MODEL="${WHISPER_MODEL:-${CFG_WHISPER:-mobiuslabsgmbh/faster-whisper-large-v3-turbo}}"

echo "FROZEN EVAL START: locked calA thresholds verbatim = ${THRESH[*]} | offs = ${OFFS[*]}"

extra_args=()
if [[ -n "$GATE_FA_PER_H" ]]; then
  extra_args+=(--gate-fa-per-h "$GATE_FA_PER_H")
fi
if [[ -n "$LOCK_FILE" ]]; then
  extra_args+=(--lock-file "$LOCK_FILE")
fi

exec "$KWS_EVAL_PYTHON" -u "$SCRIPT_DIR/eval_frozen_win.py" \
  --fleurs-dir "$FLEURS_DIR" \
  --audioset-dir "$AUDIOSET_DIR" \
  --onnx "$ONNX_PATH" \
  --offs "${OFFS[@]}" \
  --thresh "${THRESH[@]}" \
  --whisper-model "$WHISPER_MODEL" \
  --label "$LABEL" \
  --out "$OUT_JSON" \
  "${extra_args[@]}"
