# Wake-word configuration on the Hermes speaker bridge

This guide explains how to choose, install, and tune the wake-word backend of the Hermes speaker bridge running on your GPU server (for the Xiaomi L05G speaker, which acts as a thin audio client streaming 16 kHz PCM to the server). For full server environment variables and service setup see [docs/SERVER.md](SERVER.md); for the session/chime state machine see [docs/ARCHITECTURE.md](ARCHITECTURE.md).

## Backend overview

Selected by `HERMES_SPEAKER_KWS_BACKEND` (set in a systemd drop-in for `hermes-speaker-audio.service` or in the environment launching `server/speaker_audio_server.py`):

| Backend selector | Wake phrase & engine | Where it runs | Model / data needed | License | Default threshold & gating |
|---|---|---|---|---|---|
| `whisper_win` | Polish **"hermes"** — **this project's WhisperWinKWS** (linear temporal probe on `large-v3-turbo` encoder) | Encoder on **CUDA GPU** (`int8`), 36 KB linear head on CPU (`onnxruntime`) | `hermes_win_linear_dyn.onnx` + `deploy_config.json` from our Hugging Face model repo | Model weights **MIT**; code **MIT** | Raw logit **`12.79725170135498`** (from `deploy_config.json`), cooldown 9 rows (2.16 s) |
| `pyopen_wakeword` | English **"hey hermes"** — Nous Research `hey_hermes.tflite` via `pyopen-wakeword` | **CPU only** (no GPU VRAM) | Bundled `server/models/hey_hermes.tflite` (or `HERMES_SPEAKER_TFLITE_MODEL`) | Model **MIT** (Nous Research); `pyopen-wakeword` Apache-2.0 | Score threshold **`0.6`** (0–1 scale) + **`3`** consecutive over-threshold frames |
| unset / empty / `none` (and `HERMES_SPEAKER_RAVEN_GATE` not `1`) | **ASR-only wake** — Whisper transcribes sliding windows and matches wake words in text | GPU (or CPU) ASR `transcribe` | None beyond the Whisper ASR model already loaded | Whisper / `faster-whisper` MIT | Text matching via `HERMES_SPEAKER_WAKE_LANGUAGE` (`pl` default, `en` option) on 2.5 s sliding windows |
| `raven` (legacy) or `HERMES_SPEAKER_RAVEN_GATE=1` | **Legacy Raven** MFCC/DTW template matching | **CPU** | Your **own recorded templates** (not shipped) + `rhasspy-wake-raven` | Per package license; your templates are your data | Raven probability threshold `HERMES_SPEAKER_RAVEN_THRESHOLD` (default `0.5`) |

**Which one should you pick?**
- For **Polish "hermes"** with a CUDA GPU on the server: use `whisper_win` (the Polish KWS backend running in production in this project). Pair it with the built-in Whisper ASR confirmation/endpointing — never treat raw KWS hits as verified commands.
- For **English "hey hermes" without using extra GPU VRAM**: use `pyopen_wakeword`. It runs entirely on CPU and needs no KWS downloads beyond the bundled `.tflite`.
- For **quick testing without configuring a KWS model**: leave `HERMES_SPEAKER_KWS_BACKEND` unset (`ASR-only` wake), understanding its trade-offs (continuous ASR cost and higher text-similarity false wakes).

---

## 1. Polish "hermes" — WhisperWinKWS (`whisper_win`, this project's model)

The project's own model (trained by the project author): a 3-seed linear ensemble folded into a single linear head on frozen `mobiuslabsgmbh/faster-whisper-large-v3-turbo` encoder embeddings, exported as a 36,245-byte raw-logit ONNX model.

- **Training data statement:** the model was trained by the project author on a combination of **real and synthetic speech**.
- **Model license: MIT.** The Polish wake-word model weights and Hugging Face model repository are released under MIT (see `LICENSE` on the model page and the root MIT `LICENSE` in this repository). Code in this repository is MIT as well.
- **Hugging Face model repository (model card, full benchmark tables, weights):** https://huggingface.co/sorekuk/hermes-wake-pl
- **Training and evaluation pipeline in this repo:** [`../kws/`](../kws/README.md)
- **Production runtime wrapper:** `../server/whisper_win_kws_wake.py` (`WhisperWinKwsWake`)

