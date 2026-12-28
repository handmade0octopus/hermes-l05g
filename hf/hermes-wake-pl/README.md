---
license: mit
language:
  - pl
library_name: onnx
tags:
  - wake-word
  - keyword-spotting
  - kws
  - polish
  - onnx
  - faster-whisper
  - hermes
---

# hermes-wake-pl — Polish "hermes" wake-word detector (Whisper encoder + linear temporal probe)

**`hermes-wake-pl`** is a Polish wake-word detector for the word **"hermes"** — the **hermes-l05g** project's own model, trained by the project author. It is a small **linear temporal probe** on frozen encoder embeddings from **`faster-whisper-large-v3-turbo`** (`mobiuslabsgmbh/faster-whisper-large-v3-turbo`, MIT), exported as a compact **36,245-byte ONNX raw-logit head**. It listens on a 16 kHz mono microphone stream and produces a raw logit score every **0.24 s**; in the project's speaker bridge it runs in production as the front-end wake/session opener paired with Whisper ASR confirmation and endpointing.

- **Model license: MIT.** The Polish wake-word model weights and this model repository are released under the MIT license. Full MIT license text is in [`LICENSE`](./LICENSE).
- **Code license: MIT.** The companion training, evaluation, and server bridge code is also MIT.
- **How training data was made (complete statement):** the model was trained by the project author on a combination of **real and synthetic speech**.

**Links:**
- **Hugging Face model repository:** https://huggingface.co/sorekuk/hermes-wake-pl
- **Companion GitHub repository (code, training/evaluation pipeline, speaker bridge, docs):** https://github.com/handmade0octopus/hermes-l05g

---

## License

**MIT** for the model weights (`hermes_win_linear_dyn.onnx`, `weights_folded.npz`) and this model repository (`deploy_config.json`, `eval/` evaluation metadata and score arrays, `score_wav.py`, and this card). See [`LICENSE`](./LICENSE) for the exact MIT license text (`Copyright (c) 2026 Hermes L05G contributors`), identical to the root `LICENSE` of the companion GitHub repository https://github.com/handmade0octopus/hermes-l05g.

Under MIT you may use, copy, modify, merge, publish, distribute, sublicense, and/or sell the model and repository contents, subject to including the MIT copyright and permission notice in copies or substantial portions.

### Third-party runtime model and evaluation dataset credits

This model does **not** bundle or redistribute the Whisper encoder or any evaluation audio. The following third-party components and **evaluation/calibration negative datasets** are credited here:

| Component / dataset | Role | License / terms |
|---|---|---|
| `faster-whisper` / CTranslate2 / Whisper `large-v3-turbo` (`mobiuslabsgmbh/faster-whisper-large-v3-turbo`) | Frozen encoder used at inference time to compute `B_k` features (`int8` on CUDA); **not redistributed** in this repo — downloaded from Hugging Face by `faster-whisper` | **MIT** |
| `google/fleurs` (`pl_pl`) — https://huggingface.co/datasets/google/fleurs | **Evaluation / calibration negative speech only:** FLEURS `test` continuous negative stream in calibration set `calA`, and FLEURS `train` negative clips in the frozen negative evaluation corpus | **CC BY 4.0** |
| AudioSet evaluation slice via `agkphysics/AudioSet` on Hugging Face — https://huggingface.co/datasets/agkphysics/AudioSet | **Negative evaluation only:** the 348 frozen negative clips (`audioset_frozen`) in the frozen negative corpus | Annotations **CC BY 4.0**; underlying audio comes from YouTube — used internally for negative evaluation only and **not redistributed** here. Respect YouTube's terms and original creators' rights when obtaining AudioSet audio yourself. |
| `onnxruntime` | Runs the small linear ONNX head on CPU (`CPUExecutionProvider`) | **MIT** |

### Related model: English "Hey Hermes" (`hey_hermes.tflite` by Nous Research — not our model)

The companion GitHub repository can also use **Nous Research's** ready-made English wake-word model for English **"hey hermes"**:

