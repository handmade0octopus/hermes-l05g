# WhisperWinKws (`kws/`) — Polish "hermes" wake-word training and evaluation pipeline

`kws/` contains the training, calibration, evaluation, and standalone scoring pipeline for **`hermes-wake-pl`**, this project's Polish **"hermes"** wake-word model: a linear temporal probe on frozen `faster-whisper-large-v3-turbo` encoder embeddings.

- **Pre-trained model on Hugging Face (MIT model weights):** https://huggingface.co/sorekuk/hermes-wake-pl
- **Speaker configuration guide (Polish model, English "hey hermes", ASR-only wake, legacy Raven, tuning):** [`../docs/WAKE-WORDS.md`](../docs/WAKE-WORDS.md)
- **Production server runtime:** `../server/whisper_win_kws_wake.py` (`WhisperWinKwsWake`), selected with `HERMES_SPEAKER_KWS_BACKEND=whisper_win` in `../server/speaker_audio_server.py`. **This model runs in production on the project's speaker bridge server** (enabled via service environment settings, not on the L05G speaker's 512 MiB ARM SoC), paired with Whisper ASR confirmation and endpointing (`../server/realtime_whisper_wake.py`).

### Licenses and data statement
- **Code license: MIT.** All code in `kws/` (including `score_wav.py` and `asr_eval/`) is released under MIT — see root `../LICENSE`.
- **Model weights license: MIT.** The Polish wake-word model weights on Hugging Face (`hermes_win_linear_dyn.onnx`, `weights_folded.npz`) and the Hugging Face model repository are released under **MIT** (`LICENSE` in that model repository, identical to root `LICENSE`).
- **Released model training data statement:** the model was trained by the project author on a combination of **real and synthetic speech**. The training audio itself is not published. Everything below documents **how to run this pipeline on your own real and synthetic clips** and how published evaluation numbers are computed.
- **Research history:** earlier alternative KWS approaches that did not become this model are summarized separately in [`../docs/KWS-RESEARCH.md`](../docs/KWS-RESEARCH.md) and their scripts are intentionally not in `kws/`.

---

## 1. Model architecture and exact geometry

| Property | Value |
|---|---|
| Input audio | 16 kHz mono float32 (`int16 / 32768.0`) |
| Tick / row step | Tick = **80 ms** (1,280 samples); probe row step = **3 ticks = 0.24 s** (3,840 samples) |
| Row `r` window | **2.0 s** (25 ticks = 32,000 samples) for tick `j = 3*r`: samples **`[(j - 21)*1280, (j + 4)*1280)`**, zero-padded outside stream history (0.24 s right context after tick `j`) |
| Log-mel | `model.feature_extractor(seg, padding=0)` → `(128, 200)` float32 (`padding=0` avoids 30 s mel padding; never call `transcribe` for KWS features) |
| Encoder call | `model.model.encode(get_ctranslate2_storage(mel_batch), to_cpu=True)` → `(batch, 100, 1280)` frames at 20 ms |
| Per-row vector `B_r` | `enc[:, 84:88, :].mean(axis=1)` → 1,280 floats (4 frames × 20 ms = tick `j`, window-relative frame offset `4*21 = 84`) |
| Nominal row label time | `t_row = (3*r + 1) * 0.08` s (`0.24*r + 0.08` s) |
| Temporal features | Concatenate `B` at `offs` (default `[-4, -3, -2, -1, 0, 1, 2]`) → `7 × 1280 = 8,960` float32 features. Offline `window_features` uses `jgrid = np.clip(np.arange(n)[:, None] + offs[None, :], 0, n - 1)`; online computes `B` up to `r + max_off` before scoring `r` |
| Head | Single linear `nn.Linear(8960, 1)` (3-seed ensemble folded algebraically) with `.squeeze(-1)` → raw logit **`score`** (no sigmoid) |
| ONNX interface | Input `features` (`['batch', 8960]` float32) → output `score` (`['batch']` float32); `Gemm` + `Constant` + `Squeeze`, opset **17**, IR **8**, dynamic batch |
| Release ONNX SHA-256 | `b05f921602d7916810744b6daf0e1cd58f44fd56175af6c415fd315ceb33e2f2` (36,245 bytes) |
| Default threshold / cooldown | `T_logit = 12.79725170135498`, cooldown **`9` rows = `2.16 s`** |
| Trigger semantics | `event_count`: `ix = flatnonzero(sc >= T)`; first index is an event (`last = ix[0]`); each next `i` with **`i - last >= cooldown`** is a new event and updates `last = i`. Matches online `WhisperWinKwsWake` (`(r - _last_event_row) >= cooldown_frames`, `_last_event_row` updated only on hits) |

### Critical `encode_bs = 8` parity rule
CTranslate2 `int8` GEMM kernels depend on batch size:
- Encoding one window at a time (`B = 1`) differs from `B = 8` (**cosine similarity ~0.97–0.996, max feature diff ~0.9**).
- Complete groups of `encode_bs = 8` windows **aligned at multiples of 8** (`k0 % 8 == 0`), encoded once the newest window in the group has arrived, are **bit-identical** to offline `bs=8` encoding (**max abs diff `0.0`**).

Online `WhisperWinKwsWake` encodes aligned groups of 8 from a **16 s ring buffer** (`WIN_SAMPLES * 8 = 256,000` samples): group `k0` encodes once `_received >= (3*(k0 + 7) + 4) * 1280` samples, which is `3.68 s` after the group's oldest window start (`46` ticks) — a 4 s ring could overwrite old samples before encoding when large PCM chunks arrive. Changing `encode_bs` invalidates calibrated logit thresholds.

Offline encoding (`whisper_win_kws.py encode` and `win_stream_eval_lib.encode_b_matrix`) runs chunks `range(p0, min(n_rows, p0 + bs))` from `p0 = 0` — complete groups are aligned `bs=8` groups, while a final partial chunk runs with its actual row count (`len(chunk_s) < bs`). `score_wav.py` instead runs a final `< encode_bs` tail in one padded batch of `encode_bs` rows (repeating the last window and discarding padded outputs). Bit-identical parity is guaranteed on **complete aligned groups of 8**.

---

## 2. External optional TTS generator script (for your own clip generation)

This section concerns **only the optional data-generation script for users creating their own clips** — it is not a statement about the released model's data.

