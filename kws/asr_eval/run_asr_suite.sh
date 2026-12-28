#!/usr/bin/env bash
# Consolidated, parameterized runner for the Polish ASR benchmark.
# Replaces the historical per-subset wrappers that hardcoded local paths, systemd units,
# and external probe scripts. Starts NO servers and stops NO services itself.
#
# Environment variables:
#   ASR_EVAL_PYTHON           Python with faster-whisper, numpy (and wilga for data build) (default: python3)
#   HERMES_ASR_EVAL_DATA_DIR  Benchmark data dir (default: $PWD/asr_eval_data; must already contain manifest.json)
#   HERMES_ASR_EVAL_RESULTS_DIR  Results output dir (default: $PWD/asr_eval_results)
#   WHISPER_MODEL             HF repo id or local model dir (default: mobiuslabsgmbh/faster-whisper-large-v3-turbo)
#   WHISPER_DEVICE            cuda or cpu (default: cuda)
#   WHISPER_COMPUTE           compute_type (default: int8)
#   WHISPER_PRESETS           Space-separated presets (default: "bridge improved improved_prompt")
#   MAX_PER_GROUP             Max clips per group (default: 50; 0 = all)
#   RUN_LFM3                  Set to 1 to also query an already-running OpenAI-compatible audio server (default: 0)
#   HERMES_ASR_EVAL_BASE_URL  Base URL for LFM3/audio-LLM server when RUN_LFM3=1 (default: http://127.0.0.1:8090)
#   LFM3_MODEL                Model name in API payload (default: lfm3-audio)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${ASR_EVAL_PYTHON:-python3}"
DATA_DIR="${HERMES_ASR_EVAL_DATA_DIR:-$PWD/asr_eval_data}"
RESULTS_DIR="${HERMES_ASR_EVAL_RESULTS_DIR:-$PWD/asr_eval_results}"
WHISPER_MODEL="${WHISPER_MODEL:-mobiuslabsgmbh/faster-whisper-large-v3-turbo}"
WHISPER_DEVICE="${WHISPER_DEVICE:-cuda}"
WHISPER_COMPUTE="${WHISPER_COMPUTE:-int8}"
WHISPER_PRESETS="${WHISPER_PRESETS:-bridge improved improved_prompt}"
MAX_PER_GROUP="${MAX_PER_GROUP:-50}"
RUN_LFM3="${RUN_LFM3:-0}"
HERMES_ASR_EVAL_BASE_URL="${HERMES_ASR_EVAL_BASE_URL:-http://127.0.0.1:8090}"
LFM3_MODEL="${LFM3_MODEL:-lfm3-audio}"

if [[ ! -f "$DATA_DIR/manifest.json" ]]; then
  echo "Benchmark manifest not found: $DATA_DIR/manifest.json" >&2
  echo "Build data first with kws/asr_eval/build_asr_data.py (see kws/asr_eval/README.md)." >&2
  exit 1
fi

mkdir -p "$RESULTS_DIR"

result_files=()

run_and_watch_vram() {
  local tag="$1"
  shift
  local pid peak_mem cur
  "$@" &
  pid=$!
  peak_mem=0
  if command -v nvidia-smi >/dev/null 2>&1; then
    while kill -0 "$pid" 2>/dev/null; do
      cur="$(nvidia-smi --query-compute-apps=pid,used_memory --format=csv,noheader,nounits 2>/dev/null \
        | awk -F', ' -v p="$pid" '$1 == p {print $2}' | head -n 1 || true)"
      if [[ -n "${cur:-}" ]] && (( cur > peak_mem )); then
        peak_mem="$cur"
      fi
      sleep 2
    done
  fi
  wait "$pid"
  printf '{"tag": "%s", "pid_vram_peak_mib": %s}\n' "$tag" "$peak_mem" >> "$RESULTS_DIR/vram.jsonl"
  echo "=== Finished $tag (PID peak VRAM ${peak_mem} MiB) ==="
}

: > "$RESULTS_DIR/vram.jsonl"

for preset in $WHISPER_PRESETS; do
  tag="whisper_$(basename "$WHISPER_MODEL")_${WHISPER_COMPUTE}_${preset}"
  out_json="$RESULTS_DIR/${tag}.json"
  run_and_watch_vram "$tag" \
    "$PY" -u "$SCRIPT_DIR/run_whisper_asr.py" \
      --data-dir "$DATA_DIR" \
      --tag "$tag" \
      --model "$WHISPER_MODEL" \
      --compute "$WHISPER_COMPUTE" \
      --device "$WHISPER_DEVICE" \
      --preset "$preset" \
      --max-per-group "$MAX_PER_GROUP" \
      --out "$out_json"
  result_files+=("$out_json")
done

if [[ "$RUN_LFM3" == "1" ]]; then
  lfm3_json="$RESULTS_DIR/lfm3_eval.json"
  "$PY" -u "$SCRIPT_DIR/run_lfm3_asr.py" \
    --data-dir "$DATA_DIR" \
    --url "$HERMES_ASR_EVAL_BASE_URL" \
    --model "$LFM3_MODEL" \
    --tag "lfm3_eval" \
    --max-per-group "$MAX_PER_GROUP" \
    --out "$lfm3_json"
  result_files+=("$lfm3_json")
fi

"$PY" -u "$SCRIPT_DIR/score_asr.py" "${result_files[@]}" --out "$RESULTS_DIR/asr_scores_summary.json"
echo "ASR SUITE DONE. Summary written to $RESULTS_DIR/asr_scores_summary.json"
