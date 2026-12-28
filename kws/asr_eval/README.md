# ASR evaluation scripts (`kws/asr_eval/`)

These scripts reproduce the offline Polish ASR benchmark used to compare local speech-recognition options for the Hermes L05G speaker bridge (wake-phrase / command transcription), alongside related ASR checks documented in `docs/L05G-SPEAKER.md`.

All code comments, docstrings, CLI help, and print messages are in English. The **only Polish strings** in the code are functional evaluation strings: the 40 TTS benchmark command texts (`COMMANDS`), the default Polish ASR `initial_prompt` (`HA_PROMPT`, generic and overridable), system prompt language `"pl"`, and Polish number-word / unit tables used to normalize WER (`wer_utils.py`).

## What was compared

The speaker bridge runs on a separate GPU server (not on the L05G speaker's ARM SoC). Candidate command/wake transcription options compared during development were:

1. **Whisper `large-v3-turbo` (`mobiuslabsgmbh/faster-whisper-large-v3-turbo`)** via `faster-whisper` / CTranslate2:
   - `int8` on CUDA GPU and `int8` on CPU (`--device cuda` / `--device cpu`);
   - four decoding presets (`run_whisper_asr.py`):
     - `bridge`: `language="pl"`, `beam_size=1`, `vad_filter=False`, `condition_on_previous_text=False` — fast sliding-window preset used during command capture;
     - `beam1_vad`: `beam_size=1` + `vad_filter=True`, `no_speech_threshold=0.6`, `hallucination_silence_threshold=1.5`;
     - `improved`: `beam_size=5` + `vad_filter=True`, `no_speech_threshold=0.6`, `hallucination_silence_threshold=1.5`;
     - `improved_prompt`: `improved` + Polish home-assistant `initial_prompt` (generic default, overridable via `--prompt` or `HERMES_SPEAKER_ASR_PROMPT`) — used for final full-command transcription.
2. **Whisper `small` (`Systran/faster-whisper-small`)** via `faster-whisper` `int8` on CUDA with `bridge` and `improved` presets (smaller/faster candidate for sliding windows).
3. **LFM3-Audio-2B** (served locally with an OpenAI-compatible audio chat endpoint, e.g. `llama-server` with `input_audio` support; historical runs used a Q8 quant / `"safe"` server profile, tagged `lfm3_q8_safe`):
   - queried via HTTP `POST /v1/chat/completions` with base64-encoded WAV audio (`{"type": "input_audio", "input_audio": {"data": ..., "format": "wav"}}`), `temperature=0`, `max_tokens=256`, model field default `"lfm3-audio"` (override with `--model`), and system prompt `"Perform ASR in Polish."` (override with `--system-prompt`).
   - Pure stdlib HTTP client (`run_lfm3_asr.py`); checkpoints results to JSON every 10 clips so long runs are resumable/inspectable.
   - Why LFM3 was evaluated: it is a compact local audio-capable LLM that could in principle unify ASR and local command/audio reasoning on GPU. It was **not** adopted as the speaker's wake/command ASR engine; production settled on `faster-whisper` `large-v3-turbo` `int8` CUDA (`bridge` preset for fast windows, `improved_prompt` for final command transcription).

### Related documented ASR checks (in `docs/L05G-SPEAKER.md`, not separate scripts here)
- **Polish medical LoRA adapter** (`AleksanderObuchowski/whisper-large-v3-turbo-med-pl-lora-r16-decoder-only-lr5e-05-ep3-whisper_bigos_all_fair`, distributed merged as `kokoso/whisper-large-v3-turbo_pl`): merged into base FP32 and converted to CTranslate2 `int8` for `faster-whisper`. On 24 FLEURS `pl_pl` test samples plus one in-house recording, WER was **5.15%** for both stock `large-v3-turbo` and the medical LoRA, with word-for-word identical transcripts — rejected because a medical-domain LoRA adds nothing for general Polish and home commands.
- **30 s mel padding preservation check:** monkey-patching `pad_or_trim` to skip Whisper's 30 s (3,000-frame) mel padding caused hallucination loops and blew up FLEURS WER from **5.15%** to **21.9% / 40.4%** (and lengthened 4 s window decode to 6–11 s). Lesson: never trim Whisper's mel input when using `transcribe` for commands. (This also explains why KWS never uses `transcribe` — KWS calls `model.model.encode` directly on 2.0 s `(128, 200)` mels with `padding=0`.)

## Verified results we can cite (no invented numbers)

Numbers below are the measured figures recorded in the project's staged `docs/L05G-SPEAKER.md` (measured on an NVIDIA **GTX 1050 Ti** — Pascal CC 6.1, 4 GB VRAM, no tensor cores, CTranslate2 `int8_float32` — with an Intel i5-4690K 4-core CPU under system load):

| Comparison | Measured result | Conclusion |
|---|---|---|
| `large-v3-turbo` `int8` GPU `bridge` window (4 s audio) | **~1.7–2.2 s** (`word_timestamps=True` adds only ~`0.04 s`) | Baseline production sliding-window latency |
| `small` `int8` GPU windows (4 s audio) | **~0.70–0.98 s** (mean **~0.81 s**, ~`2.5×` faster than turbo), **but** FLEURS WER degraded to **14.23%** (vs **5.15%** reference FLEURS `pl_pl` WER documented for turbo; errors such as concatenated/misheard Polish words) | Rejected — faster preview windows were not worth the WER drop |
| `large-v3-turbo` `int8` GPU final command transcription with VAD (`31 s` audio) | **~3.2–3.6 s** (beam 1 vs beam 5 differ by only ~0.3 s — encoder dominates); `48 s` audio ~`4.7–5.3 s` | Final command transcription stays on turbo |
| `large-v3-turbo` `int8` on CPU (i5-4690K, 4 cores AVX2, load ~6.5) | **107 s** measured for a 4 s audio segment | Unusable for real-time ASR on this CPU |
| `float16` on GTX 1050 Ti | Unsupported (`float16` requires tensor cores / newer compute capability in CTranslate2; `ValueError`) | `int8` is the practical GPU compute type on Pascal |

The benchmark runner outputs (`asr_bench` result JSONs) from the historical `large-v3-turbo` vs `LFM3-Audio-2B` WER runs are **not staged/published in this repository**, so we deliberately do **not** print WER numbers for LFM3 here. Use the scripts below to run a paired comparison on your own hardware and LFM3 build, and `score_asr.py` will compute both models' WER side by side on identical clips.

## Benchmark sets built by `build_asr_data.py`

Running `build_asr_data.py` creates 5 groups plus `manifest.json` in `--output-dir`:

| Group | Contents | Count (default) | Reference |
|---|---|---:|---|
| `fleurs_clean` | Polish FLEURS `test` (`pl_pl`) clips from **distinct speakers**, duration 4–12 s, deterministic shuffle | 160 | Original FLEURS normalized transcript (CC BY 4.0) |
| `fleurs_far` | Same utterances convolved with a procedurally generated room impulse response (`RT60 ≈ 0.38 s`, direct path at 11 ms, high frequencies decaying faster) + pink noise at **12 dB SNR**, peak capped at 0.92 | 160 | Same FLEURS reference |
| `cmd_clean` | **40 generic Polish smart-home command/question sentences** (`COMMANDS`) synthesized locally by `build_asr_data.py` using an external TTS engine in 4 voices with small random speed/pitch variation | 160 (40 × 4) | Exact TTS input text |
| `cmd_far` | Same 160 command clips through synthetic RIR + pink noise at **10 dB SNR** | 160 | Exact TTS input text |
| `noise` | 20 non-speech clips: 6 pink-noise, 6 hum (50 Hz sine + pink noise), 4 low white-noise, 4 near-digital-silence with tiny clicks | 20 | `""` (empty — measures ASR hallucination rate) |

Notes on benchmark content:
- Personal names, place names, and private appliance/room-inventory specifics from the original private command list were removed from `COMMANDS` so only generic vocabulary appears (generic rooms like living room / kitchen / bedroom / bathroom remain, plus `Hermes`, vocative `Hermesie`, and near-miss words such as `hermetyczność` / `herbata` / `termos` that test whether `initial_prompt` biases Whisper into hallucinating "Hermes").
- Command audio is synthesized locally on **your machine** by an external TTS Python package whose own license is non-commercial: treat locally synthesized benchmark clips as non-commercial local test data and do not redistribute them commercially. Benchmark clips are written into `--output-dir` and are **never** shipped in this repository.
- Far-field RIRs and noise in `build_asr_data.py` are **synthesized procedurally** with numpy, so this benchmark does **not** require downloading external RIR datasets.

## Metrics computed by `score_asr.py` / `wer_utils.py`

- **WER** (`wer`): Levenshtein word edit distance over concatenated normalized non-empty-reference items divided by total reference words.
- **WER without diacritics** (`wer_no_diacritics`): same, after Unicode NFD stripping of combining marks (strips acute/ogonek accents such as `ś`→`s`, `ą`→`a`, `ę`→`e`; note `ł` is a separate Unicode character with no NFD decomposition and therefore stays `ł`, matching the exact original scorer code).
- **Exact normalized match** (`exact_norm_match`): fraction of items with identical normalized strings.
- Normalization (`norm_text`): lowercasing, unit expansion (`%` → Polish word for percent, `°C` / `°` → Polish word for degrees), stripping special tokens `<|...|>`, keeping Polish letters/digits/spaces, and converting numeric digits to Polish number words (`40` ↔ `"czterdzieści"`, `237` ↔ `"dwieście trzydzieści siedem"` — same exact normalization table as the original evaluator).
- **Latency:** per-clip wall time (`time_s`), reporting mean, p50 (median), and p95 (`lat_p95_s` — for `n` items uses `sorted_times[min(n-1, int(n*0.95))]`, matching original code).
- **Hallucinations on `noise`:** count of clips where normalized hypothesis is non-empty (`hallucinated_clips`), plus up to 6 example strings (`hallucinated_examples`). For speech groups, 5 example items with largest word-count discrepancy are included under `sample_errors`.
- `run_asr_suite.sh` also polls `nvidia-smi` (when available) for per-process peak VRAM of each benchmark run and appends to `vram.jsonl`.

## How to run

Install dependencies in a virtual environment (Python 3.10+):
- For data generation and Whisper runs: `numpy`, `faster-whisper`, and the external TTS Python package imported by `build_asr_data.py` (see that script's docstring for package name and its non-commercial license terms) — plus `scipy` optionally for polyphase resampling (pure numpy fallback built in). For CUDA `int8`, configure cuBLAS/cuDNN per `faster-whisper` docs.
- **PyAV compatibility note:** `run_whisper_asr.py` decodes benchmark WAVs with stdlib `wave` and passes float32 numpy arrays to `model.transcribe` (standard Whisper mel padding still applies), so it does not depend on PyAV file decoding. (On fresh installs today, `faster-whisper 1.2.1` pulls PyAV `19.1.0`, whose `av.open()` removed `metadata_errors` and breaks `faster_whisper`'s internal file-path `decode_audio` — passing numpy audio or pre-converted WAVs avoids that issue.)
- For scoring only (`score_asr.py` and `wer_utils.py`): **standard library only** (Python 3.10+, no numpy or torch required).

### Step 1 — Build benchmark data
You need Polish FLEURS `test` `.tsv` and extracted `.wav` files (download from `google/fleurs` on Hugging Face — see `../prepare_fleurs.py` which unpacks and validates them safely, e.g. `--split test`).

```bash
python kws/asr_eval/build_asr_data.py \
  --fleurs-tsv /path/to/fleurs/test.tsv \
  --fleurs-dir /path/to/fleurs/test_wavs \
  --output-dir "$PWD/asr_eval_data"
```
(`build_asr_data.py` runs its external TTS engine on CPU ONNX by default — no GPU required to synthesize the command clips.)

### Step 2 — Run the Whisper (and optionally LFM3) suite
Using the consolidated shell runner (no hardcoded IPs or paths — all locations via env vars or defaults under `$PWD`):

```bash
# Whisper only (3 presets by default: bridge, improved, improved_prompt)
HERMES_ASR_EVAL_DATA_DIR="$PWD/asr_eval_data" \
HERMES_ASR_EVAL_RESULTS_DIR="$PWD/asr_eval_results" \
WHISPER_MODEL="mobiuslabsgmbh/faster-whisper-large-v3-turbo" \
WHISPER_DEVICE="cuda" WHISPER_COMPUTE="int8" \
MAX_PER_GROUP=50 \
ASR_EVAL_PYTHON="/path/to/venv/bin/python" \
bash kws/asr_eval/run_asr_suite.sh
```

Compare a smaller model or CPU preset by changing env vars (each run writes separate tagged JSONs, or point `HERMES_ASR_EVAL_RESULTS_DIR` per experiment):
```bash
HERMES_ASR_EVAL_DATA_DIR="$PWD/asr_eval_data" \
WHISPER_MODEL="Systran/faster-whisper-small" WHISPER_PRESETS="bridge improved" \
WHISPER_DEVICE="cuda" WHISPER_COMPUTE="int8" MAX_PER_GROUP=50 \
ASR_EVAL_PYTHON="/path/to/venv/bin/python" \
bash kws/asr_eval/run_asr_suite.sh
```

Or call `run_whisper_asr.py` directly for a custom tag/output:
```bash
python kws/asr_eval/run_whisper_asr.py \
  --data-dir asr_eval_data \
  --tag turbo_int8_cpu_improved_prompt \
  --model mobiuslabsgmbh/faster-whisper-large-v3-turbo \
  --device cpu --compute int8 --cpu-threads 2 \
  --preset improved_prompt \
  --groups cmd_clean,cmd_far,noise --max-per-group 50 \
  --out asr_eval_results/whisper_turbo_int8_cpu_improved_prompt.json
```

### Optional — Paired LFM3-Audio-2B comparison
Start your own OpenAI-compatible audio-LLM server **beforehand** (the scripts never start, stop, or restart any server or systemd service). By default the client expects it at `http://127.0.0.1:8090` (override with `HERMES_ASR_EVAL_BASE_URL` or `--url`; use `<SERVER_IP>` / `http://192.0.2.10:8090` if running on a separate host you control).

```bash
# Direct single run (stdlib only — can run from any machine that can reach the server):
python kws/asr_eval/run_lfm3_asr.py \
  --url "http://127.0.0.1:8090" \
  --data-dir asr_eval_data \
  --tag lfm3_q8_safe \
  --max-per-group 40 \
  --out asr_eval_results/lfm3_q8_safe.json

# Or include LFM3 in the suite runner after Whisper runs:
RUN_LFM3=1 HERMES_ASR_EVAL_BASE_URL="http://127.0.0.1:8090" \
HERMES_ASR_EVAL_DATA_DIR="$PWD/asr_eval_data" \
bash kws/asr_eval/run_asr_suite.sh
```
For a paired comparison, pass identical `--max-per-group` values (the original LFM3 paired subset used `40` per speech group + all 20 noise clips = 180 clips; note `--max-per-group` limits `noise` to that number too if `< 20`).

### Step 3 — Score and compare JSON results
```bash
python kws/asr_eval/score_asr.py \
  asr_eval_results/whisper_turbo_improved_prompt.json \
  asr_eval_results/lfm3_q8_safe.json \
  --out asr_eval_results/comparison.json
```
(`score_asr.py` needs only the Python standard library — Polish strings inside its output `ref`/`hyp` error samples are the actual benchmark transcripts.)

## What was intentionally omitted / replaced from the historical `asr_eval/` directory, and why

- **`run_lfm3_eval.sh` (private orchestration wrapper) — omitted as a standalone script, replaced by `run_lfm3_asr.py` + `RUN_LFM3=1` in `run_asr_suite.sh`.** The original wrapper:
  - hardcoded private home/NAS paths and local install directories;
  - started and stopped a private LFM3 server via external `start-server.sh` / `stop-server.sh` and checked a machine-specific systemd unit (`lfm3-audio-server.service`);
  - called external benchmark scripts outside this repository (`$LFM3/bench/probe_lfm3.py`) to run **smart-home tool-calling policy probes** and **TTS generation probes** — those are agent/tool-use and TTS evaluations, not ASR WER benchmarks, and their code/fixtures are not part of this repo;
  - killed/aborted based on `pgrep -f` checks against historical KWS training scripts.
  All of that is non-portable without the private machine. The clean replacement runs pure ASR requests against a server you start yourself at `HERMES_ASR_EVAL_BASE_URL` (default `http://127.0.0.1:8090`) and records VRAM snapshots only if you choose to log them yourself.
- **Four overlapping `run_whisper_*.sh` wrappers (`run_whisper_suite.sh`, `run_whisper_rest.sh`, `run_whisper_full_ip.sh`, `run_whisper_cpu_check.sh`) — consolidated into one `run_asr_suite.sh`.** They differed only in preset/model lists, CPU vs GPU flags, item limits (`0` vs `50`), and whether VRAM polling summed total GPU memory or per-PID memory. `run_asr_suite.sh` exposes all of those via environment variables (`WHISPER_MODEL`, `WHISPER_DEVICE`, `WHISPER_COMPUTE`, `WHISPER_PRESETS`, `MAX_PER_GROUP`, `ASR_EVAL_PYTHON`, result/data dir env vars), resolves its own script directory dynamically, uses per-PID `nvidia-smi` memory sampling without hardcoded paths, and runs `score_asr.py` at the end.