### Step 1 — Install dependencies on the server
In the server Python environment you need `faster-whisper`, `onnxruntime`, `numpy`, plus CUDA libraries compatible with CTranslate2 `int8` (cuBLAS and cuDNN — see https://github.com/SYSTRAN/faster-whisper#installation):

```bash
/path/to/server/venv/bin/pip install faster-whisper onnxruntime numpy
```
Ensure `LD_LIBRARY_PATH` (or installed wheel paths) exposes cuBLAS/cuDNN to your Python process when the service runs (see [docs/SERVER.md](SERVER.md)).

### Step 2 — Download the model locally on the GPU server
Download from Hugging Face into a local directory on the server (avoid running model files from a network share):

```bash
MODEL_DIR="$HOME/.local/share/hermes-l05g/kws"
mkdir -p "$MODEL_DIR"

hf download sorekuk/hermes-wake-pl \
  hermes_win_linear_dyn.onnx deploy_config.json \
  --local-dir "$MODEL_DIR"
```
Optional integrity check (verifies SHA-256 `b05f921602d7916810744b6daf0e1cd58f44fd56175af6c415fd315ceb33e2f2`, input/output names, linearity, and weights parity):
```bash
python kws/verify_model.py --model-dir "$MODEL_DIR"
```

`deploy_config.json` from Hugging Face contains:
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
Relative `"onnx"` in `deploy_config.json` is resolved **against the directory containing `deploy_config.json`**, so keep `deploy_config.json` and `hermes_win_linear_dyn.onnx` in the same directory (or override with `HERMES_SPEAKER_KWS_ONNX`).

### Step 3 — Configure environment variables
Set in your systemd drop-in (for `hermes-speaker-audio.service`) or service launcher:

| Variable | Required / default | Meaning |
|---|---|---|
| `HERMES_SPEAKER_KWS_BACKEND` | Set to **`whisper_win`** | Enables `WhisperWinKwsWake` instead of other KWS backends |
| `HERMES_SPEAKER_KWS_CONFIG` | Path to `deploy_config.json` (strongly recommended; optional only if both `HERMES_SPEAKER_KWS_ONNX` and `HERMES_SPEAKER_KWS_THRESHOLD` are set) | JSON file with `onnx`, `threshold`, `offs`, `whisper_model_path`, `score_type`, `cooldown_frames`, `encode_bs`. Bridge raises an error at startup if `onnx` or `threshold` is found neither in config nor in env |
| `HERMES_SPEAKER_KWS_ONNX` | Optional override (else config `"onnx"`) | Path to `.onnx` file; overrides config `"onnx"`. Relative paths in config resolve against the config file's directory |
| `HERMES_SPEAKER_KWS_THRESHOLD` | Optional override (else config `threshold` = `12.79725170135498`) | Raw logit threshold (float). Higher = stricter (fewer false wakes, more misses); lower = more sensitive. Raw logit scale — **not** 0–1 |
| `HERMES_SPEAKER_KWS_WHISPER` | Optional override (default: config `whisper_model_path` or `mobiuslabsgmbh/faster-whisper-large-v3-turbo`) | Local directory path or Hugging Face repo id passed to `faster_whisper.WhisperModel` for the KWS encoder |
| `HERMES_SPEAKER_KWS_OFFS` | Optional override (default: config `offs` or `-4,-3,-2,-1,0,1,2`) | Comma-separated integer temporal offsets (e.g. `HERMES_SPEAKER_KWS_OFFS=-4,-3,-2,-1,0,1,2`). Changing offsets without retraining produces meaningless features |
| `HERMES_SPEAKER_KWS_ENCODE_BS` | Optional override (default: config `encode_bs` or **`8`**) | Encoder batch size. Bridge prints a warning if not `8` — **keep `8`** |
| `HERMES_SPEAKER_KWS_DEVICE` / `HERMES_SPEAKER_KWS_COMPUTE` | Default **`cuda`** / **`int8`** | Encoder device and CTranslate2 compute type for KWS. Changing away from `cuda` + `int8` changes encoder features and invalidates calibrated threshold parity |
| `HERMES_SPEAKER_WAKE_LANGUAGE` | Default **`pl`** | For Polish `whisper_win` leave it `pl` (or omit): `pl` matches `hermes`, `hermesie`, `hermez` in Whisper ASR text handling |

Example systemd drop-in:
```ini
[Service]
Environment=HERMES_SPEAKER_KWS_BACKEND=whisper_win
Environment=HERMES_SPEAKER_KWS_CONFIG=/opt/hermes-l05g/kws/deploy_config.json
Environment=HERMES_SPEAKER_ASR_PRESET=improved_prompt
Environment=HERMES_MIC_CHANNEL=0
```
Restart the service only when you intend to interrupt audio (see [docs/SERVER.md](SERVER.md)).

### `encode_bs = 8` — mandatory for threshold parity
CTranslate2 `int8` uses different GEMM kernels depending on batch size:
- Encoding single windows (`B=1`) differs from batch `B=8` (cosine similarity ~0.97–0.996, max feature difference ~0.9).
- Aligned groups of 8 windows (`k0 % 8 == 0`) encoded with `encode_bs=8` are **bit-identical** to offline `bs=8` encoding (`max abs diff = 0.0`).

The bridge uses `encode_bs=8` by default (`deploy_config.json` `"encode_bs": 8`, overridable via `HERMES_SPEAKER_KWS_ENCODE_BS`) and warns if `encode_bs != 8`. `score_wav.py` likewise defaults to `encode_bs=8`. **Keep `encode_bs=8`** — changing it invalidates `12.79725170135498` and all published threshold tables.

Cooldown note: online `WhisperWinKwsWake` cooldown is **`cooldown_frames=9` rows (`2.16 s`)** — the constructor default used by the bridge. The `"cooldown_frames": 9` field in `deploy_config.json` is read by `kws/score_wav.py` and other offline tools; the bridge runtime uses its constructor default `9` (and `score_type` `"logit"` matches the raw-logit head).

### Feature frontend details (for advanced users)
- Audio input: 16 kHz mono float32 (`int16 / 32768.0`); 80 ms ticks (1,280 samples); row step 0.24 s (3 ticks = 3,840 samples).
- Row `r` uses tick `j = 3*r` and 2.0 s window `[(j - 21)*1280, (j + 4)*1280)` (zero-padded at stream start; 0.24 s right context after tick `j`), log-mel `(128, 200)` via `feature_extractor(seg, padding=0)` (never `transcribe`), encoder `model.model.encode` → `(100, 1280)`, `B_r = mean(out[84:88], axis=0)`.
- Probe input is `B` at `offs` `[-4, -3, -2, -1, 0, 1, 2]` (`7 × 1280 = 8,960` features) → ONNX `score` **raw logit** (no sigmoid — thresholds near 11–13 sit in float32 sigmoid saturation).
- Trigger rule: raw logit `>= threshold` with cooldown `9` rows (`2.16 s`), counting a new event only when `row - last_event_row >= 9` (`last_event_row` updates only on a triggered event — exact `event_count` semantics).
- Uses a **dedicated `WhisperModel` instance** separate from ASR `transcribe` models so KWS encoding never blocks or corrupts command transcription.

### VRAM, GPU load, and expected latency
Measured on an NVIDIA **GTX 1050 Ti (4 GB, 75 W)**:
- **Extra VRAM for KWS:** ~**0.9–1.0 GiB** for its dedicated `large-v3-turbo` int8 `WhisperModel` (~**1.7–2.1 GiB** total together with ASR `large-v3-turbo` — fits in 4 GB).
- **GPU compute load:** ~**0.30 s compute per group of 8 windows** encoded every **1.92 s** of new audio (~**16% GPU utilization**).
- **`async_feed=True` keeps PCM receive non-blocking:** `WhisperWinKwsWake` runs with `async_feed=True` in the bridge. Each `feed(pcm)` slices PCM into ≤8,192-byte pieces (4,096 samples = 0.256 s), enqueues them onto a bounded worker queue, and drains ready hits — taking **< 1 ms** per push in the socket reader thread (if the worker falls behind, the queue drops the oldest piece to stay real-time instead of blocking audio reception).

#### Exact wake-detection latency on the scoring grid
Latency is more than "0.24 s row step": account for the **0.24 s right context inside each window**, **`max_off = 2` lookahead of `B` vectors**, and **group-of-8 aligned batching**:

1. Row `r` uses tick `j = 3*r` (tick audio `[0.24*r, 0.24*r + 0.08)` s) and its `2.0 s` window ends at `t_own_win_end(r) = (3*r + 4) * 0.08 = 0.24*r + 0.32` s.
2. Scoring row `r` requires `B` up to index `r + max_off = r + 2`, which belongs to an aligned group `k0 = 8*floor((r+2)/8)` … `k_end` where `k_end = 8 * floor((r + 2) / 8) + 7`.
3. Group `[k0 .. k0+7]` is encoded once `_received >= (3*k_end + 4) * 1280` samples have arrived — at audio timestamp `t_ready_audio(r) = (3*k_end + 4) * 0.08` s.
4. **Extra waiting beyond row `r`'s own window completion:**
   `t_ready_audio(r) - t_own_win_end(r) = 3 * (k_end - r) * 0.08`.
   For `max_off = 2` and `encode_bs = 8`, `k_end - r` cycles through **`9, 8, 7, 6, 5, 4, 3, 2`**, giving:
   - **Minimum extra wait beyond own window end:** `0.48 s` (`r = k0 + 5`);
   - **Maximum extra wait beyond own window end:** `2.16 s` (`r = k0 - 2`, first row whose lookahead enters a brand-new group);
   - **Mean extra wait beyond own window end:** **`1.32 s`** (`3 × 5.5 × 0.08`, mean of `0.48, 0.72, ..., 2.16` s).
5. Measured from **the end of row `r`'s own 80 ms tick `j = 3*r`** (`t_tick_end = (3*r + 1)*0.08 = 0.24*r + 0.08` s) to audio-readiness of its scoring group: **min `0.72 s`, max `2.40 s`, mean `1.56 s`**, plus the encoder group's compute time (~**`0.30 s`** per group of 8 on GTX 1050 Ti). The 0.24 s right context of row `r`'s own window is already included in `(3r+4) - (3r+1) = 3` ticks = 0.24 s.

Worked examples (exact from `(3*(k0+7)+4)*1280` and `max_off = 2`):

| Row `r` | Needed `B` indices (`max(0, r+off)` for `off ∈ -4..2`) | Group `k0..k0+7` ready at received samples | `t_ready_audio` | Row's own window end | Extra beyond own window end | Extra after tick `j` end |
|---:|---|---:|---:|---:|---:|---:|
| `0` | `0, 0, 0, 0, 0, 1, 2` | `32,000` | `2.00 s` | `0.32 s` | `1.68 s` | `1.92 s` |
| `5` | `1, 2, 3, 4, 5, 6, 7` | `32,000` (same group `0..7`) | `2.00 s` | `1.52 s` | **`0.48 s`** (min) | `0.72 s` |
| `6` | `2, 3, 4, 5, 6, 7, 8` | `62,720` (next group `8..15`) | `3.92 s` | `1.76 s` | **`2.16 s`** (max) | `2.40 s` |

**Practical interpretation:** an isolated spoken "hermes" spans several rows and `offs` reaches back `-4` rows (`0.96 s` lookback of `B` vectors), so the first above-threshold row may sit near the strongest syllable and its group may already be ready or nearly ready. Still, budget on the order of **~1–2.5 s** from word pronunciation to a KWS trigger on this batched server architecture, rather than assuming flat 0.24 s reaction.

### Ring buffer and state hygiene
- KWS ring buffer holds **16 s** of PCM (`256,000` samples) — oldest window of an 8-window group (start `3.68 s` before encode) is never overwritten before encoding.
- `reset()` clears only cooldown lockout (keeps acoustic context). `flush()` performs a hard reset on playback/session transitions — drops queued PCM, pending hits, ring audio, and `B` history so **audio from before a chime or TTS response is never stitched with post-playback audio** (prevents assistant TTS mentioning "hermes" from re-triggering on leftover audio).

### Role of `HERMES_SPEAKER_ASR_PRESET=improved_prompt` and wake ASR preset
KWS scores are **completely independent of ASR prompts** — KWS calls `model.model.encode` on raw 2.0 s mels, never `transcribe`.

Where ASR presets matter is after wake:
- **`HERMES_SPEAKER_ASR_PRESET=improved_prompt`** selects `beam_size=5`, `vad_filter=True`, `condition_on_previous_text=False` (`no_speech_threshold=0.6`, `hallucination_silence_threshold=1.5`) plus a generic assistant `initial_prompt` for **final command transcription** (default preset when unset is `bridge`: `beam_size=1`, `vad_filter=False`). The default `initial_prompt` is clean and generic (no personal names or room lists), overridable via **`HERMES_SPEAKER_ASR_PROMPT`** (or `HERMES_SPEAKER_ASR_LANGUAGE` if overriding ASR language).
- Fast sliding-window ASR preview during `ARMED` uses **`HERMES_SPEAKER_WAKE_ASR_PRESET`** (default **`bridge`**: `beam_size=1`, `vad_filter=False`, wake prompt hint `"Hermes"`). Keep `bridge` for windows and `improved_prompt` for final transcription on a 4 GB GPU.

### Session and endpointing flow (why KWS alone doesn't cut commands)
With `whisper_win` enabled in the bridge (`RealtimeWhisperWake` — see [docs/ARCHITECTURE.md](ARCHITECTURE.md)):
1. **First wake from `IDLE`** opens a voice session (`HERMES_SPEAKER_SESSION_SECONDS`, default **`600` s = 10 min**) with LED/chime feedback — nothing sent to the agent yet.
2. **A subsequent wake in session (or `FOLLOWUP`)** opens **`ARMED`** command capture (chime `CHIME1`, red LED). Speak your command after the chime.
3. **While `ARMED`:**
   - KWS listens at the unchanged `12.79725170135498` threshold with a **1.5 s guard after entering `ARMED`** before KWS endpoint hits are accepted (gating chime echo right after entry).
   - **Measured limitation:** "hermes" embedded in fluent continuous speech produced logit peaks of **`8.36` and `12.14`**, both **below `12.797` → missed by KWS**. Keeping threshold high is intentional to avoid false wakes.
   - Therefore the bridge also uses **Whisper text endpointing** (`_session_endpoint_slice_locked`): when Whisper transcribes a wake word **preceded by command content**, it cuts the recording right after that word using `word_timestamps=True` aligned to 20 ms frames with `+0.12 s` margin, a `1.2 s` minimum guard since `armed_at`, and a local RMS check to reject chime echo and silence hallucinations.
   - Commands also end on **acoustic silence** (`HERMES_SPEAKER_END_OF_SPEECH_SECONDS`, default **`4` s**, timed from acoustic speech RMS and waiting for in-flight speech-tail ASR) or at `HERMES_SPEAKER_MAX_COMMAND_SECONDS` (default **`60` s**).
4. **Final command text is never cut at an internal wake word:** `clean_command_text` strips only a standalone wake word at the very start or very end.

---

## 2. English "Hey Hermes" — `hey_hermes.tflite` via `pyopen-wakeword` (`pyopen_wakeword`)

This is **Nous Research's** ready-made English wake-word model — **not our model and not trained by us**:
- **Source:** `NousResearch/hermes-agent` repository, `speech/wake_word/wakewords/hey_hermes.tflite` — https://github.com/NousResearch/hermes-agent
- **License:** **MIT** (model); see bundled `server/models/LICENSE-hermes-agent.txt`. Per its upstream README it was trained with the **openWakeWord** training pipeline (`https://github.com/dscripka/openWakeWord`, **Apache-2.0**). Bundled with attribution at `server/models/hey_hermes.tflite` (also credited in [THIRD_PARTY.md](../THIRD_PARTY.md) and the root [README.md](../README.md)).
- **File facts:** label `hey_hermes`, **206,764 bytes** (~206 KB), SHA-256 `744fdd81fedc28ff1b9268baee20876cdf9bf1bc6f06bc2ed5c9cbebc1a44b1d` (verified against the bundled file).

### Runtime characteristics
- Runs on **CPU only** via **`pyopen-wakeword`** (Apache-2.0, rhasspy's fork of openWakeWord) — **zero GPU VRAM**, no CUDA/cuDNN setup needed for KWS.
- Wheel bundles the shared mel-spectrogram and speech-embedding models — **nothing extra downloads at runtime**.
- Install into server Python environment:
  ```bash
  /path/to/server/venv/bin/pip install pyopen-wakeword
  ```
- Streaming scoring (exact behavior from `server/pyopen_kws_wake.py`): PCM is consumed in **80 ms frames (`1280` samples)** through `OpenWakeWordFeatures.process_streaming` → `OpenWakeWord.process_streaming`, yielding scores on a **0–1 scale**. An 80 ms frame counts as **over threshold** if at least one score produced during it is `>= threshold`. `_streak` increments on over-threshold frames and resets to `0` on a non-over-threshold frame; when `_streak >= confirmation_frames` (default `3`), a hit is emitted and `_streak` resets to `0`. Streak resets on firing (no separate 2.16 s cooldown timer — after a hit, another needs `confirmation_frames` fresh consecutive over-threshold frames, at least `0.24 s` of consecutive over-threshold frames at default `3`). `reset()` clears only streak; `flush()` clears streak, pending PCM, and feature/model rolling buffers on session/playback transitions.

### Environment variables for `pyopen_wakeword`

| Variable | Default for this backend | Meaning |
|---|---|---|
| `HERMES_SPEAKER_KWS_BACKEND` | Set to **`pyopen_wakeword`** | Selects `pyopen-wakeword` backend (`server/pyopen_kws_wake.py`) |
| `HERMES_SPEAKER_TFLITE_MODEL` | Bundled `server/models/hey_hermes.tflite` | Path to a `.tflite` model. When **unset** or set to `hey_hermes` (also `bundled` / `default`, case-insensitive), defaults to bundled `server/models/hey_hermes.tflite`. Use another `.tflite` only if compatible with the openWakeWord pipeline |
| `HERMES_SPEAKER_KWS_THRESHOLD` | **`0.6`** | Score threshold on **0–1** scale (**higher = stricter**; must be in `[0.0, 1.0]` or `ValueError`). **Different scale/default from `whisper_win`!** Never set `12.797...` here |
| `HERMES_SPEAKER_KWS_CONFIRM_FRAMES` | **`3`** | Integer ≥ 1: consecutive **over-threshold 80 ms frames** required before a wake event fires. `1` fires on first over-threshold frame |
| `HERMES_SPEAKER_WAKE_LANGUAGE` | Default `pl` — **set to `en` for English** | Sets wake language **`en`** (and ASR language **`en`** unless `HERMES_SPEAKER_ASR_LANGUAGE` overrides it), English wake regex for `"hey hermes"` / `"hermes"`, and default English ASR prompt |

Backend selector aliases: canonical is `pyopen_wakeword`; bridge also accepts `pyopen-wakeword`, `tflite`, and `hey_hermes`. For Polish KWS use `whisper_win`.

Example configuration:
```ini
[Service]
Environment=HERMES_SPEAKER_KWS_BACKEND=pyopen_wakeword
Environment=HERMES_SPEAKER_WAKE_LANGUAGE=en
Environment=HERMES_SPEAKER_KWS_THRESHOLD=0.6
Environment=HERMES_SPEAKER_KWS_CONFIRM_FRAMES=3
# Optional explicit model path (omit or use 'hey_hermes' for bundled model):
# Environment=HERMES_SPEAKER_TFLITE_MODEL=/opt/hermes-l05g/models/hey_hermes.tflite
```

**Language note:** `HERMES_SPEAKER_WAKE_LANGUAGE=en` switches wake word set/regex, default ASR language, and default `initial_prompt` to English. Exact wake regex for `en` (`wake_regexes`): `\b(?:(?:hey|hei)[\s,.:-]+)?(?:hermes)\b` (case-insensitive — matches `"hermes"`, `"hey hermes"`, `"hei hermes"`). Speak commands in **English**. (`HERMES_SPEAKER_ASR_LANGUAGE` can override ASR language separately; `HERMES_SPEAKER_WAKE_WORDS` overrides the comma-separated wake-word list.) Do not set `en` for Polish `whisper_win` unless speaking English — with `en` the Polish forms `hermesie`, `hermez` are not in the default English set.

### Comparison with our Polish model
- `hey_hermes.tflite` is tiny (~206 KB) and runs on CPU — good when GPU is busy or you prefer a two-word English cue ("hey hermes"). Both `hey_hermes.tflite` (MIT by Nous Research) and our `hermes-wake-pl` (MIT) use permissive MIT licensing, but their engines and target phrases differ.
- `hey_hermes.tflite` looks for the two-word phrase "hey hermes"; our model targets Polish "hermes" on Whisper `large-v3-turbo` embeddings and needs a CUDA GPU for the KWS encoder. We did **not** run a head-to-head multi-voice benchmark of `hey_hermes.tflite` on Polish audio, so no comparative recall/FA numbers are claimed for `hey_hermes.tflite` here.

---

## 3. ASR-only wake (`HERMES_SPEAKER_KWS_BACKEND` unset / `none`) and legacy Raven

### 3a. ASR-only wake — no separate KWS model
Enable by leaving **`HERMES_SPEAKER_KWS_BACKEND` unset, empty, `none`, or `off`**, and `HERMES_SPEAKER_RAVEN_GATE` not `1` (`raven=None` passed to `RealtimeWhisperWake`).

How it works (verified against `server/realtime_whisper_wake.py`):
- Without a KWS engine, the ASR worker transcribes **2.5 s sliding windows** in `IDLE` and `SESSION` (`4.0 s` windows in `ARMED`/`FOLLOWUP`), plus text endpointing in `ARMED`.
- **Language-specific wake words and regexes** (`wake_regexes`, case-insensitive, word boundaries):
  - **`HERMES_SPEAKER_WAKE_LANGUAGE=pl` (default):** wake words **`hermes`, `hermesie`, `hermez`** — regex equivalent to `\b(?:hermes|hermesie|hermez)\b`.
  - **`HERMES_SPEAKER_WAKE_LANGUAGE=en`:** wake word `hermes` with optional `hey`/`hei` prefix — regex `\b(?:(?:hey|hei)[\s,.:-]+)?(?:hermes)\b` (matches `"hermes"`, `"hey hermes"`, `"hei hermes"`), used for text extraction/endpoint matching.
- **`IDLE` short-wake acceptance in ASR-only mode:** `IDLE` wake is accepted (`short_wake`) when tokenized window text is either:
  - **1 word** in `wake_words`, or
  - **2 words** `<short filler> <wake word>` where filler is in `wake_fillers` (`tu`, `to`, `a`, `no` for `pl`; **`hey`, `hei`, `hi` for `en`** — so `"hey hermes"` matches as `["hey", "hermes"]`).
  Custom wake words via **`HERMES_SPEAKER_WAKE_WORDS`** (comma-separated list, overrides default set in `wake_pattern`).
- Once accepted in `IDLE`, bridge enters `ARMED` command capture (`20 s` initial deadline extended by speech, with silence timeout and chimes — see [docs/ARCHITECTURE.md](ARCHITECTURE.md)). Without a KWS engine, transitions rely on ASR text handling rather than KWS hits — for a full KWS-driven two-stage session flow, use `whisper_win` or `pyopen_wakeword`.

Trade-offs:
- **Zero extra KWS VRAM and no extra model files** (reuses Whisper model).
- **Continuous ASR load:** Whisper `transcribe` runs repeatedly on 2.5 s windows even in silence — higher continuous GPU load than a small KWS front-end.
- **Higher text-similarity false wakes:** any word transcribed as "hermes" (or `hermesie`/`hermez` in `pl`) can match — including mishearings and Whisper silence hallucinations. Default `HERMES_SPEAKER_WAKE_ASR_PRESET=bridge` uses wake prompt hint `"Hermes"` which can bias spelling; `beam1_vad` avoids the prompt with VAD on at some speed cost, but text-similarity false wakes remain inherent to ASR-only wake.

### 3b. Legacy Raven template matching (`raven` / `HERMES_SPEAKER_RAVEN_GATE=1`)
Optional legacy template backend:
- Enable with **`HERMES_SPEAKER_KWS_BACKEND=raven`** or legacy **`HERMES_SPEAKER_RAVEN_GATE=1`**.
- Requires **`rhasspy-wake-raven`** (module `rhasspywake_raven` — `pip install rhasspy-wake-raven` in server venv) and wraps `Raven` from `../server/raven_wake.py` (MFCC + DTW template matching with VAD, probability threshold `HERMES_SPEAKER_RAVEN_THRESHOLD` default `0.5`, minimum matches `1`).
- **Record your own templates** (personal voice recordings, **never shipped**):
  - Template dir via `HERMES_SPEAKER_WAKE_TEMPLATES` (default `<state_dir>/wake-templates` — `state_dir()` is `$HERMES_SPEAKER_STATE_DIR` if set, else `$XDG_DATA_HOME/hermes-l05g`, else `~/.local/share/hermes-l05g`).
  - On the L05G speaker, `../speaker/record-wake-samples.sh <speaker-label> <count>` records individual takes (pass e.g. `10`–`15` per target speaker). Convert recorded stereo takes to **16 kHz mono 16-bit PCM WAVs** extracting one mic channel cleanly (PDM channels not phase-aligned — e.g. `ffmpeg -i in.wav -af "pan=mono|c0=c0" -ar 16000 -c:a pcm_s16le template_01.wav`) into `HERMES_SPEAKER_WAKE_TEMPLATES`.
- Trade-offs (see [KWS-RESEARCH.md](KWS-RESEARCH.md)):
  - Light CPU cost (no GPU VRAM), deterministic template distances.
  - Templates are **voice- and microphone-specific**; adding templates for one voice historically affected recognition of other voices, and similar-sounding short words were hard to separate cleanly. Raven is no longer the project's primary Polish detector — prefer `whisper_win` for Polish "hermes".

---

## 4. Tuning and practical tips

### 4.1 Tuning the Polish `whisper_win` threshold
The Polish model outputs **raw logits** every `0.24 s`. Values below are from thresholds derived on `calA` and evaluated verbatim on untouched frozen negatives (`10.13830 h` official clip-only hours, cooldown 9 rows = 2.16 s, `event_count` semantics). Calibration `calA` uses a 1 h background negative stream plus ~2.10 h FLEURS `test` speech (`google/fleurs`, **CC BY 4.0**); `negval_nm` (1.000 h near-miss stress) is measured separately and never used to pick thresholds. Full details on the [Hugging Face model card](https://huggingface.co/sorekuk/hermes-wake-pl):

| `T_logit` | `calA` FA/h (3.10007 h, excludes near-misses) | Near-miss stress `negval_nm` (/h, 1.000 h) | Frozen negatives total FA/h (10.13830 h) | `val_real_a` (`s2` key; explored earlier, not pristine holdout) | `speaker_b_val` (validation subset B, `n=5`) | `speaker_c_diag` (not held out) | `synthetic_val` (synthetic validation stream; bg rate via `synthetic_val_bg_ev_per_h`) |
|---:|---:|---:|---:|---:|---:|---:|---|
| **`12.79725170135498` (default)** | **0.00** (`0` events; 95% CI `0.00–1.19`) | **2.0** (`2` events; 95% CI `0.24–7.22`) | **0.197** (`2` events = `0.19727/h`; 95% CI `0.024–0.713`) | `19/20` | `4/5` | `9/12` | `960/1000` (`0.0/h`) |
| `11.79725170135498` | `0.323` (`1` event = `0.32257/h`) | `5.0` (`5` events) | `0.395` (`4` events = `0.39454/h`; 95% CI `0.107–1.010`) | `19/20` | `4/5` | `10/12` | `967/1000` (`0.0/h`) |
| `10.738729476928711` | `0.968` (`3` events = `0.96772/h`) | `5.0` (`5` events) | `0.592` (`6` events = `0.59182/h`; 95% CI `0.217–1.288`) | `20/20` | `4/5` | `11/12` | `978/1000` (`3.786/h`) |

(`speaker_b_train4_diag` is `4/4` at all three thresholds — a **diagnostic subset (not held out)**, not a holdout metric.)

Key lessons:
- Even at `12.797...` the model produced **`0.197/h`** on frozen negatives (~1 false wake every ~5 hours on continuous negative-only audio — failing a strict `<0.1/h` gate), and **`2.0/h`** on near-miss stress.
- Lowering threshold raises false alarms quickly (`11.797` doubles near-miss and frozen events; `10.739` triples frozen events and raises `synthetic_val` background events from `0.0/h` to `3.786/h`).
- **Do not lower threshold to catch mid-sentence "hermes":** embedded peaks `8.36` and `12.14` stay below threshold by design; rely on the bridge's Whisper ASR text endpointing to close commands.

Ways to change threshold:
1. **Quick override:** set `HERMES_SPEAKER_KWS_THRESHOLD` in service environment and restart when convenient. Keep `encode_bs=8` and default `offs`.
2. **Recalibrate on your own room/mic (recommended):** run `../kws/calibrate_threshold.py` on wake-free negative recordings from your room (background, everyday speech, TV):
   ```bash
   python kws/calibrate_threshold.py \
     --neg-wav recordings/room_bg_1.wav recordings/room_speech_2.wav \
     --onnx "$HOME/.local/share/hermes-l05g/kws/hermes_win_linear_dyn.onnx" \
     --score-source onnx \
     --budgets 0.0 0.1 0.33 0.5 1.0 \
     --target-budget 0.0 \
     --out-config "$HOME/.local/share/hermes-l05g/kws/deploy_config_myroom.json"
   ```
   Point `HERMES_SPEAKER_KWS_CONFIG` at it. Note: `"onnx"` in `calibrate_threshold.py`'s `--out-config` is the ONNX **filename** relative to the config's directory — if saved in a different directory from the `.onnx`, edit `"onnx"` to an absolute path or pass `HERMES_SPEAKER_KWS_ONNX`.
   - Always verify on a separate negative set with `../kws/eval_frozen_win.py` and a separate near-miss stress recording — 0 events in a few hours does not bound hourly FA (0 in 3.10 h → 95% CI up to `1.19/h`).
   - Full training CLI documentation is in [`../kws/README.md`](../kws/README.md).

Tuning `pyopen_wakeword` (English): adjust `HERMES_SPEAKER_KWS_THRESHOLD` (default `0.6`; raise e.g. `0.7` for fewer false wakes, lower `0.5` for sensitivity) and `HERMES_SPEAKER_KWS_CONFIRM_FRAMES` (default `3`; raising to `4`–`5` demands sustained match across more consecutive 80 ms frames, rejecting brief transients at slight latency cost). Change one knob at a time and test on recorded room audio.

### 4.2 Voice coverage and generalization limits
- **Evaluation covered a limited set of voices; generalization to unseen speakers, children, different accents, microphones and room acoustics is not guaranteed.** Some reported real-voice metrics come from diagnostic/non-holdout subsets (`s2`/`val_real_a` explored earlier; `speaker_b_train4_diag` and `speaker_c_diag` not held out) and `speaker_b_val` has only 5 items — they are labelled as such in the model card.
- **Not voice authentication:** anyone with similar pronunciation can wake the model. Never rely on it to verify *who* spoke.
- If you need reliable wake for additional voices (including different speaking styles or voices you have permission to record), the best option is **training your own model** with `../kws/` on your own **real and synthetic speech** clips (general pipeline documentation in `../kws/README.md`), keeping validation and locked holdout sets separate. (The released model's training data statement is simply: it was trained by the project author on a combination of real and synthetic speech.)

### 4.3 Distance, noise, microphone placement, and channel selection
- **Acoustics matter:** distance, reverberation, TV/radio background speech, and mic placement shift score distributions. Recalibrate/verify on recordings from **your own room and microphone** (`../kws/calibrate_threshold.py` and `../kws/eval_frozen_win.py` in `../kws/` let you do both on your own data).
- **Microphone channel (`HERMES_MIC_CHANNEL`):** L05G PDM channels are **not phase-aligned**. Server defaults to raw single channel **`HERMES_MIC_CHANNEL=0`** (and falls back to `0` on invalid values), matching production. Setting `HERMES_MIC_CHANNEL=0` explicitly in systemd is still recommended; do not average stereo channels. See [docs/SERVER.md](SERVER.md).
- **Acoustic speech RMS (`HERMES_SPEAKER_SPEECH_RMS`):** controls what counts as speech for the **end-of-speech silence timer** in `ARMED` (default int16 RMS **`250`**; quiet room tone sits lower). It does **not** gate KWS scoring — KWS runs continuously. Too high can cut quiet speech early; too low extends `ARMED` in noise. Tune alongside `HERMES_SPEAKER_END_OF_SPEECH_SECONDS` (default `4` s) — see [docs/SERVER.md](SERVER.md).
- **Avoid speaking over chimes or TTS playback:** wait for chime and `ARMED` LED state before speaking. Playback states (`PLAYING`, `BUSY`) and KWS `flush()` prevent chime echo and assistant playback audio from polluting wake/command capture.

### 4.4 Why double confirmation and chimes are built into the state machine
The bridge does **not** execute an agent command on the very first raw KWS hit from `IDLE`:
- First wake in `IDLE` opens a **voice session** (no command execution yet — false wakes here are harmless to agent devices).
- A subsequent wake in session opens **`ARMED`** with a distinct chime and LED state — a clear cue that command capture is open.
- Only after ASR captures a command (with acceptance feedback) is work sent to the agent; playback (`PLAYING`) and busy states (`BUSY`) suspend wake capture, and `flush()` drops pre-playback audio so the assistant's own voice cannot loop-trigger wake.
- Together with Whisper ASR confirmation, text endpointing, and state timeouts, this layered design absorbs residual KWS false wakes (such as the measured ~`0.2/h` on frozen negative audio) into harmless session events rather than executed commands.

See [docs/ARCHITECTURE.md](ARCHITECTURE.md) for the full state/chime/LED transition table and [docs/SERVER.md](SERVER.md) for server environment variables.