- **`generate_wilga_clips.py`** wraps the external **Wilga TTS** package (`lion-ai/wilga`, https://huggingface.co/lion-ai/wilga) to synthesize Polish speech clips from text for *your own* datasets.
- **License of the external tool:** generating clips with Wilga TTS is subject to Wilga's own **CC BY-NC 4.0** non-commercial license — install and use it only for non-commercial purposes, and review its upstream license terms before redistributing models trained on audio you generate with it.
- **Optionality:** `generate_wilga_clips.py` is an optional convenience tool for users generating their own synthetic clips. Core pipeline steps — `build_streams.py` (if given existing WAV pools), `whisper_win_kws.py encode` / `fit`, `calibrate_threshold.py`, `eval_frozen_win.py`, `eval_holdout_win.py`, and `score_wav.py` — do **not** import `wilga` or require TTS generation. You can supply your own real recordings and/or synthetic clips from any speech source whose license permits your intended use.

---

## 3. File map (`kws/`)

| File | Role | Dependencies (lazy-imported unless noted) |
|---|---|---|
| `whisper_win_kws.py` | Main pipeline: `encode` (2.0 s window `B` matrices to `feat/`), `fit_pilot` (subset sanity check), `fit` / `fit_full` (IV `offs` selection, 3-seed probe fit, fold parity assert `< 1e-3`, raw-logit ONNX export, `calA` threshold calibration, `deploy_config.json`, local results JSON and `.npy` scores). Pure numpy helpers (`window_features`, `event_count`, `neg_threshold_exact`, `make_labels_80`, `prot_mask_80`, `fold_ensemble`) import with numpy only. | `faster_whisper` for `encode`; `torch` + `onnxruntime` for `fit*` |
| `probe_lib.py` | `TemporalProbe`, `fit_probe`, `score_features` extracted cleanly into a small module. Documents that `model(x)` expects **normalized** `(x - mu)/sd` while `score_features` takes raw `X`. | `torch` (module top — only imported lazily inside `whisper_win_kws.py` fit functions) |
| `win_stream_eval_lib.py` | Shared offline `compute_b_matrix` / `encode_b_matrix`, `window_features_np`, `onnx_score`, `event_count`, and `decode_mono16k` (reads uncompressed WAV via stdlib `wave` — no PyAV needed for WAV). | `numpy` at import |
| `build_streams.py` | Leakage-guarded stream builder with stages `d2`, `legacy`, `cal_neg`, `cal_fleurs`, `wilga_val`, `real_eval` (CLI `--stages` tokens). Writes `streams/*.wav` and `manifests/*.json`. Pure in-memory synthesis functions are unit-tested. | `numpy` at import; `scipy`/`soundfile` optional |
| `generate_wilga_clips.py` | Optional external TTS generator script (see section 2) producing `positive`, `context_positive`, `near_miss_negative`, or `negative` WAV pools plus `manifest.json`. | External TTS Python package (`import wilga`) + `onnxruntime` inside `main` only |
| `prepare_fleurs.py` | Safe FLEURS archive unpacker for negative calibration/evaluation sets: `.tar.gz` + `.tsv`, path-traversal checks, Hermes-like transcript screening (`SUSPECT` regex), WAV/frame-count checks, manifest, optional holdout lock guard. | Standard library only |
| `holdout.py` | SHA-256 holdout lock: `create_lock`, `load_lock`, `verify_lock`, `assert_allowed` (blocks locked paths, source-prefix derivative filenames, and byte-identical copies), `atomic_json`. CLI `create-lock`, `verify`, `check`. | Standard library only |
| `export_win_onnx.py` | `export_linear_onnx` (folded `(w,b)` → raw-logit ONNX `features`/`score`, `dynamo=False`, opset 17, parity assert `< 1e-4`) and `verify_linear_onnx` (interface, shapes, linearity/no-sigmoid, weight parity — no torch needed). CLI export or `--verify-only`. | `torch` + `onnxruntime` in export; `onnxruntime` in verify |
| `calibrate_threshold.py` | Recalibrate logit thresholds on your own negative WAVs without retraining (ONNX logits or `weights_folded.npz` NumPy logits). Prints budgets, `T_logit_exact`, events, exact 95% Poisson CIs, writes JSON and optional `deploy_config.json`. | `faster_whisper`, `onnxruntime` (latter not needed for `--score-source numpy`) |
| `eval_frozen_win.py` | Frozen negative evaluation on two negative directories. Locked thresholds passed verbatim via `--thresh`. Records clip-only `hours_by_source`, `scored_block_hours_by_source`, and `events_per_scored_block_hour`. Optional gate flags. | `faster_whisper`, `onnxruntime` |
| `eval_holdout_win.py` | One-shot locked holdout evaluation. Requires `--lock-file`, verifies lock and channel WAV hashes before loading models, refuses overwrite by default, and writes path-free JSON with **both** `event_count` and interval-envelope metrics. | `faster_whisper`, `onnxruntime` |
| `test_win_kws_streaming.py` | Standalone GPU integration parity script (not in numpy-only pytest): compares `WhisperWinKwsWake.feed()` on irregular PCM chunks (with `reset()`) vs 80 ms ticks and vs offline `B`. | `faster_whisper`, `onnxruntime`, `../server/whisper_win_kws_wake.py` |
| `score_wav.py` | Standalone reference inference CLI. Pure numpy functions (`compute_window_bounds`, `extract_window`, `stack_offsets`, `iter_aligned_batches`, `compute_b_matrix`, `event_indices`, `event_count`, `event_times`, `score_audio`) testable without models/GPU. Identical copy in HF repo root. | `faster_whisper` + `onnxruntime` in `main()` only |
| `verify_model.py` | Verifies SHA-256, size, `weights_folded.npz`, `deploy_config.json` consistency, ONNX `features`/`score` names and shapes, dummy `(2, 8960)` inference, linearity (no sigmoid), and `ONNX` vs `X @ w + b` parity. | `numpy` (+ `onnxruntime` unless `--skip-onnx-runtime`) |
| `run_win_kws_full.sh` | Runner for `encode --mode full` then `fit` (`KWS_ENCODE_PYTHON` / `KWS_TRAIN_PYTHON` envs; auto-discovers cuBLAS/cuDNN via Python `site` or `CUDA_LIB_PATH`). | As underlying commands |
| `run_win_kws_pilot.sh` | Runner for pilot `encode --mode pilot` + `fit_pilot`. | As above |
| `run_frozen_win_kws.sh` | Reads locked `offs` and `calA` thresholds for budgets `0.0`, `0.33`, `1.0` verbatim from `results_win_kws.json` and runs `eval_frozen_win.py`. | `faster_whisper`, `onnxruntime` |
| `asr_eval/` | Polish ASR benchmark comparing Whisper `large-v3-turbo` decoding presets on CUDA/CPU and an optional local audio-LLM HTTP endpoint. See `asr_eval/README.md`. | Per script |
| `tests/` | Offline pytest suite — runs with **only `numpy` and `pytest`** (torch-dependent tests skip if torch is absent). | `numpy`, `pytest` |

---

## 4. Prerequisites and environments

### Python packages
Use **one venv** with everything (point `KWS_ENCODE_PYTHON` and `KWS_TRAIN_PYTHON` to the same interpreter), or **two venvs** (encode venv without torch, fit venv with torch — `whisper_win_kws.py` lazy-imports heavy packages per subcommand):

- **Encode / calibrate / frozen / holdout venv:** `numpy`, `faster-whisper`, `onnxruntime`. Optional but recommended for stream building: `scipy` and `soundfile` (for FLAC and exact scipy filters/resampling; pure numpy FFT-filtering and linear resampling fallbacks exist for PCM WAV).
- **Fit (`fit` / `fit_full` / `fit_pilot`) venv:** `numpy`, `torch` (**CPU torch works fine for fitting** — `B` features are already cached on disk from `encode`; pass `--fit-device cpu` or use default `auto`), and `onnxruntime` (used by `export_win_onnx.py` for parity check at export). `torch` is **not** needed for `encode`.
- **Optional external TTS script venv:** install the external TTS package imported by `generate_wilga_clips.py` (`import wilga`, plus `onnxruntime`) according to its upstream documentation (see the external tool license note in section 2).
- **Offline tests:** `numpy` + `pytest` only.

For CUDA `int8` inference, CTranslate2 needs matching cuBLAS and cuDNN libraries. The `.sh` runners auto-discover `nvidia/cublas/lib` and `nvidia/cudnn/lib` in your Python `site-packages` (e.g., `nvidia-cublas-cu12`, `nvidia-cudnn-cu12` wheels) and prepend them to `LD_LIBRARY_PATH`. You can also set `CUDA_LIB_PATH` (colon-separated directories) or use system CUDA libraries.

**PyAV compatibility note (verified on fresh installs):** `faster-whisper 1.2.1` declares `av>=11` without an upper bound, and with PyAV `19.1.0` its internal `decode_audio` raises `TypeError: open() got an unexpected keyword argument 'metadata_errors'`. Our scripts avoid PyAV entirely for **WAV** inputs (`score_wav.py` and `win_stream_eval_lib.decode_mono16k` read WAV via stdlib `wave` + numpy; `asr_eval/run_whisper_asr.py` passes decoded numpy audio to `transcribe`, which uses standard mel padding internally). Only non-WAV compressed files (`.flac`, `.mp3`, `.ogg`) fall back to `decode_audio` — convert them to 16 kHz mono WAV with `ffmpeg` first (recommended for deterministic sample counts) or use a PyAV version supported by your `faster-whisper` release.

### Memory and disk sizing (computed from array shapes)
- A 160 s stream yields `2,000` ticks and `ceil(2000/3) = 667` rows.
- Fitting matrix `X` for 64 fit streams of 160 s before guard filtering: `64 × 667 = 42,688` rows × `8,960` × 4 bytes ≈ **`1.43 GiB`** upper bound (smaller after guard-band rows are removed). `offs` candidate loops free `X` between candidates. Fitted linear models themselves are tiny (`~4 × 27,000` floats each).
- Cached `B` matrices (`feat/*.npy`, `(n_rows, 1280)` float32) for a default full encode with `negval_bg`, `fleurs_test_cont`, and optional eval streams total roughly **`~0.62 GiB`** on disk (plus stream WAVs). Use a fast local disk for `feat/` memmaps and WAVs rather than a slow network share.

### No `chmod` / NFS-safe
None of the Python scripts in `kws/` call `os.chmod` or `chmod` or `os.umask` (they write via temp files + `os.replace` or `atomic_json`), so they work on NFS mounts where `chmod` is disallowed. Scripts never hardcode user home paths, NAS mounts, or LAN IPs.

---

## 5. Preparing input pools and manifests on your own data

### Inputs for your own runs
1. **Your real speech clips:** WAV files of the wake word spoken by the target voices you have permission to record, across different distances/angles/rooms if possible. **Listen to and verify every clip** before adding it to training or validation lists. Convert to 16 kHz mono PCM16 (`ffmpeg -i in.wav -ac 1 -ar 16000 -c:a pcm_s16le out.wav`). For stereo recordings with non-phase-aligned microphones, extract one channel explicitly (`-af "pan=mono|c0=c0"`) instead of averaging channels.
2. **Synthetic clips (optional):** WAV files of target-word or context speech and negative phrases from any TTS or recording source whose license permits your intended use (or use the optional external TTS script documented in section 2 under that external tool's license terms). `build_streams.py` accepts plain directories of `.wav` clips plus a phrase-labelled manifest for near-miss clips.
3. **Near-miss negative clips + phrase manifest:** `--near-miss-manifest` points to a `manifest.json` containing entries with `"file"` and `"phrase"` fields (the format written by `generate_wilga_clips.py --kind near_miss_negative` under `"negatives"` / `"files"`). `build_streams.py` splits **by phrase string** (85% train / 15% held-out by default, `--nm-hold-fraction` and `--nm-split-seed` `20261227` — yields 76 train / 13 held-out phrases on an 89-phrase input list) so held-out near-miss phrase types never appear in training negative pools. `negval_nm` uses only held-out phrases and is **never** used for threshold calibration.
4. **Negative background clips (`--audioset-bg-dir`):** a directory of ambient/background audio clips used for mixing background beds and building `negval_bg`. Deterministic sorted filename order partitions them disjointly into: first **120** clips (`val_bed` slice), next **130** (`train_bg`), remainder (`negval_bg`). Supply at least ~350 clips so the remainder slice is non-empty (`< 251` clips leaves `negval_bg` empty and raises a clear error). Use `--exclude-stems-file` (text stems one per line, or JSON list of strings) to exclude specific file stems/IDs from these pools so evaluation audio never leaks into training beds — and also keep frozen evaluation audio in a separate directory.
5. **Room impulse responses (`--rir-dir`, optional):** directory of impulse-response `.wav` files used for convolution augmentation inside `build_streams.py` (loaded as 16 kHz mono, truncated to `0.7 s`, L2-normalized). If omitted, RIR convolution is skipped with a printed note. Supply RIR files you have the right to use; RIRs are only processed locally and are not part of this repository.
6. **Negative calibration and frozen evaluation speech (`prepare_fleurs.py`):** FLEURS `pl_pl` (`google/fleurs`, **CC BY 4.0**) is used here for **negative calibration and frozen evaluation streams**:
   - FLEURS `test` split → `calA` continuous negative stream `fleurs_test_cont` (`--role calibration-negative`) and `cal_fleurs` stage input (`--fleurs-test-dir` + `--fleurs-test-tsv` for transcript screening).
   - FLEURS `train` split → frozen negative corpus (`--role frozen-test-negative`, output dir passed only to `eval_frozen_win.py --fleurs-dir` — never used for calibration or training).
   - `prepare_fleurs.py` also rejects transcripts matching `herm|ermes|ermez|termes|hermas|hermesz` (case-insensitive after NFKC/casefold) so wake-word-like utterances never enter negative sets.

### Manifest schemas
- `--real-train-manifest` — JSON list of path strings (relative paths resolved relative to the manifest's directory) or `{"files": [...]}`:
  ```json
  ["clips/real_01.wav", "clips/real_02.wav", "clips/real_03.wav"]
  ```
  Must be non-empty and all files must exist. Checked against `--val-real-manifest` and `--lock-file` (no overlap, no byte-identical copies of locked files).
- `--val-real-manifest` (optional) — JSON list of held-out real clip paths asserted disjoint from training real clips.
- `--speaker-b-val-stems` / `--speaker-b-val-stems-json` — list of utterance `"name"` strings treated as the held-out validation group on the speaker B stream; remaining utterances in that manifest go to `speaker_b_train_diag` (fresh local runs) / `speaker_b_train4_diag` (published v1 JSON key). Keep validation clips out of your real training manifest to maintain clean held-out status.
- Utterance metadata JSONs (`--s2-utterances-json`, `--speaker-b-utterances-json`, `--speaker-c-utterances-json`): JSON lists of `{"name": ..., "start_s": ..., "end_s": ...}` (float seconds from start of that session WAV):
  ```json
  [{"name": "u01", "start_s": 1.52, "end_s": 2.04}, {"name": "u02", "start_s": 4.10, "end_s": 4.66}]
  ```
  `build_streams.py` validates required keys and `start_s < end_s` and writes them into `manifests/` for `person_tables`.

---

## 6. End-to-end pipeline order on your own data

Strict methodology order (holdout is evaluated **last, once**):

```
prepare your sources -> lock holdout (SHA-256) -> build streams -> encode B (CUDA int8, bs=8)
   -> [optional pilot sanity fit] -> fit (offs on IV, thresholds on calA, raw-logit ONNX)
   -> streaming parity test -> frozen negative confirmation (verbatim thresholds)
   -> ONE-SHOT locked holdout evaluation (never tune afterwards)
```

### Step 0 — Workspace
```bash
export WORK_DIR="$PWD/kws_work"
mkdir -p "$WORK_DIR"
```
All scripts default `--work-dir` to `./kws_work` and use `streams/`, `manifests/`, `feat/`, `model/` inside it (override individually via `--streams-dir`, `--feat-dir`, `--manifest-dir`, `--model-dir`).

### Step 1 — Lock holdout first
```bash
python kws/holdout.py create-lock \
  --lock-file "$WORK_DIR/holdout-lock.json" \
  --paths holdout_data/ch0.wav holdout_data/ch1.wav holdout_data/segments.json \
  --source holdout_data/ch0.wav

python kws/holdout.py verify --lock-file "$WORK_DIR/holdout-lock.json"
python kws/holdout.py check --lock-file "$WORK_DIR/holdout-lock.json" --path data/some_training_clip.wav
```
Lock paths are stored relative to the lock file's directory. Passing `--lock-file` to `build_streams.py`, `whisper_win_kws.py`, `prepare_fleurs.py`, and `eval_frozen_win.py` verifies the lock; `build_streams.py` and `whisper_win_kws.py` also run `assert_allowed` on training inputs so locked paths, source-prefix derivatives, or byte-identical copies cannot enter training.

### Step 2 — Unpack negative calibration and frozen FLEURS evaluation splits
Download FLEURS `pl_pl` (`google/fleurs`, CC BY 4.0) `.tar.gz` and `.tsv` files yourself, then run:
```bash
# Optional dev negative directory for build_streams.py training-stream pools:
python kws/prepare_fleurs.py --split dev --role train-negative \
  --archive downloads/fleurs/dev.tar.gz --tsv downloads/fleurs/dev.tsv \
  --output-dir data/neg_dev --lock-file "$WORK_DIR/holdout-lock.json"

# FLEURS test -> calA continuous negative speech:
python kws/prepare_fleurs.py --split test --role calibration-negative \
  --archive downloads/fleurs/test.tar.gz --tsv downloads/fleurs/test.tsv \
  --output-dir data/cal_fleurs_test --lock-file "$WORK_DIR/holdout-lock.json"

# FLEURS train -> FROZEN negative corpus ONLY (never used before final frozen step):
python kws/prepare_fleurs.py --split train --role frozen-test-negative \
  --archive downloads/fleurs/train.tar.gz --tsv downloads/fleurs/train.tsv \
  --output-dir data/frozen/fleurs_train --lock-file "$WORK_DIR/holdout-lock.json"
```
Each output directory must be new/empty (the tool refuses non-empty directories so failed runs never leave silently mixed state). Manifest `files[].path` is the filename relative to `--output-dir`.

### Optional Step 2b — Generate your own synthetic clips with the external TTS script
Run these **only under the external TTS license terms in section 2** if you choose that tool — or generate synthetic clips by your own method and skip this step entirely:
```bash
python kws/generate_wilga_clips.py --kind positive --split train \
  --output-dir data/synth/positive_train --count-per-voice 1000
python kws/generate_wilga_clips.py --kind positive --split validation \
  --output-dir data/synth/positive_validation --count-per-voice 150
python kws/generate_wilga_clips.py --kind context_positive --split train \
  --output-dir data/synth/context_train --total-count 2800
python kws/generate_wilga_clips.py --kind near_miss_negative --split train \
  --output-dir data/synth/near_miss --per-phrase 7
python kws/generate_wilga_clips.py --kind negative --split train \
  --output-dir data/synth/general_negative --count-per-voice 500
```
CLI defaults above are software defaults of `generate_wilga_clips.py` — set counts appropriate for **your** dataset size. The script refuses non-empty output directories and writes `manifest.json` with SHA-256 hashes. Use `--voices` to select voices supported by the external TTS model (default: 7 Polish voice IDs), `--phrases-json` to supply your own phrase list for `negative`/`near_miss_negative`, and `--cuda` to run its ONNX Runtime sessions on CUDA if configured.

### Step 3 — Build streams (`build_streams.py`)
`--stages` selects any subset of `d2,legacy,cal_neg,cal_fleurs,wilga_val,real_eval` (default: all six). Streams and manifests for enabled stages are written under `$WORK_DIR/streams` and `$WORK_DIR/manifests`:

| Stage token | Required flags | Produced files under `$WORK_DIR` |
|---|---|---|
| `d2` | `--wilga-pos-dir`, `--ctx-pos-dir`, `--wilga-neg-dir`, `--real-train-manifest`, `--near-miss-manifest`, `--fleurs-dev-dir`, `--audioset-bg-dir` (optional `--rir-dir`) | `streams/d2_train_XXX.wav` (`--n-d2-streams` default `64`, duration `--d2-stream-duration` default `160` s) and `manifests/d2_placements.json` |
| `legacy` | `--wilga-pos-dir`, `--real-train-manifest`, `--near-miss-manifest`, `--fleurs-dev-dir`, `--audioset-bg-dir` (optional `--rir-dir`) | `streams/train_XX.wav` (`--n-legacy-streams` default `16`, duration `--legacy-stream-duration` default `160` s) and `manifests/train_placements.json` |
| `cal_neg` | `--near-miss-manifest`, `--audioset-bg-dir` | `streams/negval_bg.wav` and `streams/negval_nm.wav` (each `--neg-duration-s` default `3600` s = 1 h) — `negval_bg` is a background negative bed for `calA`; `negval_nm` is near-miss stress (never in `calA`) |
| `cal_fleurs` | `--fleurs-test-dir`, `--fleurs-test-tsv` | `streams/fleurs_test_cont.wav` — Hermes-screened FLEURS test clips concatenated with `--fleurs-cont-gap-s` (default `0.2` s) silence up to `--fleurs-cont-target-hours` (default `2.1` h), shuffled by `--fleurs-cont-seed` (default `20261227`) |
| `wilga_val` | `--wilga-val-pos-dir` (dir with ≥ `--wilga-val-count` wavs), `--audioset-bg-dir` | `streams/` synthetic validation stream WAV and `manifests/` placement JSON (`--wilga-val-count` default `1000`, seed `--wilga-val-seed` default `20261227`) |
| `real_eval` | Any of `--s2-wav` (+`--s2-utterances-json`), `--speaker-b-wav` (+`--speaker-b-utterances-json`, optional `--speaker-b-val-stems`), `--speaker-c-wav` (+`--speaker-c-utterances-json`) | Session stream WAVs and `manifests/s2_utterances.json`, `speaker_b_utterances.json`, `speaker_b_val_stems.json`, `speaker_c_utterances.json` |

Example command (fill in your own paths — omit `--stages` entries you are not building):
```bash
python kws/build_streams.py \
  --work-dir "$WORK_DIR" \
  --lock-file "$WORK_DIR/holdout-lock.json" \
  --stages d2,legacy,cal_neg,cal_fleurs,wilga_val,real_eval \
  --wilga-pos-dir data/synth/positive_train \
  --ctx-pos-dir data/synth/context_train \
  --wilga-neg-dir data/synth/general_negative \
  --wilga-val-pos-dir data/synth/positive_validation \
  --real-train-manifest manifests/real_train.json \
  --val-real-manifest manifests/real_val.json \
  --near-miss-manifest data/synth/near_miss/manifest.json \
  --near-miss-dir data/synth/near_miss \
  --fleurs-dev-dir data/neg_dev \
  --fleurs-test-dir data/cal_fleurs_test \
  --fleurs-test-tsv downloads/fleurs/test.tsv \
  --audioset-bg-dir data/bg_clips \
  --exclude-stems-file manifests/frozen_eval_stems.txt \
  --rir-dir data/rirs \
  --s2-wav recordings/session_a.wav --s2-utterances-json recordings/session_a_utts.json \
  --speaker-b-wav recordings/session_b.wav --speaker-b-utterances-json recordings/session_b_utts.json \
  --speaker-b-val-stems u01 u03 u05 \
  --speaker-c-wav recordings/session_c.wav --speaker-c-utterances-json recordings/session_c_utts.json
```
Labels and leakage behavior of `build_XY` in `whisper_win_kws.py`:
- Streams are loaded by `<key>.wav` from `streams/` and placements from `d2_placements.json` and `train_placements.json` in `manifests/`.
- Labels are computed at 80 ms tick times `t80 = (arange(n80) + 1) * 0.08` for placements whose `kind` is in positive kinds (`POS_KINDS` in code): positive on `t80 ∈ [max(act_a, act_b - 0.65), act_b + 0.12]`, guard band `[act_a - 0.35, a)` ∪ `(b, act_b + 0.45]` ignored, and `keep = (~guard) & (row >= 6)` in `build_XY`. Non-positive placement kinds are labeled `0`. `prot_mask_80` protects `[start_s - 0.3, end_s + 0.6]` around positive placements.
- Stream synthesis details (bed mixing, speed/EQ/RIR/gain/noise augmentation) are implemented in `build_streams.py` as software functions for **your** input pools — adjust pools/paths for your own data. `build_streams.py` rewrites target stage WAVs on re-run, so after rebuilding streams always pass **`--overwrite`** to `encode` to refresh cached `B` matrices (cache skip checks only array shape `(n_rows, 1280)`).

### Step 4 — Encode `B` features (`whisper_win_kws.py encode`)
```bash
export KWS_ENCODE_PYTHON="/path/to/encode-venv/bin/python"
"$KWS_ENCODE_PYTHON" -u kws/whisper_win_kws.py encode \
  --mode full \
  --work-dir "$WORK_DIR" \
  --whisper-model mobiuslabsgmbh/faster-whisper-large-v3-turbo \
  --device cuda --compute-type int8 --encode-bs 8 \
  --lock-file "$WORK_DIR/holdout-lock.json"
```
- Default stream counts for `encode`/`fit` are `--n-d2-fit 48` (`d2_train_000..047`), `--n-d2-iv 16` (`d2_train_048..063`), `--n-legacy-fit 16` (`train_00..15`) — CLI defaults you can change to match how many streams you built (use `--n-legacy-fit 0` to skip `train_XX` streams).
- Writes atomic `feat/<stem>_B.npy` float32 memmaps of shape `(n_rows, 1280)`. Skips cached files of matching shape unless `--overwrite` is passed.
- Encodes `negval_bg` and `fleurs_test_cont` (required for `fit` `calA` calibration) plus any optional evaluation stream WAVs present in `streams/`; missing optional streams are skipped with a printed note.

### Step 5 (optional) — Pilot sanity check
```bash
WORK_DIR="$WORK_DIR" LOCK_FILE="$WORK_DIR/holdout-lock.json" \
KWS_ENCODE_PYTHON="$KWS_ENCODE_PYTHON" KWS_TRAIN_PYTHON="/path/to/torch-venv/bin/python" \
  bash kws/run_win_kws_pilot.sh
```
`fit_pilot` fits on `d2_train_000..023` (3 seeds) with pilot offsets `(-3,-2,-1,0,1,2,3)`, checks IV on `d2_train_024..031` unprotected negatives, and runs a sanity calibration on partial negative slices (20 min background, 30 min FLEURS test — from `*_part*` caches or sliced from full `B`). Output is stdout-only and **never** a deployable threshold.

### Step 6 — Full fit, IV `offs` selection, `calA` calibration, ONNX export
Via shell runner (or run `fit` directly on existing `feat/`):
```bash
export KWS_TRAIN_PYTHON="/path/to/torch-venv/bin/python"
WORK_DIR="$WORK_DIR" LOCK_FILE="$WORK_DIR/holdout-lock.json" \
KWS_ENCODE_PYTHON="$KWS_ENCODE_PYTHON" KWS_TRAIN_PYTHON="$KWS_TRAIN_PYTHON" \
  bash kws/run_win_kws_full.sh

# Or directly (CPU torch is fine for fitting already-encoded features):
"$KWS_TRAIN_PYTHON" -u kws/whisper_win_kws.py fit \
  --work-dir "$WORK_DIR" --lock-file "$WORK_DIR/holdout-lock.json" --fit-device cpu
```
What `fit` (alias `fit_full`) does:
1. **Offset candidates on disjoint IV:** `CANDIDATE_OFFS` = `back6` `[-5..0]`, `mid7` `[-4..2]`, `center7` `[-3..3]`. Each fits one linear probe (`seed=0`, `wd=0.01`, `lr=0.005`, `epochs=10`, `pw_mode="sqrt"`) on `fit_keys` and is scored on disjoint `iv_keys` (`d2_train_{n_d2_fit .. n_d2_fit + n_d2_iv - 1}` — never in `fit_keys`). Selection metric: IV recall at IV unprotected-negative `q99.9` quantile threshold (`iv_recall` on the selection kinds; also records all-positive recall at `q99.9`/`q99.99` locally). Strict `>` comparison keeps earliest candidate on ties. The released model's recorded `offs_selected` is `mid7` = `[-4, -3, -2, -1, 0, 1, 2]`.
2. **3-seed fit & fold (`probe_lib.fit_probe`):** `mu = X.mean(axis=0)`, `sd = max(X.std(axis=0), 0.03)` (std floor `0.03`), normalization applied outside `forward` as `(x - mu)/sd`; `AdamW(lr=0.005, weight_decay=0.01)`; mini-batches `bs = 1024` drawn uniformly with replacement; steps `max(250, int(epochs * n / bs))` with `epochs = 10`; `binary_cross_entropy_with_logits` with per-sample loss weight `pw = sqrt(neg_n / max(1, pos_n))` on positive rows and `1.0` on negatives. `fold_ensemble` computes `w_raw = w_n/sd`, `b_raw = b_n - sum(mu*w_n/sd)` in float64 and averages over seeds `(0, 1, 2)` → `float32` `w` and scalar `b`.
   - Fold parity check compares `score_folded(X[:512], w, b)` against mean of `score_features(m, X[:512])` (which **normalizes `(x - mu)/sd`** first) and raises if `fold_diff >= 1e-3`.
3. **Raw-logit ONNX export (`export_win_onnx.py`):** exports `self.lin(x).squeeze(-1)` (ONNX `Gemm` `lin.weight`/`lin.bias` + `Constant` + `Squeeze`, **no sigmoid**) with input `features` and output `score`, `opset_version=17`, dynamic batch, `dynamo=False` (legacy exporter → IR 8, same graph as released interface), verified via `onnxruntime` CPU vs `X @ w + b` with assert `< 1e-4`.
4. **Local scoring & calibration on `calA`:**
   - Scores available streams with NumPy `score_folded` (`scores_<stream>.npy`) and ONNX `onnxruntime` CPU (`onnx_scores_<stream>.npy`) in `model/`.
   - Computes `tables` on **ONNX logits** for budgets `(0.0, 0.05, 0.1, 0.33, 0.5, 1.0)` using `neg_threshold_exact` (`event_count` with cooldown 9, hours = row-grid `(len(bg)+len(ft))*0.24/3600`).
   - Writes to `$WORK_DIR/model/`:
     - `hermes_win_linear_dyn.onnx`, `weights_folded.npz` (`w`, `b`, `offs`), `deploy_config.json` (`threshold` = budget `0.0` `T_logit_exact`, `offs`, `whisper_model_path`, `score_type: "logit"`, `cooldown_frames: 9`, `encode_bs: 8`, relative `"onnx"` filename);
     - `results_win_kws.json` — **local training runs write full training metadata** (`pos_kinds`, `fit_streams`, `offs_selection`, etc.) plus `tables` from local `person_tables` output keys. **The published HF `results_win_kws.json` omits `pos_kinds`, `fit_streams`, and `offs_selection` and uses neutral published labels/keys described in section 10.**
     - Local `.npy` score arrays named by internal stream stem. (When quoting published HF `eval/scores/` files, use the neutral published filenames in section 10 — never confuse local stream-stem filenames with published filenames.)

### Step 7 — Streaming online/offline parity test (before frozen/holdout)
```bash
"$KWS_ENCODE_PYTHON" -u kws/test_win_kws_streaming.py \
  --onnx "$WORK_DIR/model/hermes_win_linear_dyn.onnx" \
  --wav /path/to/non_holdout_test_16k.wav \
  --offs -4 -3 -2 -1 0 1 2 --encode-bs 8 \
  --whisper-model mobiuslabsgmbh/faster-whisper-large-v3-turbo
```
- Input WAV must be 16 kHz mono PCM16 (≥ 10 s recommended, never a holdout file). Default `--threshold` for this feature test is `1e9` so cooldown never interferes.
- Compares random PCM byte chunks (with `reset()`) vs fixed 80 ms ticks, and online features vs offline `encode_b_matrix` on fully covered rows. Expects `max diff = 0.0` on aligned groups (asserts `< --tolerance` default `1e-4`); exits non-zero on failure.

### Step 8 — Frozen negative confirmation (verbatim locked thresholds)
Run only after model/thresholds are locked and streaming parity passes:
```bash
# Via runner (reads offs and budgets 0.0/0.33/1.0 thresholds verbatim from results_win_kws.json; default expected counts 2841 / 348):
WORK_DIR="$WORK_DIR" \
FLEURS_DIR="$PWD/data/frozen/fleurs_train" \
AUDIOSET_DIR="$PWD/data/frozen/audioset_frozen" \
KWS_EVAL_PYTHON="$KWS_ENCODE_PYTHON" \
  bash kws/run_frozen_win_kws.sh

# Or directly (use custom expected counts or 0 to disable count assertions for your own frozen set sizes):
"$KWS_ENCODE_PYTHON" -u kws/eval_frozen_win.py \
  --fleurs-dir data/frozen/fleurs_train \
  --audioset-dir data/frozen/audioset \
  --expected-fleurs-count 2841 --expected-audioset-count 348 \
  --onnx "$WORK_DIR/model/hermes_win_linear_dyn.onnx" \
  --offs -4 -3 -2 -1 0 1 2 \
  --thresh 12.79725170135498 11.79725170135498 10.738729476928711 \
  --label my_frozen --out "$WORK_DIR/frozen/report.json" \
  --gate-fa-per-h 0.1
```
- Never re-tune `--thresh` on frozen outputs. Concatenates clips with `--gap-seconds` (`0.2 s` default) into `--chunk-seconds` (`1800 s` default) blocks, encodes each block at `bs=encode_bs`, scores ONNX on CPU (`intra_op_num_threads=1`), and sums per-block `event_count` (cooldown `--cooldown` default `9` resets across block boundaries).
- JSON records `hours_by_source` (clip-only durations excluding gaps — denominator for `events_per_h` matching original schema), `scored_block_hours_by_source` (includes gaps, with `events_per_scored_block_hour`), `total_hours`, `cooldown_frames`, and saved score arrays `<out_stem>_<source>_scores.npy`. Optional `--enforce-gate` with `--gate-fa-per-h` returns exit 1 on failure (use after reviewing report).
- Published frozen reference numbers (kept unchanged in HF `eval/`): official duration `10.13830 h` (`fleurs_train` `9.17988 h`, `audioset_frozen` `0.95841 h`); at default `T=12.79725170135498` → 2 events = `0.19727/h` (95% CI `0.024–0.713/h`) — **fails `<0.1/h` gate**.

### Step 9 — ONE-SHOT locked holdout evaluation (last step)
```bash
"$KWS_ENCODE_PYTHON" -u kws/eval_holdout_win.py \
  --lock-file "$WORK_DIR/holdout-lock.json" \
  --ch0-wav holdout_data/ch0.wav \
  --ch1-wav holdout_data/ch1.wav \
  --segments-json holdout_data/segments.json \
  --onnx "$WORK_DIR/model/hermes_win_linear_dyn.onnx" \
  --offs -4 -3 -2 -1 0 1 2 --thresh 12.79725170135498 \
  --label my_locked_final --out-dir "$WORK_DIR/holdout"
```
Guarantees enforced before any model loads:
- Verifies lock file schema and SHA-256/size of every locked file.
- Verifies each `--ch*-wav` SHA-256 is in the lock hashes (byte-identical to locked holdout content); refuses un-locked inputs.
- Refuses to overwrite an existing report unless `--force` is passed.

Output JSON contains no local file paths (`"onnx"` is basename, `"lock_file_sha256"` and `"locked_files_count"` recorded, segment `"path"` fields stripped). It records **both**:
1. `n_events_cooldown_event_count`, `event_count_rows`, `event_count_tick_start_s`, `event_count_label_times_s` — exact production/`event_count` semantics (cooldown from last **counted** event).
2. `n_event_clusters_cooldown2.16s` + `event_intervals_row_t_s` (when cooldown is 9) and `n_interval_envelopes_chained` / `interval_envelopes_s` — legacy chained interval grouping that updates the last row on every above-threshold row (`tt = (3*r+1)*0.08`, start `tt-0.08`, end `tt`).

Published locked holdout numbers (unchanged, in HF `eval/`): at `T = 12.79725170135498`, `event_count` gives **5 events per channel** at rows `[7, 17, 35, 44, 53]` (tick starts `[1.68, 4.08, 8.40, 10.56, 12.72]` s, label times `[1.76, 4.16, 8.48, 10.64, 12.80]` s), while JSON interval envelopes show **3 envelopes per channel** (`ch0`: `[1.68, 2.0]`, `[4.08, 4.64]`, `[8.4, 13.28]`; `ch1` last envelope `[8.4, 13.04]`). There are **0 above-threshold rows inside any of the three ASR-labelled `"Wrocław"` segments** (`[0.0,1.3]`, `[5.56,6.73]`, `[12.16,12.41]` s), although the third envelope spans wall-clock across `[12.16,12.41]` while bridging between later utterances. Labels are **Whisper ASR outputs, not human-verified transcripts** (some quiet segments are ASR silence hallucinations). Small sample: 0 events on 30 s would still have a two-sided 95% Poisson upper bound of **~443/h** (`3.689 / (30/3600)`). It is a single 30 s recorded session with a limited voice set, not an independent multi-speaker benchmark.

If holdout fails your expectations, **never** tune threshold on holdout and keep calling it holdout: record the result, revise on training/calibration data only, and lock a **new** untouched holdout before testing a new version.

---

## 7. Standalone tools for the pre-trained model

### 7.1 `score_wav.py`
```bash
python kws/score_wav.py \
  --wav /path/to/sample_16k.wav \
  --onnx /path/to/hermes_win_linear_dyn.onnx \
  --threshold 12.79725170135498 \
  --offs -4 -3 -2 -1 0 1 2 \
  --encode-bs 8 --cooldown 9 \
  --json scores_summary.json --save-scores row_scores.npy
```
- Strictly validates `--wav` with stdlib `wave` (**16 kHz, 1 channel, 16-bit PCM**); fails with exit code 2 and an ffmpeg conversion command **before** importing `faster_whisper` or `onnxruntime`.
- Option precedence: explicit CLI flag > `--config` (or `deploy_config.json` beside script if present) > built-in defaults (`12.79725170135498`, `-4..2`, `mobiuslabsgmbh/faster-whisper-large-v3-turbo`, `encode_bs=8`, `cooldown=9`). Relative config `"onnx"` resolves against config directory. `--offs` accepts space- or comma-separated ints.
- Prints events (row, tick-start `0.24*r` s, label time, score) and summary; `--json` writes summary JSON and `--save-scores` writes `(n_rows,)` float32 `.npy`. Prints stderr warnings on `--device cpu`, `--compute-type != int8`, or `--encode-bs != 8`.

### 7.2 `calibrate_threshold.py`
```bash
python kws/calibrate_threshold.py \
  --neg-wav recordings/bg_1.wav recordings/speech_2.wav \
  --onnx /path/to/hermes_win_linear_dyn.onnx \
  --score-source onnx \
  --budgets 0.0 0.1 0.33 0.5 1.0 --target-budget 0.0 \
  --out-json my_cal_report.json --out-config my_deploy_config.json
```
- Each `--neg-wav` is scored separately as its own cooldown stream (cooldown does not span separate files), matching `calA` two-stream convention. Hours reported both as row-grid (`sum(n_rows)*0.24/3600`, used for budget math) and decoded audio hours.
- `--score-source numpy` uses `--weights` (`weights_folded.npz`) without importing `onnxruntime`; never imports `torch`.
- `--out-config` writes a `deploy_config.json` for `--target-budget` (with `"onnx"` as filename relative to config dir — place it beside the ONNX or edit `"onnx"`/`HERMES_SPEAKER_KWS_ONNX`).
- Calibration advice: ambient-only audio gives optimistic thresholds without near-miss coverage. Include everyday speech, TV/radio, and near-miss non-target words in separate calibration runs and always verify on a separate negative corpus and a separate near-miss stress set.

### 7.3 `verify_model.py`
After `hf download sorekuk/hermes-wake-pl --local-dir ./hermes-wake-pl`:
```bash
python kws/verify_model.py --model-dir ./hermes-wake-pl
```
Checks byte size (`36,245`) and SHA-256 (`b05f92...`), `weights_folded.npz` shapes/dtypes/`offs`, `deploy_config.json` consistency (relative `onnx` path, threshold, `offs`, `score_type: "logit"`, `cooldown_frames` 9, `encode_bs` 8 — skips cleanly if `deploy_config.json` absent), and via `onnxruntime` CPU: `features`/`score` names and shapes, dummy `(2, 8960)` finite `(2,)` output, linearity residual `< 1e-3` (no sigmoid), and `ONNX` vs `X @ w + b` parity `< 1e-3` (typically `~3.05e-5`).

For **your own retrained** model (different weights/hash/size):
```bash
python kws/verify_model.py --model-dir "$WORK_DIR/model" --skip-sha256 --skip-size
```
(`--skip-onnx-runtime` runs file/npz/config checks with numpy only.)

### 7.4 `export_win_onnx.py`
```bash
# Re-export raw-logit ONNX from weights_folded.npz (requires torch + onnxruntime):
python kws/export_win_onnx.py --weights weights_folded.npz --out reexported.onnx

# Verify an existing ONNX against weights_folded.npz (no torch needed):
python kws/export_win_onnx.py --verify-only --onnx hermes_win_linear_dyn.onnx --weights weights_folded.npz
```

---

## 8. Published HF `eval/` artifacts and recompute script

Download from https://huggingface.co/sorekuk/hermes-wake-pl (`hf download sorekuk/hermes-wake-pl --local-dir ./hermes-wake-pl`) and run:

```bash
python ./hermes-wake-pl/eval/recompute_metrics.py
python ./hermes-wake-pl/eval/recompute_metrics.py --onnx ./hermes-wake-pl/hermes_win_linear_dyn.onnx
```

`eval/scores/` published `.npy` filenames (all 18 are 1-D float32 raw logit arrays, byte-identical to original saved arrays):
- NumPy fold scores: `scores_negval_bg.npy`, `scores_fleurs_test_cont.npy`, `scores_negval_nm.npy`, `scores_synthetic_val.npy`, `scores_val_real_a.npy`, `scores_speaker_b.npy`, `scores_speaker_c.npy`;
- ONNX logit scores: `onnx_scores_negval_bg.npy`, `onnx_scores_fleurs_test_cont.npy`, `onnx_scores_negval_nm.npy`, `onnx_scores_synthetic_val.npy`, `onnx_scores_val_real_a.npy`, `onnx_scores_speaker_b.npy`, `onnx_scores_speaker_c.npy`;
- Frozen arrays: `frozen_fleurs_train_scores.npy`, `frozen_audioset_scores.npy`;
- Holdout arrays: `holdout_ch0_scores.npy`, `holdout_ch1_scores.npy`.

Published `results_win_kws.json` differences from local fresh training output (all documented in `eval/NOTES.md`):
- Omits top-level fields `pos_kinds`, `fit_streams`, `offs_selection` (publication policy; evaluation results unaffected).
- `tables[*]` uses keys `s2` (displayed in card as `val_real_a` — real-speech validation subset, explored earlier so not a pristine holdout), `speaker_b_val` (real-speech validation subset B, held-out, `n=5`), `speaker_b_train4_diag` and `speaker_c_diag` (diagnostic subsets, not held out), `synthetic_val` and `synthetic_val_bg_ev_per_h` (synthetic-voice validation stream recall and background event rate), plus `nm_stress_ev` / `nm_stress_per_h` and standard `calA` fields.
- `recompute_metrics.py` uses `onnx_scores_*.npy` for threshold tables (matching `tables_score_source` / `onnx_logit_parity_note`) and compares `scores_*` vs `onnx_scores_*` over the 7 streams (`negval_bg`, `fleurs_test_cont`, `negval_nm`, `synthetic_val`, `val_real_a`, `speaker_b`, `speaker_c` = 77,356 rows, max diff `2.670288e-5`). Default run requires only `numpy` and passes **79/79** cross-checks (**82/82** with `--onnx`).
- Per-utterance recall ratios depend on per-utterance `end_s` annotation lists not shipped in `eval/`; their exact values are preserved in `results_win_kws.json` and the formula is implemented in `person_tables`.

---

## 9. Offline tests (`kws/tests/`)

Run with `numpy` + `pytest` only (no GPU, torch, `faster_whisper`, `onnxruntime`, model downloads, or external files required):

```bash
PYTHONDONTWRITEBYTECODE=1 python -m pytest kws/tests/ -v -p no:cacheprovider
```

Covers: window bounds/zero-padding, offset stacking parity across modules, aligned batch/tail-padding logic and parity with fake encoder/ONNX session, cooldown `event_indices`/`event_count`/`event_times` boundaries and non-chain semantics, `neg_threshold_exact` predecessor-candidate optimality, positive/guard label rules, algebraic `fold_ensemble` parity, `person_tables` on synthetic manifests, SHA-256 lock creation/tamper/copy guards and CLI, deterministic stream synthesis functions and 76/13 phrase split, model dir file/config checks without `onnxruntime`, `recompute_metrics.py` on synthetic `.npy` fixtures (and tamper detection, plus published HF `eval/` via repo-relative path when present), `score_wav.py` strict WAV failure before heavy imports, heavy-import isolation in `-I -B` subprocesses, and ASR WER normalization/scoring helpers.

Two tests in `test_export_verify_recompute.py` run real `torch`/`onnx` ONNX export and `fit_probe` fold parity and skip cleanly when torch/onnxruntime/onnx are not installed. Separately, `kws/test_win_kws_streaming.py` is the real-model GPU/streaming parity script run explicitly in Step 7.