- **`hey_hermes.tflite`** comes from [`NousResearch/hermes-agent`](https://github.com/NousResearch/hermes-agent) (`speech/wake_word/wakewords/hey_hermes.tflite`) — **Nous Research's model, not trained by us**. Its license is **MIT**; per its upstream README it was trained with the **openWakeWord** training pipeline (`https://github.com/dscripka/openWakeWord`, Apache-2.0). It is bundled in the companion GitHub repo at `server/models/hey_hermes.tflite` with its license file (`server/models/LICENSE-hermes-agent.txt`).
- File facts: **206,764 bytes** (~206 KB), label `hey_hermes`, SHA-256 `744fdd81fedc28ff1b9268baee20876cdf9bf1bc6f06bc2ed5c9cbebc1a44b1d`.
- Runtime: runs on **CPU** via **`pyopen-wakeword`** (rhasspy's fork of openWakeWord, **Apache-2.0**); its wheel bundles the shared mel-spectrogram and embedding models so nothing extra downloads at runtime.

| | **`hermes-wake-pl` (this model)** | **`hey_hermes.tflite` (Nous Research)** |
|---|---|---|
| Origin | **Trained by this project's author** (linear probe on Whisper `large-v3-turbo` encoder) | **Nous Research's** model from `NousResearch/hermes-agent` (trained with openWakeWord pipeline) |
| Phrase / language | Polish **"hermes"** | English **"hey hermes"** |
| Size / format | **36,245 bytes**, ONNX (`Gemm` + `Squeeze`), raw logit output | **206,764 bytes**, TFLite, label `hey_hermes` |
| Engine & hardware | `faster-whisper` `large-v3-turbo` `int8` on **CUDA GPU** + tiny ONNX head on CPU | **`pyopen-wakeword`** on **CPU only** (zero GPU VRAM) |
| Model license | **MIT** | **MIT** (openWakeWord / pyopen-wakeword Apache-2.0) |
| Threshold style | Raw logit (default `12.79725170135498`), cooldown 9 rows (2.16 s) | Score on 0–1 scale (bridge default `0.6`) + consecutive confirmation frames (bridge default `3`) |

---

## Intended use and out-of-scope uses

### Intended use
- Keyword spotting for the Polish word **"hermes"** on **16 kHz mono** microphone streams in a local voice-assistant bridge (designed for the Hermes L05G speaker bridge, where the speaker is a thin audio client streaming PCM to a server with an NVIDIA GPU — the model does **not** run on the speaker's 512 MiB ARM SoC).
- Designed to be used as a **front-end session/command opener paired with Whisper ASR confirmation and endpointing** inside a state machine with chimes, LED states, and cooldown guards (this is how the production bridge uses it).
- **Runtime hardware:** CUDA GPU running `faster-whisper` `large-v3-turbo` at `compute_type="int8"` for the KWS encoder, using its **own dedicated `WhisperModel` instance** separate from ASR `transcribe()` calls so KWS encoding never blocks or corrupts ASR decoding. Measured on a **GTX 1050 Ti (75 W, 4 GB)**:
  - **~0.9–1.0 GiB extra VRAM** for the KWS encoder (~1.7–2.1 GiB total together with production ASR `large-v3-turbo` on a 4 GiB card);
  - **~0.30 s compute per group of 8 windows every 1.92 s of audio (~16% GPU utilization)**;
  - ONNX linear head runs on CPU in `onnxruntime` (`CPUExecutionProvider`, `intra_op_num_threads=1`).

### Out-of-scope uses
- **General speech recognition / transcription** (outputs one linear score per 0.24 s row, not text).
- **Voice authentication, speaker verification, or identity-based access control:** **anyone** saying "hermes" can trigger it; it does not verify *who* spoke.
- **Guaranteed speaker-independent performance on arbitrary voices:** evaluation covered a limited set of voices; generalization to unseen speakers, children, different accents, microphones and room acoustics is not guaranteed. Some reported real-voice metrics come from diagnostic/non-holdout subsets and are labelled as such below.
- **Safety-critical controls without confirmation** (locks, heaters, machinery, emergency actions): never let an unconfirmed wake-word hit directly execute a safety-critical action.
- **Reliable detection of mid-sentence "hermes" embedded in fluent continuous speech** at the default threshold (measured peaks below threshold are reported below; intentional threshold trade-off).
- **Covert monitoring or processing of audio where recording is not permitted by law.**

---

## Model details

### Exact feature geometry and head

| Item | Value |
|---|---|
| Input audio | **16 kHz mono float32**, `int16 / 32768.0` |
| Base tick | **80 ms** = **1,280 samples** |
| Probe row step | **3 ticks = 0.24 s** = **3,840 samples** |
| Sliding window per row `r` | **2.0 s** (25 ticks = **32,000 samples**): for tick `j = 3*r`, audio samples **`[(j - 21) * 1280, (j + 4) * 1280)`** (zero-padded outside received stream history). Contains **0.24 s** of right context after tick `j`. |
| Log-mel features | `faster_whisper` `FeatureExtractor` on each 2.0 s segment with **`padding=0`** → `(128, 200)` float32 (200 frames at 10 ms hop — **no** 30 s padding), converted with `get_ctranslate2_storage` |
| Whisper encoder | `WhisperModel("mobiuslabsgmbh/faster-whisper-large-v3-turbo", device="cuda", compute_type="int8")` → `model.model.encode(sv, to_cpu=True)` (CTranslate2 API — **not** `transcribe`) → `(batch, 100, 1280)` frames at 20 ms |
| Per-row vector `B_k` | **`B_k = mean(encoder_out[84:88], axis=0)`** → 1,280-dim vector (frames `84, 85, 86, 87` = 4 × 20 ms = 80 ms at window-relative offset `4 × 21 = 84`) |
| Temporal offsets `offs` | **`[-4, -3, -2, -1, 0, 1, 2]`** (7 offsets; `6 × 0.24 s = 1.44 s` span between oldest and newest `B` index) |
| Probe feature vector (row `r`) | Concatenation `B_{r+off}` for `off ∈ offs`, lower indices clipped at `0`: offline `jgrid = np.clip(np.arange(n)[:, None] + offs[None, :], 0, n-1)`; online computes `B` up to `r + max_off` **before** scoring row `r` so `r + max_off` always exists → **`7 × 1280 = 8,960` float32 features** |
| Head | Linear `nn.Linear(8960, 1)` without activation, `.squeeze(-1)`. A 3-seed linear ensemble (seeds `0, 1, 2`) is averaged in logit space and algebraically folded into a single raw-feature `(w, b)` — exact for linear models. ONNX nodes: `Gemm` (`/lin/Gemm`, `transB=1`) + `Constant` + `Squeeze` (`/Squeeze`) — **no sigmoid** |
| Input tensor | **`features`** (float32, `['batch', 8960]`) |
| Output tensor | **`score`** (float32, `['batch']`, **raw logit**) |
| ONNX format | opset **17**, IR version **8**, producer `pytorch 2.6.0` |
| ONNX file size | **36,245 bytes** |
| ONNX SHA-256 | **`b05f921602d7916810744b6daf0e1cd58f44fd56175af6c415fd315ceb33e2f2`** |
| `weights_folded.npz` | `w` (`(8960,)` float32), `b` (scalar float32 = **`-4.136007308959961`**), `offs` (`[-4, -3, -2, -1, 0, 1, 2]`) — lets anyone verify weights via plain `X @ w + b` without ONNX |

### Why raw logits instead of sigmoid
The decision thresholds (`~10.74`–`12.80` and above) sit deep in the flat tail of the sigmoid. In float32:

| Raw logit `T` | `sigmoid(T)` (float64 reference) | `sigmoid(T)` in float32 | Distance from `1.0` (in float32 ULPs below `1.0`) |
|---:|---:|---:|---:|
| `10.738729476928711` | `0.99997831` | `0.9999783039` | ~364 ULPs |
| `11.79725170135498` | `0.99999247` | `0.9999924898` | ~126 ULPs |
| `12.79725170135498` | `0.99999723` | `0.9999972582` | ~46 ULPs |

(Float32 spacing just below `1.0` is `2^-24 ≈ 5.96e-8` and just above `1.0` is `2^-23 ≈ 1.19e-7`, so once `exp(-T) < 2^-24` — i.e., `T > 16.6356` — `float32(1 + exp(-T))` rounds to `1.0` and the sigmoid output becomes exactly `1.0`.) The entire calibrated threshold range from `10.739` to `12.797` spans only a few dozen float32 probability steps near `0.99999`, whereas raw logits preserve full resolution. Raw logits are **scores, not calibrated probabilities**.

### Trigger rule (exact `event_count` and online semantics)
Given a score stream `sc` (one raw logit per 0.24 s row), threshold `T`, and `cooldown = 9` rows (`2.16 s`):
1. Find indices `ix` where `sc[i] >= T` (`>=`, not `>`).
2. The first qualifying index `ix[0]` is an event; set `last_event_index = ix[0]`.
3. For each subsequent `i` in `ix`: if **`i - last_event_index >= cooldown`** (`i - last_event_index >= 9`), count a new event and set `last_event_index = i`; otherwise ignore it.

`last_event_index` updates **only on a counted event** (not on every above-threshold row). This matches production online `WhisperWinKwsWake` (`(r - self._last_event_row) >= self.cooldown_frames` with `_last_event_row` updated only when a hit fires). Cooldown `9` rows = `2.16 s` (smallest integer number of 0.24 s steps `>= 2.0 s`: `ceil(2.0/0.24 - 1e-9) = 9`).

### `encode_bs = 8` is mandatory for threshold parity
CTranslate2 `int8` chooses different GEMM kernels depending on batch size:
- Encoding one window at a time (`B = 1`) differs from `B = 8` (**cosine similarity ~0.97–0.996, max feature difference ~0.9**).
- Encoding complete groups of `encode_bs = 8` windows **aligned to multiples of 8** (`k0 % 8 == 0`) once the newest window in the group has arrived is **bit-identical** to offline `bs = 8` encoding (**max abs diff `0.0`**).

The streaming runtime (`server/whisper_win_kws_wake.py` in the GitHub repo) encodes aligned groups of 8 using a **16 s ring buffer** (`WIN_SAMPLES * 8 = 256,000` samples) because a group's oldest window starts `3.68 s` before its group is encoded; a shorter 4 s ring could overwrite old audio when large PCM chunks arrive. **Changing `encode_bs` invalidates the calibrated threshold `12.79725170135498`.**

*Offline tail convention (`score_wav.py`):* complete aligned groups of 8 are bit-identical to offline `bs=8` encoding. For a final incomplete group of `< encode_bs` rows in a finite file, `score_wav.py` pads the batch with the last window repeated to `encode_bs` rows so every encoder call has batch shape 8, then discards padded outputs (the historical offline loop ran an unpadded smaller batch on that tail). Bit-identical parity is guaranteed on complete aligned groups of 8.

---

## Quick start

### 1. Install dependencies
You need `numpy`, `onnxruntime` (for the CPU head), and `faster-whisper` with CUDA libraries for CTranslate2 `int8`:

```bash
pip install numpy onnxruntime faster-whisper
```
`faster-whisper` on CUDA `int8` requires compatible NVIDIA **cuBLAS** and **cuDNN** libraries — follow https://github.com/SYSTRAN/faster-whisper#installation for your CUDA version.

### 2. Download this model repository
```bash
hf download sorekuk/hermes-wake-pl --local-dir ./hermes-wake-pl
```
Or via `huggingface_hub` in Python:
```python
from huggingface_hub import snapshot_download
model_dir = snapshot_download("sorekuk/hermes-wake-pl")
```

### 3. Score a WAV file with `score_wav.py`
`score_wav.py` strictly validates input as **16 kHz mono 16-bit PCM WAV** (via stdlib `wave`, **no PyAV file decoding needed** — works regardless of PyAV version). Convert audio with ffmpeg if needed:

```bash
ffmpeg -i your_clip.wav -ac 1 -ar 16000 -c:a pcm_s16le sample_16k.wav

# deploy_config.json and hermes_win_linear_dyn.onnx are found next to score_wav.py automatically:
python ./hermes-wake-pl/score_wav.py --wav sample_16k.wav

# Or explicit flags:
python ./hermes-wake-pl/score_wav.py \
  --wav sample_16k.wav \
  --onnx ./hermes-wake-pl/hermes_win_linear_dyn.onnx \
  --threshold 12.79725170135498 \
  --offs -4 -3 -2 -1 0 1 2 \
  --encode-bs 8 \
  --cooldown 9 \
  --json scores_summary.json \
  --save-scores row_scores.npy
```
Notes:
- `score_wav.py` prints human-readable event times and scores, and writes optional JSON (`--json`) and per-row `.npy` (`--save-scores`).
- Defaults come from `--config` / `deploy_config.json` next to the script, else built-in released defaults (`threshold = 12.79725170135498`, `offs = [-4..2]`, `whisper_model = mobiuslabsgmbh/faster-whisper-large-v3-turbo`, `encode_bs = 8`, `cooldown = 9`). Relative `"onnx"` in `deploy_config.json` resolves against the config directory.
- `--device cpu` is supported for functional checks, but prints a prominent warning: **CPU features (and non-`int8` features) are NOT bit-identical to CUDA `int8` `encode_bs=8` features**, so threshold `12.797...` is calibrated only for CUDA `int8` at `encode_bs=8`. `--encode-bs != 8` also prints a parity warning.

### 4. Python `hf_hub_download` usage
```python
from huggingface_hub import hf_hub_download
import subprocess, sys

repo_id = "sorekuk/hermes-wake-pl"
onnx_path = hf_hub_download(repo_id, "hermes_win_linear_dyn.onnx")
cfg_path = hf_hub_download(repo_id, "deploy_config.json")
script_path = hf_hub_download(repo_id, "score_wav.py")

subprocess.run([
    sys.executable, script_path,
    "--wav", "sample_16k.wav",
    "--onnx", onnx_path,
    "--config", cfg_path,
], check=True)
```

### 5. Speaker bridge integration (GitHub)
In the Hermes speaker bridge (`server/speaker_audio_server.py` and `server/whisper_win_kws_wake.py` in https://github.com/handmade0octopus/hermes-l05g), this model is enabled with:
- `HERMES_SPEAKER_KWS_BACKEND=whisper_win`
- `HERMES_SPEAKER_KWS_CONFIG=/path/to/deploy_config.json` (uses this repo's `deploy_config.json`, shown below)
- Optional overrides: `HERMES_SPEAKER_KWS_ONNX`, `HERMES_SPEAKER_KWS_THRESHOLD`, `HERMES_SPEAKER_KWS_WHISPER`, `HERMES_SPEAKER_KWS_OFFS` (comma-separated ints, e.g. `-4,-3,-2,-1,0,1,2`). The bridge defaults `encode_bs` to `8` (from `HERMES_SPEAKER_KWS_ENCODE_BS` or config `"encode_bs"`; warns if changed from `8`).

`deploy_config.json` in this repository:
```json
{
  "onnx": "hermes_win_linear_dyn.onnx",
  "threshold": 12.79725170135498,
  "offs": [-4, -3, -2, -1, 0, 1, 2],
  "whisper_model_path": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
  "score_type": "logit",
  "cooldown_frames": 9,
  "encode_bs": 8
}
```
Relative `"onnx"` paths in `deploy_config.json` are resolved **relative to the config file's directory**. Online cooldown in the bridge is `9` rows via the runtime's `cooldown_frames=9` default.

**ASR presets (`HERMES_SPEAKER_ASR_PRESET=improved_prompt`):** KWS scores never use `initial_prompt` (KWS calls `model.model.encode` on 2.0 s mels, never `transcribe`). `HERMES_SPEAKER_ASR_PRESET=improved_prompt` selects `beam_size=5, vad_filter=True` plus a generic Polish assistant `initial_prompt` for **final command transcription** (default ASR preset when unset is `bridge`; `initial_prompt` overridable via `HERMES_SPEAKER_ASR_PROMPT`). Fast sliding-window ASR preview during command capture uses `HERMES_SPEAKER_WAKE_ASR_PRESET` (default `bridge`: `beam_size=1`, `initial_prompt` hint `"Hermes"`).

See `docs/WAKE-WORDS.md` in https://github.com/handmade0octopus/hermes-l05g for all wake-word backends, latency breakdown, and tuning tips.

---

## Evaluation (honest, reproducible numbers)

Every table below is cross-checked against the sanitized JSONs and `.npy` score arrays in `eval/` and can be recomputed locally with:

```bash
python eval/recompute_metrics.py
```

Conventions unless noted:
- Scores are **raw ONNX logits** (`onnx_scores_*.npy`), one per `0.24 s` row, cooldown **`9` rows = `2.16 s`**, exact `event_count` semantics (`sc[i] >= T`, next event when `i - last_event_index >= 9`).
- Confidence intervals are **exact two-sided 95% Poisson (Garwood / Clopper-Pearson) intervals** on event count divided by hours.

### 1. Calibration set `calA` vs. separate near-miss stress `negval_nm`

**Calibration set `calA` (used ONLY to pick thresholds):**
- `negval_bg` (**1.000 h**, 15,000 rows): a 1 h negative background stream from our validation corpus (max logit on this stream = `11.79725170135498`).
- `fleurs_test_cont` (**2.10007 h** row-grid = `2.10006667 h`, 31,501 rows): continuous Polish negative speech from the **FLEURS `test` split** (`google/fleurs`, **CC BY 4.0**, transcripts matching Hermes-like patterns screened out; max logit on this stream = `8.392984`).
- **`calA` total duration = `3.10007 h`** (`3.1000666666666667 h` exact row-grid sum).

**`negval_nm` is a separate near-miss stress evaluation set — NEVER part of `calA` and never used for threshold selection.** It is **1.000 h** (15,000 rows, approximately **680 near-miss phrase utterances**) of phonetically similar non-wake Polish words/phrases (near-miss phrases resembling parts of "hermes" — e.g., *termos* "thermos", *herold* "herald", *termometr* "thermometer" — used purely as a stress-test negative stream). Max logit on `negval_nm` = **`17.0115`** (`17.011452`).

**Threshold derivation (`neg_threshold_exact`):** for target budget `b` false alarms per hour, `max_events = floor(b * hours + 1e-9)`. Candidate thresholds are unique score values across `negval_bg` and `fleurs_test_cont` plus `max_score + 1.0`. Binary search over sorted ascending candidates finds the **smallest candidate `T`** for which `event_count(negval_bg, T, 9) + event_count(fleurs_test_cont, T, 9) <= max_events`. For budgets `0.0`, `0.05`, and `0.1`, `max_events = 0`, so `T = max(calA) + 1.0 = 11.79725170135498 + 1.0 = 12.79725170135498` exactly.

#### Table 1a — Calibration set `calA` (3.10007 h — thresholds chosen here)

| `calA` FA/h budget row | `T_logit` (exact) | `negval_bg` events (rate/h) | `fleurs_test_cont` events (rate/h) | **`calA` total events (rate/h)** | `calA` exact 95% Poisson CI (/h) |
|---|---|---:|---:|---:|---|
| **`0.0` (also `0.05`, `0.1` — default / deployed)** | `12.79725170135498` | 0 (0.000) | 0 (0.000) | **0 (0.000 / h)** | **0.000 – 1.190** |
| `0.33` (also `0.5`) | `11.79725170135498` | 1 (1.000) | 0 (0.000) | 1 (`0.32257` ≈ 0.323 / h) | 0.008 – 1.797 |
| `1.0` | `10.738729476928711` | 3 (3.000) | 0 (0.000) | 3 (`0.96772` ≈ 0.968 / h) | 0.200 – 2.828 |

> **What "0 FA/h" on `calA` does and does not mean:** 0 events in `3.10007 h` has an exact two-sided 95% Poisson CI of **0.000 – 1.190 / h** — it **does NOT statistically prove** a rate below `0.1/h` or `0.5/h`. Demonstrating a one-sided 95% upper bound below `0.1 FA/h` with zero observed events requires about **`29.96 h`** (`-ln(0.05)/0.1`) of event-free negative audio (about **`36.89 h`** for the two-sided 95% CI).

#### Table 1b — Separate near-miss stress set `negval_nm` (1.000 h, ~680 near-miss phrases; NOT in `calA`)

| Evaluated at `T_logit` (`calA` budget source) | Near-miss events | Near-miss rate (/h) | Exact 95% Poisson CI (/h) | Max logit on `negval_nm` |
|---:|---:|---:|---:|---:|
| `12.79725170135498` (`0.0` budget / default) | **2** | **2.0 / h** | **0.24 – 7.22 / h** (exact `0.242–7.225`) | `17.0115` |
| `11.79725170135498` (`0.33`/`0.5` budget) | **5** | **5.0 / h** | 1.62 – 11.67 / h | `17.0115` |
| `10.738729476928711` (`1.0` budget) | **5** | **5.0 / h** | 1.62 – 11.67 / h | `17.0115` |

Near-miss phrases cause far more triggers (`2/h` at default, `5/h` at lower thresholds) than background and general read-speech negatives — a key limitation of calibrating thresholds on `calA` without near-miss phrases.

### 2. Frozen negative evaluation (`frozen_10h_win_kws_v1.json` — locked thresholds, passed verbatim)

Run **only after** model and thresholds were locked from `calA`; thresholds were passed verbatim and never tuned on the frozen corpus.

Composition (negative evaluation sets only):
- `fleurs_train`: **2,841 FLEURS `train` split** negative WAVs (`google/fleurs`, **CC BY 4.0**, Hermes-like transcripts rejected — distinct official split from `calA`'s `test` speech) concatenated with `0.2 s` silence into `~30 min` blocks → official clip-only duration **`9.17988 h`** (`9.17988333 h`).
- `audioset_frozen`: **348 frozen AudioSet clips** (`agkphysics/AudioSet` on HF; annotations **CC BY 4.0**; underlying audio from YouTube — used only internally for negative testing and **not redistributed**) → official clip-only duration **`0.95841 h`** (`0.95841408 h`). Max logit on this source = `10.8927` (below default threshold).
- **Total official duration: `10.13830 h`** (`10.13829741 h`).

*Duration convention:* official `events_per_h` divide by `hours_by_source` (sum of decoded clip durations excluding `0.2 s` inter-clip silence gaps, matching `frozen_10h_win_kws_v1.json`). The `.npy` arrays themselves span `10.31613 h` of row-grid time because they include the appended gaps and per-chunk row rounding (`9.33827 h` + `0.97787 h`; `event_count` computed per block and summed). Using array-row durations gives `2 / 10.31613 = 0.19387/h` at default threshold — **the `<0.1/h` gate verdict is identical either way**. Full reconciliation in [`eval/NOTES.md`](./eval/NOTES.md) §4.

#### Table 2 — Frozen negative corpus results (10.13830 h official duration)

| `T_logit` (`calA` budget source) | `fleurs_train` events (rate/h) | `audioset_frozen` events (rate/h) | **Total frozen events (rate/h)** | Total exact 95% Poisson CI (/h) | Project `<0.1/h` FA gate |
|---:|---:|---:|---:|---:|:---:|
| **`12.79725170135498` (`0.0` budget — default / deployed)** | **2 (`0.21787` / h)** | **0 (`0.0` / h)** | **2 (`0.19727` ≈ 0.197 / h)** | **0.024 – 0.713 / h** (exact `0.0239–0.7126`) | **FAIL** |
| `11.79725170135498` (`0.33`/`0.5` budget) | 4 (`0.43574` / h) | 0 (`0.0` / h) | 4 (`0.39454` / h) | 0.107 – 1.010 / h | **FAIL** |
| `10.738729476928711` (`1.0` budget) | 5 (`0.54467` / h) | 1 (`1.04339` / h) | 6 (`0.59182` / h) | 0.217 – 1.288 / h | **FAIL** |

Max frozen scores: `fleurs_train` = **`17.7822`** (`17.782183`), `audioset_frozen` = **`10.8927`** (`10.892718`). Both false events at default threshold occurred on FLEURS `train` read speech, none on AudioSet.

**The model fails the project's `<0.1 FA/h` gate on the frozen corpus.** At default threshold it averages **`0.197` false events/hour** — roughly **1 false wake every ~5.1 hours** on continuous negative-only audio — even though it had 0 events on `calA`. That is why production wraps KWS inside a session state machine with chimes and Whisper ASR confirmation rather than executing actions on raw KWS hits.

### 3. Recall / positive detection by subset

**Exact metric definition:** for each labelled utterance with annotated `end_s`, select probe rows whose label time `t_row = (3*r + 1) * 0.08` lies in **`[end_s - 0.75, end_s + 0.35]` s** (a 1.1 s hit window ending 0.35 s after annotated utterance end). An utterance is a hit iff **`max(sc[window]) >= T`**. This is a **per-utterance peak-score detection rate** (each labelled utterance evaluated independently; cooldown not applied across neighbouring utterances in these ratios). `synthetic_val_bg_ev_per_h` is the background event rate outside protected placement windows `[start_s - 0.3, end_s + 0.6]` on the synthetic validation stream (`unprotected_events` with cooldown 9 divided by unprotected row-grid hours).

*Reproducibility note:* recall ratios come from `results_win_kws.json` `tables` (computed on ONNX logits). Per-utterance timestamp annotation manifests are not published with `eval/`, so `recompute_metrics.py` cross-checks all event-rate tables from `.npy` arrays while recall ratios are preserved verbatim in the JSON (see Reproducibility below).

#### Table 3 — Positive detection recall at `calA` thresholds

| Evaluation subset (published JSON key / label) | `T = 12.797` (default) | `T = 11.797` | `T = 10.739` | Subset status (neutral description) |
|---|---:|---:|---:|---|
| **`val_real_a`** (JSON key `"s2"`, real-speech validation subset) | **19/20** | **19/20** | **20/20** | Inspected during earlier exploration/diagnostics — **not a pristine holdout** |
| **`speaker_b_val`** (real-speech validation subset B) | **4/5** | **4/5** | **4/5** | **Held-out validation subset** (`n = 5` — very small sample size) |
| **`speaker_b_train4_diag`** (diagnostic subset) | **4/4** | **4/4** | **4/4** | **Not held out** — diagnostic subset, not an independent holdout |
| **`speaker_c_diag`** (diagnostic subset) | **9/12** | **10/12** | **11/12** | **Not held out** — diagnostic subset, not an independent holdout |
| **`synthetic_val`** (synthetic-voice validation stream) | **960/1000** (96.0%) | **967/1000** (96.7%) | **978/1000** (97.8%) | Synthetic-voice validation stream (1,000 utterance placements). Unprotected background rate `synthetic_val_bg_ev_per_h`: **`0.0 / h`** at `12.797` and `11.797`, **`3.786 / h`** at `10.739` |

Threshold trade-off: dropping from `12.797` to `10.739` improves `val_real_a` (`s2`) from `19/20` to `20/20`, `speaker_c_diag` from `9/12` to `11/12`, and `synthetic_val` from `96.0%` to `97.8%`, but simultaneously raises frozen negatives from `0.20/h` to `0.59/h`, near-miss stress from `2.0/h` to `5.0/h`, and `synthetic_val_bg_ev_per_h` from `0.0/h` to `3.79/h`. `speaker_b_val` stays at `4/5` across all three thresholds.

### 4. Continuous speech limitation: mid-sentence "hermes" misses

"Hermes" spoken **embedded inside continuous fluent speech** produced logit peaks of **`8.36` and `12.14`** in project measurements — **both below `12.797` → missed by KWS at default threshold**.

This is an **intentional threshold trade-off** to avoid false wakes on similar-sounding words. Therefore the production bridge (`server/realtime_whisper_wake.py`) **does not rely on KWS alone to close commands**: KWS opens the voice session / command input, and a second-stage **Whisper ASR text endpoint detector** (`_session_endpoint_slice_locked`) cuts the command recording when Whisper transcribes a second spoken "hermes" preceded by command text (word timestamps aligned to 20 ms frames with `+0.12 s` margin, `1.2 s` guard after `armed_at`, and local RMS check to reject chime echo and silence hallucinations). See `docs/WAKE-WORDS.md` and `docs/ARCHITECTURE.md` in the GitHub repository.

### 5. Locked 30 s holdout (`holdout_eval_win_kws_v1_locked_final.json`)

Protocol:
- **30.0 s recorded two-channel session** (`125` probe rows per channel), drawn from **25 files protected by a SHA-256 lock** (`kws/holdout.py`) before training so no training, model selection, or threshold calibration could touch them.
- Evaluated **once** at the locked threshold `T = 12.79725170135498` after frozen confirmation; never used to re-tune.
- **Segment labels are Whisper ASR outputs, NOT human-verified transcripts:** metadata lists 20 ASR segments. **5 segments are labelled `"Hermes"` by ASR** at **`[1.55, 2.06]`, `[4.04, 4.60]`, `[8.31, 8.99]`, `[10.26, 11.09]`, `[12.70, 13.00]` s**. Other ASR content includes `"Wrocław"` (city-name near-miss phrases) at **`[0.00, 1.30]`, `[5.56, 6.73]`, `[12.16, 12.41]` s** and various speech/noise segments — several ASR texts are obvious Whisper silence hallucinations on quiet audio (e.g., `"Wszelkie prawa zastrzeżone"`).

Timestamps and two counting definitions (verified from code and `.npy` arrays):
- Row label time `tt[r] = (3*r + 1) * 0.08` s. JSON `event_intervals_row_t_s` uses interval start `= tt[idx] - 0.08 = 0.24*idx` and end `= tt[idx]`.
- **`event_count` / production online trigger rule** (cooldown from last **counted event**, matching `WhisperWinKwsWake` online): gives **5 events per channel**.
- **JSON interval envelopes** (`eval_holdout_win.py` display grouping) merge consecutive above-threshold rows whenever the gap from the **previous above-threshold row** is `< 9` rows, reporting one spanning envelope from first to last above-threshold tick. Because the three close utterances at `8.31–13.00` s have above-threshold rows separated by gaps `< 9` rows across quiet gaps, they fall inside **one merged envelope** in the JSON summary.

#### Table 4 — Locked 30 s holdout at `T = 12.79725170135498` (cooldown 2.16 s)

| Channel | Max logit | p99 logit | `event_count` events (production online rule) | Event tick-start times (s) — each inside an ASR "Hermes" segment | ASR "Hermes" segments with ≥1 above-threshold row | Reported JSON interval envelopes (3 clusters) | Above-threshold rows inside any ASR `"Wrocław"` segment |
|---|---:|---:|---:|---|---:|---|---:|
| `ch0` | `42.5238` | `29.2058` | **5** | `[1.68, 4.08, 8.40, 10.56, 12.72]` (label times `1.76, 4.16, 8.48, 10.64, 12.80` s) | **5/5** | 3: `[1.68, 2.0]`, `[4.08, 4.64]`, `[8.4, 13.28]` | **0** |
| `ch1` | `50.326` | `35.5571` | **5** | `[1.68, 4.08, 8.40, 10.56, 12.72]` (label times `1.76, 4.16, 8.48, 10.64, 12.80` s) | **5/5** | 3: `[1.68, 2.0]`, `[4.08, 4.64]`, `[8.4, 13.04]` | **0** |

- **Near-miss `"Wrocław"` verification:** **zero above-threshold rows and zero KWS events occur inside any of the three ASR-labelled `"Wrocław"` segments** on either channel. Maximum logits on label-time rows inside them:
  - `[0.00, 1.30]` s: `0.07` (ch0), `1.38` (ch1)
  - `[5.56, 6.73]` s: `3.04` (ch0), `2.69` (ch1)
  - `[12.16, 12.41]` s: `-2.33` (ch0), `-1.70` (ch1)
- **Explicit wall-clock envelope overlap caveat:** although no above-threshold row lies in `[12.16, 12.41]`, the **third merged envelope** (`[8.4, 13.28]` on ch0, `[8.4, 13.04]` on ch1) spans across `12.16–12.41` on a wall-clock basis because it bridges from above-threshold rows of the `10.26–11.09` s utterance to those of the `12.70–13.00` s utterance across quiet in-between audio. There were **no detections on `"Wrocław"` itself**.
- **Small-sample bound:** 0 events on a tiny non-target time span cannot bound hourly false-alarm rate — even for the entire **30 s** recording with 0 events, the exact two-sided 95% Poisson upper bound would be **`~443/h`** (`3.68888 / (30/3600) ≈ 442.7/h`).
- **Per-segment max logits** (label-time rows) on ch0 / ch1 for the five `"Hermes"` segments in order: `[16.91 / 24.08]`, `[42.52 / 50.33]`, `[28.60 / 31.44]`, `[22.86 / 30.54]`, `[25.60 / 21.55]` (above-threshold rows per segment: `2, 2, 3, 2, 1` on both channels).
- **Fundamental caveats:** this is **a single 30 s recording from one recorded session**, with **Whisper ASR labels that are not human-verified** and evaluation limited to a **small set of voices**. **It is not an independent multi-speaker benchmark.**

### Overall takeaway

`hermes-wake-pl` is a **useful personal/hobby (and MIT-licensed) wake-word candidate for a limited known set of voices when paired with a second-stage ASR confirmation/endpointing layer and bridge state-machine safeguards**. It is **not a certified `<0.1 FA/h` product**:
- `calA` (3.10 h background + FLEURS read speech): 0 events (`95% CI: 0.00–1.19/h`).
- Frozen negatives (10.14 h): **2 false events (`0.197/h`, 95% CI `0.024–0.713/h`, failing `<0.1/h`)** — about **1 false wake every ~5 hours** on negative-only audio.
- Near-miss stress `negval_nm` (1 h): **`2.0` events/h** (`95% CI 0.24–7.22/h`).
- Real-voice generalization to unseen speakers, children, accents, and microphones is unproven, and mid-sentence "hermes" is often missed at default threshold.

**Real-world false-alarm rate depends heavily on room acoustics, background TV/radio/conversation, microphone model and channel selection, distance, and threshold tuning.** Validate on recordings from your own environment.

---

## Data, training, and reproducibility notes

### Training data statement
The model was trained by the project author on a combination of **real and synthetic speech**. (No further training-data provenance breakdown is published.)

### Architecture and selection facts that are part of model structure
- Linear temporal head over frozen `faster-whisper-large-v3-turbo` `int8` encoder features (`B_k` 1,280-d vectors on 2.0 s windows every 0.24 s, offsets `[-4, -3, -2, -1, 0, 1, 2]`, 8,960 features).
- Linear ensemble folding is exact (`w_raw = w_n / sd`, `b_raw = b_n - sum(mu * w_n / sd)` per model, averaged over models) — exported directly as raw-logit ONNX `score` (no sigmoid).
- `offs` candidate geometry is `[-4, -3, -2, -1, 0, 1, 2]` (`"offs_selected": "mid7"` in `results_win_kws.json`), with `step_s = 0.24`, `win_ticks = 25`, `feat_f = [84, 88]`, `span_bins = 6`, `cooldown_frames = 9` recorded in `results_win_kws.json`.

### Reproducibility — what `eval/` contains
- `eval/results_win_kws.json` — model/geometry/evaluation metadata and `tables` at all 6 `calA` budget rows (keys `s2`, `speaker_b_val`, `speaker_b_train4_diag`, `speaker_c_diag`, `synthetic_val`, `synthetic_val_bg_ev_per_h`, `nm_stress_ev`, `nm_stress_per_h` and `T_logit_exact`, event counts/rates), plus `offs_selected` and legacy parity fields explained below. Training-run metadata fields `pos_kinds`, `fit_streams`, and `offs_selection` are omitted per publication policy; all retained values and evaluation numbers are untouched.
- `eval/frozen_10h_win_kws_v1.json` — frozen negative corpus report (`hours_by_source`, `total_hours`, `results_by_threshold` at the 3 locked thresholds, `score_type: "logit"`).
- `eval/holdout_eval_win_kws_v1_locked_final.json` — locked 30 s holdout report (`thresh`, `offs`, `channels` metrics and `event_intervals_row_t_s`, `locked_files_count: 25`, `segments_json_metadata` with Whisper ASR labels and timings).
- `eval/scores/` — **18 byte-identical copies** of the original 1-D `float32` raw logit score arrays (no audio), under neutral published filenames:
  - `scores_negval_bg.npy`, `scores_fleurs_test_cont.npy`, `scores_negval_nm.npy`, `scores_synthetic_val.npy`, `scores_val_real_a.npy`, `scores_speaker_b.npy`, `scores_speaker_c.npy` (NumPy folded `w, b` scores);
  - `onnx_scores_...` for the same 7 stream suffixes (ONNX logit scores used for `tables`);
  - `frozen_fleurs_train_scores.npy`, `frozen_audioset_scores.npy`;
  - `holdout_ch0_scores.npy`, `holdout_ch1_scores.npy`.
- `eval/NOTES.md` — complete provenance/sanitization documentation, exact list of renamed keys/files and omitted metadata fields, legacy parity-field explanations, frozen duration reconciliation, and holdout counting/overlap details.
- `eval/recompute_metrics.py` — numpy-only verification and table-reproduction script.

### Verify binary and recompute tables
```bash
sha256sum hermes_win_linear_dyn.onnx
# Expected: b05f921602d7916810744b6daf0e1cd58f44fd56175af6c415fd315ceb33e2f2  hermes_win_linear_dyn.onnx

# Recompute all threshold / event / false-alarm / Poisson CI / holdout / score-parity tables (numpy only):
python eval/recompute_metrics.py

# Optional: also verify ONNX graph interface and weights vs weights_folded.npz via onnxruntime:
python eval/recompute_metrics.py --onnx hermes_win_linear_dyn.onnx
```
`recompute_metrics.py` uses **only `numpy` and the Python standard library** by default (no GPU, `torch`, `faster-whisper`, or model download) and passes **79/79** cross-checks (**82/82** with `--onnx`).

**Legacy parity fields kept in `results_win_kws.json` (explained fully in `eval/NOTES.md`):**
- `fold_parity_max_abs` (`35.20003128051758`) reflects a historical verification-line bug that called the model on **un-normalized** raw features `X` instead of `(X - mu)/sd`, not a folding error. Verified on shipped files: `weights_folded.npz` `w` and `b` match ONNX `lin.weight` and `lin.bias` with **`0.0`** difference, and ONNX matches `X @ w + b` to **`3.05e-5`** on 512 random vectors.
- `onnx_parity_max_abs` (`1.0`) is stale metadata from an intermediate **sigmoid** (`prob`) export step before re-export to raw logits (`score`). Actual ONNX-vs-NumPy logit score parity across the 7 streams / **77,356 rows** (`scores_*.npy` vs `onnx_scores_*.npy`) has max abs diff **`2.670288e-05`** (`2.6702880859375e-05`), pure float32 matmul rounding.
- Public `kws/whisper_win_kws.py` fixes the fold-parity check to use normalized scoring and asserts `< 1e-3`, and `kws/export_win_onnx.py` exports raw logits directly with `< 1e-4` parity assertion. `kws/verify_model.py` verifies SHA-256, shapes, linearity, and weights of a downloaded model directory.

**What cannot be recomputed from published `.npy` files alone:**
- Per-utterance recall ratios (`19/20`, `4/5`, `4/4`, `9/12`, `960/1000`) additionally require per-utterance `end_s` annotation lists for the evaluation streams; those exact ratios are recorded verbatim in `eval/results_win_kws.json` and the metric formula is documented above (and implemented in `kws/whisper_win_kws.py`). The underlying 1-D score arrays are published so you can inspect peaks and score distributions directly.
- Retraining produces a new model on your own real and synthetic speech clips using the MIT-licensed pipeline in GitHub `kws/`.

---

## Limitations, privacy, and ethical notes

- **Voice data statement:** the model was trained by the project author on a combination of real and synthetic speech. The model itself is a single linear binary head for the acoustic pattern of "hermes" — **it does not identify, classify, or verify speakers**, and cannot tell *who* said the word. Do not use it (or attempt to build identity-matching extensions on it) to target, track, or impersonate individuals.
- **Respect local audio-recording laws and permissions:** local server-side processing keeps microphone audio off third-party cloud APIs during inference, but operators are responsible for informing people in range of microphones that audio processing is active and for complying with applicable recording and privacy laws.
- **Not voice authentication:** similar-sounding words, TV speakers, guests, or synthetic speech can trigger it. Never rely on it to authorize identity-sensitive or safety-critical actions without confirmation.
- **Limited voice and acoustic coverage:** evaluation covered a limited set of voices; generalization to unseen speakers, children, different accents, microphones and room acoustics is not guaranteed. Several reported real-voice rows are small or non-holdout diagnostic subsets (`s2`/`val_real_a` inspected during exploration; `speaker_b_val` has only `n = 5`; `speaker_b_train4_diag` and `speaker_c_diag` are not held out), and holdout is one 30 s ASR-labelled recording. Always evaluate on your target voices and rooms before relying on it.
- **False alarms and misses in real environments:** frozen negative rate at default threshold is `0.197/h` (`95% CI 0.024–0.713/h`) and near-miss stress rate is `2.0/h`. Real environments with TV dialogue, music, or conversation can produce higher false-wake rates depending on room acoustics, mic channel (`HERMES_MIC_CHANNEL`), speech RMS settings (`HERMES_SPEAKER_SPEECH_RMS`), and threshold. Mid-sentence "hermes" in fluent speech is often missed at default threshold (`8.36` and `12.14` peaks vs `12.797`) — the bridge pairs KWS with Whisper ASR text confirmation/endpointing for this reason.
- **Raw logit outputs are not calibrated probabilities:** a score of `30` does not mean twice the confidence of `15`; decisions depend only on your calibrated threshold `T` and cooldown policy. Changing `encode_bs` from `8` or running on non-calibrated device/precision features shifts scores and invalidates calibrated thresholds.
