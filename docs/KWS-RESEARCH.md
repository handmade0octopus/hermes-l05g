# Wake-word and ASR research retrospective

This document tells the story of finding a working Polish wake word (**"Hermes"**) for a repurposed Xiaomi L05G speaker — including the approaches that failed, label-quality mistakes we caught on audit, upstream training-pipeline traps we measured, and the exact numbers behind the detector shipped in this repository.

It serves two audiences:

- **Users** deciding how to configure, threshold, or replace the wake word (start with [WAKE-WORDS.md](WAKE-WORDS.md) and [`kws/README.md`](../kws/README.md)).
- **Researchers** building a short, two-syllable wake word in Polish (or another non-English language) on modest hardware. Honest negative results with numbers save other teams weeks of dead-end work.

**License and links**

- **Polish model weights (`hermes-wake-pl`): released under the MIT license by the project owner.** The released weights are `hermes_win_linear_dyn.onnx` and `weights_folded.npz` (`hermes-wake-pl` repository). Code in the companion GitHub repository **`hermes-l05g`** is also MIT-licensed.
- Model card (Hugging Face): **[`https://huggingface.co/sorekuk/hermes-wake-pl`](https://huggingface.co/sorekuk/hermes-wake-pl)**
- Companion code repository (GitHub): **[`https://github.com/handmade0octopus/hermes-l05g`](https://github.com/handmade0octopus/hermes-l05g)**
- Published evaluation JSON artifacts in this repository: [`results_win_kws.json`](../hf/hermes-wake-pl/eval/results_win_kws.json), [`frozen_10h_win_kws_v1.json`](../hf/hermes-wake-pl/eval/frozen_10h_win_kws_v1.json), and [`holdout_eval_win_kws_v1_locked_final.json`](../hf/hermes-wake-pl/eval/holdout_eval_win_kws_v1_locked_final.json) (saved score arrays live alongside them in `hf/hermes-wake-pl/eval/scores/`).

Related docs: [ARCHITECTURE.md](ARCHITECTURE.md) (bridge, protocols, state machine), [WAKE-WORDS.md](WAKE-WORDS.md) (backend setup and tuning), [SERVER.md](SERVER.md) (environment variables), [SPEAKER.md](SPEAKER.md) (speaker scripts), [`kws/README.md`](../kws/README.md) (training/evaluation scripts), [`kws/asr_eval/README.md`](../kws/asr_eval/README.md) (ASR benchmark harness).

> **Model provenance and evaluation-subset conventions used throughout this document**
>
> - **Model provenance:** the released Polish linear probe was **trained on a combination of real and synthetic speech** (trained on both real and synthetic voices/speech). The final linear probe was trained on real and synthetic speech recordings (positive utterances plus hard/contextual negatives for calibration and evaluation); training recordings are not redistributed. This document focuses on architecture, feature representations, probe geometry and evaluation methodology. The only statement made here about how the released model's training speech was sourced is that it used real and synthetic speech.
> - **Generic evaluation-subset identifiers:** internal dataset and stream labels were anonymized to generic names in published artifacts and are used consistently here. Numeric metric values are unchanged from the recorded runs; fractions such as `19/20` or `4/5` count test utterances, not people:
>   - **`synthetic_val`** — the **synthetic validation stream** (synthetic TTS utterances embedded in a background stream at random phases relative to the scoring step; `1,000` validation utterances when quoted as `960/1000`, `967/1000`, or `978/1000`).
>   - **`s2`** — **real-speech validation subset A**; gloss used everywhere: *inspected during earlier exploration — not a pristine holdout* (`20` test utterances).
>   - **`speaker_b_val`** — **real-speech held-out validation subset B** (`5` test utterances).
>   - **`speaker_b_train4_diag`** — **small diagnostic subset, not held out** (`4` test utterances).
>   - **`speaker_c_diag`** — **diagnostic subset, not held out** (12 utterance denominator in fractions such as `9/12`, `10/12`, `11/12` or `12/12`).
> - **Sources and never-invented numbers:** every metric quoted below comes either from published evaluation JSONs in `hf/hermes-wake-pl/eval/` or from recorded project research notes (cited by date, script, or experiment), or is arithmetic computed directly from published score arrays or geometry and explicitly marked **computed** with the method shown. Where a table was not preserved in published or staged artifacts (the final `student_distill_v2` refit recall table and full per-group `asr_eval/` summary JSONs), that absence is stated explicitly rather than filled with guessed numbers. Historical research scripts that were superseded are referenced by name in inline code only (they are intentionally not part of the public runtime package, which ships the final window-KWS pipeline and ASR benchmark scripts).

---

## 1. Executive summary: what shipped, and what it actually achieves

**Shipped detector (`WhisperWinKws` / `WhisperWinKwsWake`, model `hermes-wake-pl`, weights MIT):**

- **Frontend / encoder:** `faster-whisper` **`large-v3-turbo`** encoder on CUDA in CTranslate2 **`int8`** (`mobiuslabsgmbh/faster-whisper-large-v3-turbo`), loaded in its **own dedicated `WhisperModel` instance** separate from command ASR so KWS encoder calls never block on or corrupt ASR `transcribe` state.
- **Windowing:** exact **2.0 s** sliding windows stepping every **0.24 s** (`25 × 80 ms` ticks in, `3 × 80 ms` step), log-mel `(128, 200)` with `padding=0`, encoder output `(100, 1280)` at 20 ms per frame, pooled vector `B_k = mean(out[84:88])` (1,280 dimensions). Temporal probe row `r` concatenates `B_{r+off}` for `offs = [-4, -3, -2, -1, 0, 1, 2]` (`mid7`: `7 × 1280 = 8,960` float32 features).
- **Classifier head:** 3-seed linear probe ensemble algebraically folded into **one linear layer** (`w`, `b`) exported to ONNX (`Gemm` + `Constant` + `Squeeze`, **raw logit output `score`**, **no sigmoid**), executed on **CPU** via ONNX Runtime with 1 thread (`36,245` bytes).
- **Streaming inference:** `encode_bs=8` aligned groups of 8 `B` rows (required for bit-exact parity with offline CTranslate2 `int8` batch-8 encoding), 16 s float32 ring buffer, `async_feed=True` (`feed()` only queues PCM in `<1 ms` in the socket reader thread), event cooldown **9 rows = 2.16 s**.
- **Reference operating threshold:** **`T = 12.79725170135498`** raw logit, selected on `calA` negative calibration streams for a **0 events** budget (`max_calibration_negative_logit + 1.0`). Default `deploy_config.json` ships `threshold: 12.79725170135498`, `offs: [-4, -3, -2, -1, 0, 1, 2]`, `score_type: "logit"`, `cooldown_frames: 9`, `encode_bs: 8`, relative `"onnx": "hermes_win_linear_dyn.onnx"`, and `whisper_model_path: "mobiuslabsgmbh/faster-whisper-large-v3-turbo"`.

**Bottom-line honest verdict: it did not pass the original standalone `<0.1 FA/h` production gate on frozen negatives, and we deployed it knowingly inside a bridge architecture designed around that limitation.**

Original production gate defined on 2026-12-26:

- **~95% recall** reported with explicit **per-evaluation-subset** breakdowns (never hidden behind one average), and
- **< 0.1 false accepts/hour on at least 10 hours** of varied, frozen negative audio, plus
- zero spoken replies in shadow mode on negatives and acceptable latency on a real L05G PCM stream.

| Dimension | Measured result (thresholds and values from published artifacts / research records) | Verdict against original gate |
|---|---|---|
| Frozen negative corpus (`10.1383 h` clip-only hours: `fleurs_train` 2,841 WAVs `9.1799 h` + AudioSet `348` clips `0.9584 h`) at `T = 12.79725` | **2 events → 0.19727 FA/h** (both in FLEURS `train`; 0 in AudioSet; two-sided exact Poisson 95% CI **0.0239–0.7126/h**, computed) | **Fails `< 0.1 FA/h` gate** |
| Near-miss stress stream `negval_nm` (`1.0 h`, roughly `~680` held-out near-miss phrase placements) | **2 events in 1.0 h (2.0/h)** at `T = 12.79725`; max stress logit **17.011** | High on dense minimal-pair stress (reported separately from natural speech) |
| `s2` (real-speech validation subset A, `20` utterances) | **19/20 (95%)** at `T = 12.79725` | Meets ~95% on this subset, with required caveat: inspected during earlier exploration — not a pristine holdout |
| `speaker_b_val` (real-speech held-out validation subset B, `5` utterances) | **4/5 (80%)** at all three tested thresholds (`12.79725`, `11.79725`, `10.73873`) | Small held-out real-speech validation result, but tiny 5-item sample and below 95% |
| `speaker_b_train4_diag` (small diagnostic subset, not held out, `4` utterances) | **4/4 (100%)** at all three tested thresholds | Diagnostic only (not held out) |
| `speaker_c_diag` (diagnostic subset, not held out, `12` utterances) | **9/12 (75%)** at `12.79725`, `10/12` at `11.79725`, `11/12` at `10.73873` | Diagnostic only (not held out); below 95% |
| `synthetic_val` synthetic validation stream (`1,000` synthetic utterances) | **960/1000 (96.0%)** at `T = 12.79725` (`0.0/h` unprotected background events) | Close to `s2` recall — major improvement over openWakeWord models, where synthetic recall was ~97% while real microphone recall at low-FA thresholds dropped to ~60–65% |
| Embedded mid-sentence "Hermes" in continuous unpaused speech | Example logits **8.36** and **12.14**, both `< 12.79725` | **Missed by KWS alone**; caught by Whisper text endpoint or 4 s acoustic silence fallback |
| Locked 30 s holdout (one recorded 30 s session, 25 locked files, evaluated last) | Production `event_count` semantics: **5 detections per channel — one inside each of 5 ASR-labelled "Hermes" segments and 0 on non-target segments**. Segment-span maxima: target `≥16.91` ch0 / `≥21.55` ch1 vs non-target `≤3.05` ch0 / `≤2.69` ch1 (computed exact maxima `3.0423` and `2.6853`). Legacy chained interval envelopes in original JSON: **3**. Two-sided 95% Poisson upper bound for 0 non-target events in 30 s ≈ **`~443/h`** (`442.7/h`, computed) | Clean separation on one 30 s recording, but labels are Whisper ASR outputs (not human-verified) and 30 s cannot estimate hourly false rates — single-session sanity check, not a multi-speaker benchmark |
| Compute location vs original on-device goal | Runs on **server GPU** (CUDA `large-v3-turbo` encoder) plus tiny CPU ONNX head | Original plan to run tiny TFLite KWS directly on the L05G ARM SoC was **not** achieved; speaker streams PCM over Wi-Fi to server |

**Why it is usable in this system despite missing the standalone `<0.1/h` gate:**

1. **Two-stage session gating limits what one false wake can do.** A single false KWS hit in `IDLE` opens only a white-LED session window with a quiet chime — it **does not call the LLM and does not produce a spoken answer**. A second wake while already in the white session is required to enter red `ARMED` command capture. (Honest corollary: a false hit *during* an already-open white session can open `ARMED`; acoustic end-of-speech and candidate checks then decide whether audio is forwarded to the agent.)
2. **Visible and audible state feedback.** White = session open; red + `CHIME1` = command input open; blue + `CHIME2` = command accepted and processing; green = speaking a reply. Users can immediately see and hear mode transitions.
3. **Complementary endpointing for embedded-word misses.** Whisper word-timestamp text endpointing guarded by local RMS `≥200` and position `≥1.2 s` catches second wake words inside continuous speech that KWS scores below threshold (such as `8.36` and `12.14`). If both KWS and text endpoints miss, **4 s of acoustic silence** (speech tracked by chunk RMS `≥250`) still closes the command.
4. **Interior-safe final command transcription.** `clean_command_text` strips only leading/trailing standalone wake words and re-transcribes a fresh full-buffer PCM snapshot with `HERMES_SPEAKER_ASR_PRESET` (`improved_prompt` in Polish deployment), so an interior mention of "Hermes" never truncates the beginning of a command.
5. **Hard state-transition resets.** Every `clear()` calls KWS `flush()` on `WhisperWinKwsWake` (draining queued PCM and ready hits and resetting ring, feature history, and cooldown row), preventing pre-chime or TTS audio from stitching into post-chime command windows or re-firing after playback.

See [Section 10](#10-honest-limitations-of-the-final-model-and-how-the-bridge-compensates) and [ARCHITECTURE.md](ARCHITECTURE.md#7-voice-interaction-state-machine-realtimewhisperwake) for details.

**Upstream model attribution note (keep distinct from `hermes-wake-pl`):** Nous Research's `NousResearch/hermes-agent` project provides **`hey_hermes.tflite`**, an English **"Hey Hermes"** TFLite model (**MIT license**; its upstream README states it was trained with the openWakeWord pipeline, and openWakeWord is **Apache-2.0**). **It is Nous Research's model, not trained by this project.** This repository bundles it unchanged at `server/models/hey_hermes.tflite` (with upstream MIT license text in `server/models/LICENSE-hermes-agent.txt` and notes in `server/models/README.md`) for the optional CPU `pyopen_wakeword` backend. Our project's own model is the Polish `WhisperWinKws` linear probe (`hermes-wake-pl`), whose **weights are released under MIT** (not Nous Research's model, and a different architecture and language target).

---

## 2. Timeline and map of approaches

### Chronology at a glance (dates from project records and research logs)

| Date (2026-12) | Phase / milestone | What happened and why direction changed |
|---|---|---|
| **Dec 25 (day)** | MFCC/DTW, speech-embedding ONNX, and Raven 0.5.2 tests | Template/DTW measurements on a 10 s channel-1 capture: MFCC cosine DTW and ONNX speech embeddings had overlapping positive/negative distances. Raven at threshold `0.5` separated that small negative set from templates. Chose Raven + Whisper architecture: Raven continuous in `IDLE`/white `SESSION`, Whisper only for command transcription. |
| **Dec 25 (later)** | Multi-recording Raven template expansion to 20, then 22 templates | Expanded templates from 12 to 20 (`clear8` set) and then to 22 (`pair2_11` minimal set), all scoring 0 on the recorded negative test set. **Evening:** many false wakes reported during normal everyday room use. Temporary 22:00–07:00 night lock with physical action-button 30-minute exception introduced. |
| **Dec 26** | Decision to abandon Raven/DTW tuning; inventory and holdout lock | Offline walkaround recordings caught some wake words, but ordinary conversation produced false positives and incorrect commands. Decision made to train a small single-word model from scratch (openWakeWord local pipeline first; microWakeWord later explicitly halted). `holdout.py` locked a final 30 s recording plus derivatives (**25 files**) by SHA-256 with byte-copy rejection. Inventory deduplicated 514 WAV files down to **146 unique PCM byte streams**. |
| **Dec 26–27** | openWakeWord v1 → v6 | v1 baseline assembly (`7,011 / 1,404 / 3,838 / 2,158` WAVs; `14,411` total input files across roles, including a small unverified real-speech subset alongside synthetic speech). v2 batching and `pread` feature reads, v3 5 augmentation rounds, v4 ACAV hard-negative mining, v5 separate real-speech positive feature class, v6 custom two-stage weighted BCE. Poor "legacy real" scores on validation triggered a human listening audit. |
| **Dec 27 (human audit)** | Label and split audit overturned earlier conclusions | Local LAN review tool (port 8770, token-authenticated, atomic label saves) found that several auto-selected real training clips were truncated or background speech and that **all four legacy reference validation clips were marked unusable**. Earlier `"legacy 0/20"` numbers had been measuring invalid reference items. Split discipline strengthened with disjoint validation subsets and training-only auto-filtered clips clearly marked unconfirmed. |
| **Dec 27** | True streaming OWW evaluation and v7–v8 | Built exact 80 ms-step streaming `AudioFeatures` features (`streaming_features.py`) verified at **max abs difference `0.0`** vs `openwakeword.Model.predict`, with `≥10 s` pre-roll to flush random initial feature-buffer contents. Showed windowed `positive_features_test.npy` placement bias understated streaming `synthetic_val` recall (v5 hit ~95.6–97.1% on `synthetic_val` at 0–0.4 events/h), while real microphone recall at ≤0.1 events/h stayed only ~12–13/20 on `s2`. v7 improved manifest hygiene (though `positive` features still symlinked to v1 and unknowingly retained the early unverified real clips); v8 rebuilt clean synthetic positive features and near-miss negatives — best checkpoint still reached only `14/20` on `s2` at ≤0.1 events/h threshold. Analysis exposed upstream `train.py` loss-normalization and `p=0.5` checkpoint-selection disconnect plus sigmoid saturation; causal logit smoothing did not fix it. |
| **Dec 27 (early morning)** | Teacher probing on larger audio models | LFM3-Audio 2B projected audio embeddings gave weak linear separation (internal AUC ~0.75, strong context dependence). Whisper `large-v3-turbo` encoder 20 ms states averaged into bag-of-frames gave AUC ~0.75 because averaging destroys phoneme order. Order-preserving temporal linear probe (`teacher-v2`, 10 positions over ~1.2 s) was a breakthrough on probe metrics: `s2` 19–20/20, 0 events on `calA` (~3.11 h), `synthetic_val` 99.3–99.7%, but near-miss stress still 7–15 events/h and non-overlapping 30 s block computation unsuitable online. |
| **Dec 27** | Distillation into OWW `16×96` students → negative results | `student_distill_v1` (16 streams): clip-identity leakage gave flattering internal validation (`87%` synthetic / `62%` real at q99.9), but **zero transfer** on held-out subsets at 0-FA calibration threshold. `student_distill_v2` scaled up training streams to **192 new streams (~8.5 h)** plus legacy streams with soft/hybrid distillation targets and clean disjoint internal validation: still negative — bottleneck is OWW `16×96` feature information content, not probe capacity. Canonical linear probe on flattened OWW windows (`diag_linear_oww_probe.py`) confirmed weak linear separability (AUC ~0.72–0.85). |
| **Dec 27 (morning)** | Window KWS (`WhisperWinKws`): 30 s → exact 2.0 s windows | Replaced 30 s non-overlapping blocks with exact **2.0 s** windows every **0.24 s** and fixed context-positive label/protection consistency from pilot. Full fit on 64 fit streams, disjoint 16-stream IV used to select offsets (`mid7` `[-4..2]` on `d2_train_048..063`), 3-seed folded linear probe exported to ONNX raw logit. Discovered CTranslate2 `int8` batch-size GEMM dependence → enforced `encode_bs=8` aligned groups and 16 s ring (`diff = 0.0` parity). Thresholds locked on `calA` only, frozen 10.1383 h corpus evaluated verbatim, locked 30 s holdout evaluated last once. |
| **Dec 27–28** | Bridge integration and deployment | `WhisperWinKwsWake` drop-in behind `HERMES_SPEAKER_KWS_BACKEND=whisper_win` with `HERMES_SPEAKER_KWS_CONFIG`. Deployed on Polish bridge with `HERMES_SPEAKER_ASR_PRESET=improved_prompt`, session `600 s`, acoustic end-of-speech `4 s`, mic channel `0`. Two-stage `IDLE → white SESSION → red ARMED` flow with KWS + Whisper text endpoint + acoustic end-of-speech. |
| **Dec 28** | Night muting disabled; interaction fixes | Night gate disabled after Whisper KWS ran at night without false-positive chimes (public speaker default `HERMES_NIGHT_MODE=off`). Fixed final-command truncation by switching from last-wake-word slicing to `clean_command_text`, fresh acceptance snapshots, acoustic `last_speech_at` with ASR catch-up guard, and interior wake-word preservation. |

### Map of experimental branches

```mermaid
flowchart LR
  A["Stock Assistant hotword<br>closed resource model, no custom API"] -->|"abandoned: cloud lock-in and closed model"| B["Classical template DTW<br>MFCC, speech-embedding ONNX, Raven"]
  B -->|"many false wakes in everyday audio despite 0 on negative set"| C["openWakeWord 16x96 features<br>small 32-unit DNN, v1 to v8"]
  C -->|"real mic recall poor at low-FA threshold"| D["Audio-LLM / teacher probing"]
  D --> D1["LFM3-Audio mmproj embeddings<br>AUC about 0.75"]
  D --> D2["Whisper encoder bag-of-frames<br>AUC about 0.75, loses order"]
  D2 --> E["Whisper temporal linear teacher<br>10 positions over about 1.2 s<br>s2 19-20 of 20, 0 FA on calA"]
  C --> F["Distill teacher into OWW MLP<br>student v1 16 streams, v2 192+16 streams"]
  E --> F
  F -->|"negative: OWW features are the bottleneck"| G["Final WhisperWinKws<br>exact 2.0 s window every 0.24 s<br>7 offsets folded linear ONNX raw logit"]
  E -->|"30 s blocks too slow to run online directly"| G
  G --> H["Bridge two-stage session plus Whisper endpoint plus acoustic EOS"]
```

---

## 3. Phase 1: stock Xiaomi/Google wake word — why it was replaced

On this L05G firmware (global Cast build, sticker "Xiaomi Smart Speaker IR Control", Cast reports "Mi Smart Speaker Lite 2021"), the stock hotword experience is **"OK Google"**, not an open, user-trainable local wake-word engine:

1. **No local microphone API in Google Cast.** Cast exposes audio playback (Chromecast receiver IPC) to the LAN, not raw microphone PCM. After stock "OK Google", audio is streamed into Google's assistant path.
2. **Cloud endpoint spoofing fails.** The speaker validates server TLS certificates, and hotword detection happens **on-device in Google's code** before cloud streaming — so redirecting traffic neither gives a custom wake word nor bypasses TLS.
3. **Closed hotword model with no custom-word API.** Firmware inspection found `/chrome/cast_shell`, `libassistant.so`, `libassistant_integ.so`, `/chrome/bin/iot_audio_capture`, `HotwordEvent` / `OnHotwordTrigger` / `HEARD_HOTWORD` and **SODA / Hotmatch** references, a packaged model resource `resource_hotword.pak` with metadata and MD5 checksum (distributed/updated as an Assistant resource), WebRTC VAD/AGC, optional `speaker_models_encrypted.pb.raw` speaker models, and internal audio transport over gRPC `AudioInputService/StreamAudioInput` and local sockets (`libassist_audio_input.socket`). There is no API to enroll "Hermes" from a few samples, and hooking its events would trigger stock Assistant, not our bridge.
4. **Mi Home cloud pairing is not needed.** Once rooted via overlay persistence, Hermes captures `hw:0,3` directly with `arecord` and drives display/LEDs/volume itself; unbinding Mi Home (`config_done` removal) does not affect the Hermes stream and 8767 control path.

**Decision:** keep a two-stage satellite architecture (lightweight KWS gating → full ASR on command audio) with open, self-hosted models.

---

## 4. Phase 2: classical DTW and template matching with Raven (2026-12-25)

### 4.1 Early 10-second leave-one-out measurements

First KWS measurements ran offline from a 10 s, 16 kHz mono recording from PDM **channel 1**. Whisper `small` was used **once** to mark four spoken "Hermes" intervals:

- `1.50–2.38 s` (0.88 s)
- `5.04–5.92 s` (0.88 s)
- `6.04–6.54 s` (0.50 s)
- `7.00–7.44 s` (0.44 s)

Negative segments: background `0.00–1.35 s`, non-target speech `2.55–3.45 s` and `3.55–4.75 s`, other words `8.10–9.58 s`. Leave-one-out testing compared each utterance against templates from the other three (smaller DTW distance = closer match).

| Method (leave-one-out on 10 s capture) | Positive distances | Negative result | Conclusion |
|---|---|---|---|
| **MFCC 13 + cosine DTW** | `0.0086–0.0156` | Negative minimum **`0.0088`** | Overlapping distributions — no safe threshold; a common short Polish verb was close enough in MFCC trajectory to collide |
| **Google speech-embedding ONNX + DTW** | `0.0041–0.0347` | Negative minimum **`0.0319`** | Better separation than raw MFCC, still overlapping; ONNX forward took **~13–19 ms per window** on laptop and needed padding short clips into a 2 s buffer |
| **Raven 0.5.2, threshold `0.5`** | Detected in full recording and on held-out positive #4 | **0 detections** on negative set | Best classical result on this small test. Threshold **`0.55`** already missed positive #4; **`0.7` and `0.9`** missed all positives. Still required long false-accept-per-hour validation |

Other observations: simple energy gating failed to segment because high background merged almost the entire 10 s into one active region. Averaged FFT loses temporal ordering; MFCC sequences plus DTW tolerate tempo variation better, but small template sets still collide with phonetic neighbors.

### 4.2 Raven deployment, wrapper, and CPU cost

`Raven` (`rhasspywake-raven`, implementing the Snips-style Personal Wake Word Detector approach: MFCC + DTW with VAD, probability scoring, and refractory period; upstream minimum 3 templates; `https://github.com/rhasspy/rhasspy-wake-raven`) was wrapped by `RavenWake`:

- Loads sorted `*.wav` files via `Raven.wav_to_template(path, name=path.name)`; raises `ValueError` if no templates found. In shipped `server/raven_wake.py` `rhasspywake_raven` is imported lazily and `keyword_name` defaults to `"hermes"`.
- Engine parameters in wrapper: `probability_threshold=0.5` default (bridge `HERMES_SPEAKER_RAVEN_THRESHOLD` default `0.5`), `minimum_matches=1`.
- `feed(pcm)` calls `process_chunk` under a lock and returns matched template names; logs slow chunks `>0.25 s` in debug mode. `reset()` builds a fresh `Raven` engine (no `flush()` on Raven wrapper — `clear()` falls back to `reset()`).

Measured server CPU benchmark: **10 s of audio processed in 0.27 s CPU time** — about **2.7% of one CPU core** at continuous real-time streaming, with 0 detections on the recorded negative set and detection on a held-out positive. Raven was cheap in CPU terms; its failure was statistical robustness, not compute cost.

Early Raven + Whisper interaction used a **60 s** white session (later **600 s** in WhisperWinKws deployment) where Raven was the sole continuous detector and Whisper ran only after red `ARMED`.

### 4.3 Legacy Raven enrollment procedure and template-set validation (neutral recording IDs)

Enrollment scripts on the speaker (kept in repo as legacy/manual tools, documented here as research history — see [SPEAKER.md](SPEAKER.md)):

- **`record-wake-samples.sh <label> [count]`:** label restricted to `[a-zA-Z0-9_-]`, count `1–20` (default `3`). Uses an `EXIT` trap to restore normal listening (`start-wake.sh`). Per sample: white LED, quiet `chime-session.wav`, `0.2 s` pause, **2 s** raw `hw:0,3` `S32_LE` 16 kHz stereo recording saved under `/data/hermes/wake-enrollment/<label>/`, non-empty file check, LED off, `0.5 s` pause, `sync` at end.
- **`record-walkaround-30s.sh <label>`:** stops listening with trap restoration, **5 s green LED** warning, then **30 s red LED** recording while repeating the wake word from varying positions in the room. Records `S32_LE` 16 kHz stereo and **verifies exact file size `3,840,044` bytes** (`44` header + `3,840,000` data bytes).

Offline candidate preparation in the legacy runbook:

1. Split stereo into separate channels (S32 divided by `65536.0` → mono S16 16 kHz). Templates and scoring used **raw channel 0 only**, never stereo average.
2. Transcribe ~3 s diagnostic chunks (full 30 s transcription could miss sparse utterances).
3. Segment channel 0: **10 ms frames, RMS > 500**, merge gaps **≤ 300 ms**, margins **80 ms before** and **120 ms after** activity, keep **0.25–2.0 s** candidates with a `manifest.json` (start, end, RMS, text).
4. Use Whisper `large-v3-turbo` CUDA int8 labels as hints only — phonetic spellings such as `Hermas`, `Elmas`, or `hermez` were not auto-rejected from text alone; discard obvious non-target technical speech, clipped tails, and TV fragments after checking timestamps.
5. Replay full 30 s raw recordings in **960-byte chunks** (`480` samples = **30 ms** of mono S16 at 16 kHz) with Raven `probability_threshold=0.5`, `minimum_matches=1`, and identical negative counting for every candidate set. Never tune templates and thresholds or mic gain in the same step.

To report the historical validation numbers without person labels, the tables below use **opaque recording identifiers** `rec_1`, `rec_2`, and `rec_3` for the three 30 s reference recordings used during legacy enrollment experiments, plus the pre-existing reference template pool (`old refs`). Candidate numbers (`02`, `11`, `18`, etc.) are candidate segment indices in those recordings.

**Expansion 1 (`12` → `20` templates) using `rec_2` candidates:**

Baseline was **12 templates**. Three candidate 8-template additions from `rec_2` were compared:

| Template set | Templates | Negatives | Old refs | `rec_1` 30 s hits | `rec_2` 30 s hits | Decision |
|---|---:|---:|---:|---:|---:|---|
| Previous 12 | 12 | 0 | 2 | 8 | 3 | Baseline |
| `spread8` | 20 | 0 | 2 | 8 | 8 | Archived |
| `clear8` | 20 | 0 | 2 | 8 | **9** | **Deployed (20 templates)** |
| `late8` | 20 | 0 | 2 | 7 (regression) | 9 | Rejected: `rec_1` dropped `8 → 7` |

Selected `clear8` candidate indices from `rec_2`: `02, 03, 05, 06, 08, 13, 14, 16`.

**Expansion 2 (`20` → `22` templates) using `rec_3` candidates:**

Baseline 20-template scores: `rec_1` **8**, `rec_2` **9**, `rec_3` **2**, old refs **2**, negatives **0**. New 30 s recording yielded **14** channel-0 candidates for `rec_3`.

| Candidate set strategy | Outcome vs baseline 20 | Decision |
|---|---|---|
| Sets of **8** `rec_3` samples | `rec_3` rose to **8–9**, but `rec_2` dropped to **8** (from 9) | Rejected (`rec_2` regression) |
| Sets of **4–6** `rec_3` samples | `rec_2` still dropped to **8** | Rejected |
| **4** `rec_3` samples + extra `rec_2` template (`#18`) | `rec_2` restored to **9**, but `rec_1` dropped from **8** to **7** | Rejected (`rec_1` regression) |
| **`pair2_11`** — only **2** `rec_3` samples (`02` and `11`) | `rec_1` 8, `rec_2` 9, `rec_3` 8, negatives 0, no regression | **Deployed — smallest clean set (22 raw channel-0 templates)** |

Reference minima enforced for any further legacy template addition (production 22 actual results in parentheses):

| Material | Minimum accepted | Production 22 actual |
|---|---:|---:|
| Negative test set | 0 detections | **0** |
| Old reference material | ≥ 2 detections | **3** (one summary row also reported 2 in earlier 20-set runs) |
| `rec_1` 30 s recording | ≥ 8 detections | **8** |
| `rec_2` 30 s recording | ≥ 9 detections | **9** |
| `rec_3` 30 s recording | ≥ 8 detections | **8** |

Operational discipline from runbook: test only in separate validation directories; back up the entire prior template directory before deployment; if no set meets all criteria with zero negative detections, **leave production unchanged** (do not loosen threshold or change gain to force a pass); rollback restores the whole prior directory atomically in an agreed maintenance window outside `BUSY`/`PLAYING`, followed by health check and verifying template count in startup log (`Raven template KWS enabled with N templates` in shipped bridge; historical log wording was `Raven session wake enabled with N templates`).

### 4.4 Why template/DTW Raven failed in real use

- **Small curated negative sets did not predict real-room false accepts.** On the evening of 2026-12-25 after template expansion to 20, many false activations occurred during everyday speech and TV playback — despite **0 detections on the recorded negative set**. Counting hits on enrollment material or a short curated negative clip is not a false-accepts-per-hour measurement.
- **Offline cross-check on 30 s recordings:** on one approved labelled recording offline Raven caught detections at **4.8 s and 9.1 s** across chunk sizes from 100 ms to 1 s, while ordinary conversation audio still produced false positives and wrong commands. That led to an operational rule: unlabelled live conversation is not a controlled test; ask before running audible live tests.
- **Non-monotonic probability scoring:** adding templates for one recording changed probability estimates on other recordings' matches. Improving `rec_3` from 2 to 8 detections repeatedly degraded `rec_2` or `rec_1`, and only a 2-template cherry-pick avoided regressions — classic small-sample overfitting to distance, prosody, angle, and background acoustics.
- **Phonetic collisions:** "Hermes" is short and shares initial phonetic structure with common Polish syllables; even the first MFCC DTW test had overlapping distances.
- **Temporary night containment:** a 22:00–07:00 local night lock stopped stream/control at night with a 30-minute action-button grant (`event2` code 139 only). Later disabled (`HERMES_NIGHT_MODE=off`) once Whisper-based KWS ran without nighttime false positives.

**Current status:** Raven remains only an optional legacy CPU backend (`HERMES_SPEAKER_KWS_BACKEND=raven` or legacy `HERMES_SPEAKER_RAVEN_GATE=1`) behind the generic KWS interface. It is **not** recommended over `whisper_win` for Polish.

---

## 5. Phase 3: direct openWakeWord training (v1–v8) and the `16×96` ceiling

On 2026-12-26 we stopped tuning DTW and pivoted to training a small single-word model with the **official openWakeWord** training code (`dscripka/openWakeWord`, **Apache-2.0**) **locally** — private recordings were never uploaded to external training services. The original plan was ONNX → TFLite export to a static ARMHF detector on the L05G itself. microWakeWord (`https://github.com/kahrendt/microWakeWord`) was listed as an earlier secondary candidate and its preparation was explicitly halted; local-wake (`https://github.com/st-matskevich/local-wake`) was referenced for early MFCC/ONNX DTW comparisons.

### 5.1 openWakeWord pipeline, negative feature sources, and assembled v1 input counts

All v1–v8 openWakeWord experiments are **failed/superseded approaches** — described here at the level of model architecture, feature pipeline, negative feature sources, and recorded outcomes. Target phrase `"Hermes"`, `model_type: "dnn"`, **`layer_size: 32`** MLP on flattened `16×96` feature windows, `target_false_positives_per_hour: 0.1`, official reverb and **AudioSet** background augmentation, and precomputed upstream validation/ACAV negative feature arrays (`openwakeword_features` ACAV100M feature sample `.npy` file of roughly `17.28 GB`, read in v2+ via `direct_read_feature_files` `pread` calls instead of mapping/copying the whole file).

- **Positive audio in the OWW experiments:** synthetic TTS speech in Polish generated locally with varied prosody/speed/pitch parameters, plus (in v1 and linked v1-derived `positive` features) a small set of automatically selected real-speech clips. We refer to all such positive synthesis below simply as **synthetic speech / synthetic TTS speech** — no specific generator is part of the final model architecture, and positive source clip counts per kind are not the focus of these failed OWW experiments.
- **Negative audio/features in OWW runs:** synthetic negative phrases, non-target speech negatives (FLEURS `dev` files in negative training directories — **FLEURS `google/fleurs` `pl_pl` is CC BY 4.0**), AudioSet background audio, and upstream ACAV negative feature samples. FLEURS `train` (`9.18 h`) was reserved frozen and never placed in training or validation directories.
- **Critical negative phrase bug in early pools:** the early synthetic negative phrase list contained the **bare syllables `her` and `mes`** — the two syllables of the target word itself. Teaching a wake-word model that its own syllables in isolation are explicit negatives hurts separation of short syllable-boundary variants; later experiments removed bare `her`/`mes` negatives.

Assembled v1 input directory counts (asserted exact by assembly manifest — **14,411 input WAV links total**, verified hash-checked and blocked from touching holdout files):

| openWakeWord input directory | Role and contents (summary) | Total WAV links |
|---|---|---:|
| `positive_train` | Synthetic positive clips plus a small set of auto-selected real-speech clips (not human-audited at assembly time) | **7,011** |
| `positive_test` (OWW training-time validation input) | Synthetic positive validation clips plus legacy reference clips | **1,404** |
| `negative_train` | Synthetic phrase negatives (including the erroneous bare `her`/`mes` syllables at that stage) plus FLEURS `dev` negative speech clips | **3,838** |
| `negative_test` (OWW training-time validation negative input) | Synthetic negative validation clips plus FLEURS `test` negative speech clips | **2,158** |
| **Total assembled input links** | Deduplicated symlink links checked against holdout lock and session role separation rules | **14,411** |

### 5.2 Production gate, holdout lock, and leakage rules

Rules codified before scaling OWW runs:

1. Raw **channel 0**, 16 kHz mono S16 from S32; **never average the PDM pair**.
2. Deduplicate by **PCM content hash** before splitting; split by **recording session and source clip identity before augmentation** (copied files inherit source session IDs so duplicates cannot cross splits).
3. Never promote uncertain clips or treat ASR text on an unverified segment as ground-truth positive labels.
4. Negatives cover speech, near-sounding words, music, and ambient sounds — without containing the target word.
5. Thresholds chosen **only on validation/negative calibration streams**; frozen sets evaluated once on locked model+threshold.
6. Recordings stay local with restrictive permissions; **no external cloud training uploads**.
7. **Production gate:** ~95% recall with explicit per-subset breakdowns, `<0.1 FA/h` on **≥10 h** varied frozen negatives, zero spoken replies in shadow mode on negatives, stable operation on a real L05G stream, and shadow mode never opening a voice session.

**Holdout lock (`holdout.py`):** a 30 s stereo recording plus derived channel/segment/analysis files = **25 locked files** in a JSON lock with SHA-256 hashes. Training scripts call `verify_lock` before fitting and `assert_allowed` on every source file so locked paths, derivative locations, and **byte-identical copies under new filenames** are rejected. Holdout evaluation was designated to run **once, last, after all model and threshold choices were frozen**.

### 5.3 Human listening audit and evaluation-subset hygiene (no contributor details)

Because real-reference validation scores looked contradictory (`0/20` on legacy items while synthetic validation looked better), we built a small LAN listening-review server (`review_server.py` and `review.html`, port **8770**, token-authenticated, labels saved atomically to JSON).

- **UX lesson:** the review checkbox represented the **negative ("bad")** label — **unchecked = good positive, checked = bad**. Always make label polarity explicit and display live label counts; inverted checkboxes are easy to misread.
- **Audit findings recorded on Dec 27:**
  - Several auto-selected real-speech training clips were **rejected on human listening** — specifically flagged items included **two background-speech segments and one truncated utterance** — while only a small fraction of early auto-picked items (e.g. item `#4`) were clean isolated target utterances from an initial recording.
  - **All four legacy reference validation clips** (items `#50–#53`) were marked **unusable** by the reviewer. Therefore earlier `"legacy real 0/20"` validation numbers measured invalid reference items and were retired from model selection reporting.
  - Energy segmentation sometimes extracted **silent pauses between words** as standalone candidate WAVs (`#54`, `#55` "empty" items) or cut off word endings. On those clips Whisper produced confident **hallucinated text** (plausible short phrases on silence), proving again that ASR transcription alone is not a reliable positive label.
- **Post-audit evaluation protocol improvements (expressed only in neutral subset IDs):**
  - Positive training pools and validation subsets were guarded by explicit manifest assertions so held-out validation items (`s2` and `speaker_b_val`) never entered fitting or threshold selection, and the 25-file holdout remained untouched.
  - Auto-filtered real-speech candidates that were **not human-verified** were restricted to **training-only** roles and never used for validation or threshold calibration.
  - Resulting evaluation identifiers used in reported tables and in `hf/hermes-wake-pl/eval/results_win_kws.json` (with generic label names):

| Subset ID | Role / gloss used in this document | Item counts |
|---|---|---|
| `s2` | Real-speech validation subset A — **inspected during earlier exploration, not a pristine holdout** | `20` utterances (`19/20` or `20/20` hits reported) |
| `speaker_b_val` | **Real-speech held-out validation subset B** | `5` utterances (`4/5` reported at tested thresholds) |
| `speaker_b_train4_diag` | **Small diagnostic subset, not held out** | `4` utterances (`4/4` reported) |
| `speaker_c_diag` | **Diagnostic subset, not held out** | Denominator `12` utterances (`9/12`, `10/12`, `11/12`, or teacher `12/12` reported) |
| `synthetic_val` | Synthetic validation stream (synthetic TTS utterances embedded in background at random phase) | `1,000` utterances (`960/1000`, `967/1000`, `978/1000` reported) |

### 5.4 Compact comparison table: openWakeWord v1 → v8

All versions used `model_type: dnn`, `layer_size: 32`, `target_false_positives_per_hour: 0.1`, reverb and AudioSet augmentation, and `(N, 16, 96)` features. Values below come from the YAML configurations and recorded streaming/validation notes; where a version's numeric recall table was not preserved, the table says so explicitly.

| Ver | Main change vs previous | Aug rounds | `batch_n_per_class` (feature classes per step) | Optimization settings | `max_negative_weight` | Recorded outcome |
|---|---|---|---|---|---|---|
| **v1** | Baseline official `auto_train` on assembled v1 links; `positive` feature arrays therefore inherited a small unverified real-speech subset alongside synthetic positives. Negative list included bare `her`/`mes` syllables. | 1 | `ACAV100M_sample: 1024`, `adversarial_negative: 50`, `positive: 50` (sum `1124`) | `steps: 10000`, official `auto_train` | `1500` | v1 feature arrays reused by later versions (so v1's unverified positive contamination persisted in v3–v7 `positive` arrays). Standalone v1 streaming recall table not preserved. |
| **v2** | Same v1 feature arrays (linked); optimization/memory changes only: `direct_read_feature_files` (`pread` per batch from ~17.28 GB ACAV array), `validation_batch_size: 4096`, `train_prefetch_factor: 4`. | 1 | `ACAV: 256`, `adv: 128`, `positive: 128` (sum `512`) | `steps: 20000`, official `auto_train` | `100` (down from `1500`) | Optimization-only variant; no separate streaming metric preserved. Data issues unchanged. |
| **v3** | Same v1 WAV links with **5 real augmentation rounds** into fresh feature arrays; longer optimization. | 5 | `ACAV: 256`, `adv: 128`, `positive: 128` (`512`) | `steps: 50000`, official `auto_train` | `100` | Old windowed validation: `checkpoint_002` **~34.0% recall at ≤0.1 FA/h**; legacy reference metric `0/20`. Also source model for v4 negative mining. |
| **v4** | v3 feature arrays plus mined `hard_negative` feature class from training-only ACAV features (`mine_openwakeword_hard_negatives.py`: v3 `checkpoint_002` score peaks above threshold, one max per contiguous above-threshold run, non-maximum suppression radius). Validation and frozen sets untouched. | 5 (linked v3 arrays) | `ACAV: 128`, `hard_negative: 128`, `adv: 128`, `positive: 128` (`512`) | `steps: 50000`, official `auto_train` | `100` | ACAV hard-negative mining **lowered recall** (recorded qualitative outcome; separate v4 FA table not preserved). |
| **v5** | Added explicit separate real-speech positive feature class included in `positive_feature_classes` (both labels 1) from augmented features of early auto-selected real clips (`440` augmented feature rows — item rows of precomputed features, not source people). Raised real share of positive batch to **25%** (`96` synthetic + `32` real-class samples out of `128` positive slots). | 5 (linked v3 arrays plus separate real-class features) | `ACAV: 256`, `adv: 128`, `positive: 96`, real-speech class: `32` (`512`) | `steps: 50000`, official `auto_train` | `100` | Memorized the training real clips (**100%** on fresh augmentations, median score **0.9997**), yet legacy metric stayed **`0/20` at ≤0.1 FA/h** (**`4/20` at `p=0.5`** — later shown to use invalid legacy labels). On natural streaming eval: `synthetic_val` **~95.6–97.1% recall at ~0–0.4 events/h**, `s2` **`20/20` above `p=0.5`**, but at ≤0.1 events/h threshold only **~`12–13/20`** on `s2`. |
| **v6** | Same data/features as v5, custom `train_openwakeword_two_stage.py` replacing `auto_train` with explicit **two-stage weighted BCE** using `batch_class_weights` and cosine LR schedule after warmup. | 5 | Same `256/128/96/32` counts plus class weights: `ACAV: 5`, `adv: 5`, synthetic positive: `1`, real-speech positive: `5` | `stage_steps: [10000, 10000]`, `stage_lrs: [0.001, 0.0001]`, `warmup_steps: 500`, `validation_interval: 500`, `weight_decay: 0.0` | Explicit class weights instead | `checkpoint_013`: **7.61% recall at 0.0885 FA/h**, despite **77.8% recall at threshold 0.5**. Over-suppressing false positives under weighted BCE collapsed recall at strict low-FP operating points. |
| **v7** | v5 `auto_train` recipe with post-audit cleaned real-speech training pool and **source RMS pre-normalization** (`generate_real_features.py`: random target RMS `0.035–0.09`, peak ceiling `0.85` before augmentation). Synthetic validation feature rows cleaned to pure synthetic rows without the bad legacy items. **Residual bug:** `positive` train features still symlinked to v3/v1 arrays, which still contained v1's unverified real clips — discovered in post-audit feature review. | 5 (linked v3 arrays for `positive`/negatives; new real-class array) | `ACAV: 256`, `adv: 128`, `positive: 96`, real-speech class: `32` (`512`) | `steps: 50000`, official `auto_train` | `100` | Methodology milestone (`evaluate_openwakeword_v7_validation.py`): thresholds from **11.3 h** negative streams at ≤0.1 and diagnostic ≤0.5 budgets, separate row- and clip-level `s2` recall, checked exported ONNX (`hermes.onnx`, `hermes_individual.onnx`, `hermes_last.onnx`) parity on CPU. Specific numeric v7 recalls **not recorded in preserved notes**. |
| **v8** | Rebuilt feature matrices **from scratch** with clean **synthetic-only** `positive` class (isolated plus context-embedded synthetic positives, shuffled; zero early unverified real clips), negative mix **without bare `her`/`mes` syllables** plus expanded multi-syllabic near-miss negatives and FLEURS `dev` negatives, and mixed-gain real-speech positive features (half RMS-normalized, half natural gain). Enabled local training patches `shuffle_training_batches: true` and `seq1_val_fraction: 0.10` (both off by default upstream). | `4` for positive features; `2` for precomputed negative features in builder (real-class features precomputed separately) | `ACAV: 224`, `adv: 128`, `positive: 112`, real-speech class: `48` (`512`) | `steps: 50000`, `max_negative_weight: 100`, `shuffle_training_batches: true`, `seq1_val_fraction: 0.10` | `100` | Trained **35 checkpoints + ONNX**, evaluated on streaming validation: **did not beat v5 on real `s2` at budget thresholds**. Best `checkpoint_003` at ≤0.1 events/h threshold (~`0.9991` probability): **`14/20` `s2`** and **`0.861` `synthetic_val`** recall (v5: ~12–13/20 and ~0.97 `synthetic_val`). At `p = 0.5`: **`20/20` `s2`** and **~0.995 `synthetic_val`** (`~0.995` vs `0.861` at high threshold). |

Note on v8 YAML `augmentation_rounds: 4` vs precomputed arrays: precomputed feature `.npy` files were built directly by the feature builder (4 rounds on positive source clips and 2 rounds on negative source clips; real-speech positive features precomputed separately with mixed normalization). Per-kind synthetic source clip counts are omitted here because they are not needed to interpret architecture or evaluation outcomes.

### 5.5 Streaming evaluation methodology and the threshold cliff (v5–v8)

Early windowed validation (`positive_features_test.npy` from openWakeWord `augment_clips`) underestimated natural streaming behavior because `augment_clips` places the target word at the **very end** of the 2 s window with only `0–200 ms` end jitter. We replaced that proxy with true streaming evaluation:

- **Exact streaming features (`streaming_features.py`):** audio fed to official `openwakeword.utils.AudioFeatures(device="cpu")` in **exact 1,280-sample (80 ms)** chunks; `windows[k] = get_features(16)[0]` after consuming sample `(k+1)*1280` (time `(k+1)*0.08 s`). Frontend primed with **≥10 s of silence pre-roll** before keeping rows so initial random feature-buffer content is completely flushed out.
  - Verified on real audio: **maximum score difference vs official `openwakeword.Model.predict` (1280-sample steps) = `0.0`**.
- **Streaming validation corpus (`streaming-validation-v1`):**
  - `synthetic_val` stream: **1,000 held-out synthetic utterances** embedded at random positions (arbitrary phase relative to 80 ms step) over an AudioSet background bed — **3,715 s (1.03 h)**, **46,438** 80 ms windows (later 0.24 s row tables: `15,480` rows = `1.032 h` grid). Hit windows evaluated around utterance placement labels.
  - Full-length real-speech evaluation recordings for `s2` (`20` utterances), `speaker_c_diag`, and `speaker_b_val`/`speaker_b_train4_diag` subsets — reported under their subset IDs only.
- **Event counting with cooldown, and three negative-threshold conventions** (`evaluate_streaming_checkpoints.py`):
  - Utterance hit = at least one frame within hit neighborhood around end exceeds threshold.
  - False accepts counted as **events** above threshold separated by cooldown **2 s** (`25` frames of 80 ms; later window-KWS scripts used `9` frames of 0.24 s = `2.16 s`).
  - `oww_0.1_win_per_h`: ≤0.1 **windows/h** on upstream `validation_set_features` (~11.3 h convention) — very strict because a single 80 ms frame above threshold is counted as a false window.
  - `event_0.5_per_h`: ≤0.5 **events/h** with 2 s cooldown on combined negative streams (~11.3 h ACAV negative stream plus background).
  - `prod_gate_0.1_ev_per_h`: ≤0.1 **events/h** with 2 s cooldown — the production target.
- **Persistent TTS-to-microphone threshold cliff on OWW features:** v5 scored ~95.6–97.1% on `synthetic_val` at low event budgets and `20/20` on `s2` at probability `0.5`, yet at thresholds from negatives meeting ≤0.1 events/h (sigmoid probabilities ~`0.9995–0.9997`) `s2` recall fell to **~12–13/20** (v8 `14/20`).
- **Logit smoothing negative (`evaluate_logit_smoothing.py`):** raw pre-sigmoid logits with causal moving average over `k = 1, 3, 5, 8` frames **did not solve it** — for `k ≥ 3`, both `synthetic_val` and `s2` recall dropped further (word duration ~0.5 s, and thresholds from 11.3 h negatives still had to clear the single highest negative spike).

### 5.6 Why openWakeWord training stalled: three upstream `train.py` causes

Post-mortem on upstream `openwakeword/train.py` behavior:

1. **Weighted BCE divided by sample count, not by sum of weights.** Loss `BCEWithLogitsLoss(..., weight=w)` used mean reduction over samples. In upstream staged `auto_train`, negative weight escalated across sequences (`100 → 200 → 400` stages in these configs) because upstream's `best_val_fp` tracking failed to update from initial `1000`, so later sequences over-weighted negative gradients relative to positives.
2. **Checkpoint selection at `p = 0.5` disconnected from production operating point.** Upstream selects "best" checkpoints via `val_fp_per_hr` at fixed probability **`0.5`** on synthetic negatives — where these models produced roughly **110–300 false windows per hour**. `val_fp` at `0.5` is saturated and poorly correlated with which checkpoint performs best at `0.1` events/h. Upstream also validated sequence-1 checkpoints only late (we patched `seq1_val_fraction: 0.10` so validation/checkpointing ran from 10% of sequence 1 steps — 40 sequence-1 points — and `shuffle_training_batches: true` to permute small feature arrays each epoch instead of deterministic sampling cycles).
3. **Sigmoid saturation near threshold ~0.9995–0.9997.** Thresholds from 11.3 h of negatives landed at **`0.9995–0.9997`**, deep in sigmoid saturation. Concrete anchor: **v5 at `p = 0.9995` had exactly 1 false event in 11.3 h (`0.088/h`)** — numerically meeting `<0.1/h` on that stream, while real microphone recall at that operating point lagged far behind synthetic recall. This motivated moving away from sigmoid-head outputs to raw linear logits.

### 5.7 Feature representation limit: `16×96` linear probe AUCs

As a canonical check independent of MLP capacity, `diag_linear_oww_probe.py` trained teacher's exact linear recipe (`Linear` probe, `wd=0.01`, `lr=0.005`, `epochs=10`, `pos_weight = sqrt(neg/pos)`, feature std floor `0.03`) directly on flattened **`16×96 = 1,536` features per 80 ms tick** (single OWW window per tick, no extra multi-offset concatenation), with thresholds from internal IV unprotected negatives and separately from `calA` negative streams only.

Recorded summary: linear probes on OWW `16×96` features achieve **AUC ~0.72–0.85**, far below what is needed to maintain high real-speech recall at `<0.1` events/h. That is an **information bottleneck in the frontend features**, explaining why both larger MLPs and distillation could not fix them.

### 5.8 Near-miss negative design (general principles retained)

To stress phonetic boundaries rather than only loud noise, experiments used two kinds of lexical negatives (all generic phonetic examples, none tied to specific individuals):

- **Multi-syllabic and phrase near-neighbors:** Polish words sharing the `her-` / `ter-` onset or `mes` rhyme — examples include `termos` (thermos), `termometr` (thermometer), `terminal` (terminal), `termin` (term/deadline), `herbata` (tea), `herbu` (herb, inflected form), `herold` (herald), and `hermetyczny` (hermetic), plus multi-word phrases embedding those words.
- **Everyday non-target speech and command phrases:** greetings, common questions, smart-home commands, and continuous Polish speech from FLEURS (negative speech only).

Later experiments made two deliberate corrections:

1. **Removed bare syllables `her` and `mes`** from negative pools so training never penalized isolated halves of the target word.
2. **Split near-miss phrases by phrase text/type, not by clip filename**, holding out a subset of phrase types (13 held-out phrase types in the stress evaluation) from probe training so `negval_nm` tests **unseen lexical confusers**, not memorized recordings of the same phrases. Stress stream `negval_nm` packs roughly `~680` such held-out near-miss phrase placements into a `1 h` background stream.

Public retraining scripts in `kws/` parameterize phrase and audio directories and always recalibrate `T_logit_exact` on the generated negative `calA` streams — public `fit` never hardcodes `12.79725…`. Because source datasets and clip pools you supply differ, retraining produces a model of the same architecture and probe geometry, **not** a byte-identical copy of a specific released weight file.

---

## 6. Phase 4: Audio-LLM experiments with LFM3-Audio

LFM3 was tested in two distinct roles: (1) as an offline **feature teacher** (audio encoder representations only, no text generation), and (2) as an end-to-end **multimodal ASR / assistant candidate** via `llama-server`.

### 6.1 LFM3-Audio encoder embeddings as a teacher (`lfm3_teacher.py`, `lfm3_probe_experiment.py`)

Idea: before distilling into small features, test cheaply whether a **linear probe** on a big model's hidden vectors separates "Hermes" from negatives. If a linear probe fails there, distillation into weaker features is unlikely to help.

Recorded setup and measurements:

- Model: **LFM3-Audio 2B**, Q8_0 (`mmproj-LFM3-Audio-2B-Q8_0.gguf` projector + Q8_0 text weights).
- Extractor: custom C++ binary linked against `libmtmd.so` and `libllama.so` from `llama.cpp` build `b13723` (`lfm3_teacher.py` subprocess wrapper with GPU-first execution and automatic CPU batch fallback, cleaning temporary block files per batch). It loaded text-model metadata/mmap **without running LLM transformer layers** — only the audio encoder + projector ran, on CPU or Vulkan GPU at a recorded **~100× real-time** encoder throughput.
- Output representation: **1 token per 80 ms** (`30.0 s` core → `375` vectors), **2,048-dimensional** vectors **after the projector into LLM embedding space** (after LFM3's audio tower + projection, before LLM blocks).
- Findings recorded:
  - Frame-to-audio grid alignment was exact (peak correspondence at offset `0`), **but context dependence was severe**: cosine similarity of middle frames encoded inside a batch block versus encoded as an isolated short clip was only **~0.56**.
  - Fix: uniform **33.2 s** encoding blocks = **30.0 s core** (`375` frames) plus **1.6 s real context on each side** (`20` frames of 80 ms overlap each side, zero-padded only at stream ends), trimming margins after encoding so core blocks align cleanly.
  - Post-projector embeddings had small spread (**mean std ~0.035**) and low effective dimensionality (**top-10 PCA components ≈ `74%` of variance**).
  - Linear logistic probe result: **internal AUC ~0.75** on synthetic streams and **practically no separation at negative-only thresholds**. Conclusion: LFM3's projected audio token embeddings do not provide a clean linear boundary for "Hermes" — poor teacher representation for this task.

### 6.2 Leakage-guarded stream methodology for teacher/probe experiments

Teacher and probe experiments shared leakage-guarded continuous stream design principles (described here at the level of **label and split methodology**, not final-model training audio composition):

- **Continuous mixed streams for fitting probes:** early teacher probes used **16 streams × 160 s** (`2,560 s` = `42.67 min ≈ 43 min`, computed from stream duration) containing a mixture of positive utterances (from synthetic and real sources), phrase-level near-miss negatives, and non-target speech negatives placed at random times over ambient background beds at varied low RMS levels (bed levels chosen from `0.0, 0.002, 0.006, 0.012` in the early builder). Streams were peak-limited/clipped (`±0.95` float range) to avoid clipping distortion. Exact positive mixture proportions and source pool counts are intentionally not listed here.
- **Label geometry and guard bands (methodology):**
  - Active speech bounds `act_a`/`act_b` estimated from **80 ms RMS blocks** where block RMS `> 0.2 × rms.max()` (with small time pad).
  - Positive labels assigned on active-word label bands inside `[act_a, act_b]` with surrounding **guard / ignore bands** (~0.35–0.45 s around active regions) excluded from the training loss rather than forced to negative.
  - For false-accept event counting in streams that contain positives, **protection masks** (`[start_s - 0.3, end_s + 0.6]` region around placements in the early probe scripts) masked out positive-utterance neighborhoods so positive tails never counted as false accepts.
  - **Label consistency rule (a key lesson later):** the set of positive placement categories used for positive labels, guard bands, and protection masks must be **one shared definition** — never separate hardcoded lists in different helpers.
- **Dedicated negative and evaluation streams (kept with full numbers for evaluation):**
  - `negval_bg`: **`1.0 h`** (`3,600 s`) pure AudioSet background stream for threshold calibration.
  - `fleurs_test_cont` (added in teacher-v2 calibration): **continuous FLEURS `test` Polish speech** (`~2.1 h` on scoring grid — exact `2.10007 h` from row counts; nominal `2.1139 h` in early helper constants) concatenated from FLEURS `test` utterances — used **only** for threshold calibration in these probes, never in probe fitting. FLEURS is **CC BY 4.0**.
  - `negval_nm`: **`1.0 h`** near-miss stress stream — background bed plus roughly `~680` placements/h of **held-out near-miss phrase types** spaced by randomized gaps (`uniform(2.5, 5.5)` s in builder), never used in final threshold selection for teacher-v2 or WhisperWinKws.
  - External real/synthetic evaluation streams (evaluated at the end, never used to fit thresholds): `s2` (`20` utterances), `speaker_b_val` (`5` utterances), `speaker_b_train4_diag` (`4` utterances), `speaker_c_diag` (`12` utterance denominator), and `synthetic_val` (`1,000` synthetic utterances).
- **AudioSet background pool disjointness (methodology):** background source clips were partitioned into disjoint pools for (a) background underneath validation streams (excluded from both training and threshold calibration so calibration is not performed on the exact background carrying validation positives), (b) probe training background, and (c) `negval_bg` calibration background — all checked by file identifier to exclude frozen evaluation clips.

### 6.3 LFM3-Audio as end-to-end Polish ASR / assistant (`asr_eval/run_lfm3_asr.py`, `run_lfm3_eval.sh`)

Scripts also evaluated `LFM3-Audio-2B` as an end-to-end ASR/assistant candidate against the same ASR benchmark manifest (Section 11):

- Client `run_lfm3_asr.py` posts to a local `llama-server` OpenAI-compatible endpoint `/v1/chat/completions` (default `http://127.0.0.1:8090`): model `"lfm3-audio"`, system prompt `"Perform ASR in Polish."`, `temperature: 0`, `max_tokens: 256`, user content containing base64 WAV `input_audio` (`format: "wav"`). Per-item wall time and returned `usage`/`timings` saved; per-item errors recorded as `time_s: -1.0` with error text while batch continues; JSON checkpointed every 10 items and at group end.
- Runner `run_lfm3_eval.sh` safety/isolation features:
  - Refuses to start if student or openWakeWord training processes are running (`pgrep` guard).
  - `trap` cleanup stops server on exit/interrupt; backs up and restores pre-existing probe reports so it never clobbers prior results.
  - Starts server detached in `"safe"` mode, polls `/health` up to 90×3 s, records `nvidia-smi` memory and per-process GPU memory snapshots.
  - Runs 2-clip smoke test first, then paired `--max-per-group 40` subset (**40 × 4 speech groups + 20 noise = 180 clips** — identical first-40 prefixes of shuffled manifests for paired comparison).
  - Runs offline **dry-run tool-calling probes** (never calling real smart-home endpoints; abort on policy bypass) and **TTS synthesis probes** saved to files, **never played on the physical speaker**, then stops server cleanly.

**Recorded outcome:** LFM3 end-to-end ASR WER/latency result JSONs were **not preserved** in published evaluation artifacts, so **no LFM3 WER numbers are quoted here**. LFM3 was **not adopted**. The project kept modular `faster-whisper` ASR + Hermes Agent (existing SOUL/memory/skills/tools/gateway) + TTS, and for wake word kept Whisper encoder features — avoiding a second multi-billion-parameter multimodal server contending for a 4 GB GPU and duplicating Hermes Agent's tool/session runtime.

---

## 7. Phase 5: Whisper encoder teacher probes — from bag-of-frames failure to temporal teacher

### 7.1 Why encoder hidden states instead of Whisper decoder text

On short Polish clips (0.3–1.5 s) Whisper's **decoder** often hallucinates plausible text from language priors on noise or pauses. Teacher probes therefore read **`model.model.encode` hidden states** through CTranslate2 `int8` on CUDA — no decoder cross-attention, no timestamp tokens, no autoregressive text prior.

Recorded setup (`whisper_teacher_probe.py`):

- Model: `large-v3-turbo` encoder (**32 layers**), `faster_whisper.WhisperModel(..., device="cuda", compute_type="int8")`, direct `model.model.encode` calls via CTranslate2 storage.
- Hidden-state geometry: **20 ms per encoder frame** (**1,500 frames per 30 s**), **1,280-dimensional** vectors, cached as float32 arrays (`emb20`).
- Offline probe encoding ran alongside an ASR instance with recorded total VRAM around **~2.0 GiB** for that probe setup (different from final dual-model deployment measurements in Section 9.5).

### 7.2 `whisper_teacher_probe.py` and bag-of-frames failure

Three-stage script (`prepare | encode | fit`) separated venvs cleanly (encoding venv with `faster-whisper`, fit venv with `torch`):

1. `prepare` built leakage-guarded streams (`teacher_streams` builder) into WAVs and placement JSONs.
2. `encode` processed streams in **non-overlapping 30 s blocks** (`BLOCK20 = 1500`), mel `fe(seg)[:, :3000]` (full 30 s mel context), caching `(n30*1500, 1280)` hidden-state arrays.
3. Encoder frames were pooled four frames at a time into **80 ms** bins `B` (`reshape(n_full, 4, 1280).mean(axis=1)`), and the initial `whisper_teacher_probe.py` probed **bag-of-frames / mean-pooled** representations over time windows.

**Result:** internal AUC only **~0.75** — recorded conclusion: averaging hidden vectors over a window destroyed the phonetic contrast between syllable order in "Hermes" and neighbors like `termos` (`her` then `mes` vs `ter` then `mos` share similar spectral pieces in different order). Mean pooling makes swapped syllable orders nearly identical, discarding the discriminative signal.

### 7.3 Order-preserving temporal probes (`whisper_temporal_probe.py`, `whisper_kws_teacher.py` `teacher-v2`)

Fix: build per-row vectors by **concatenating ordered temporal positions** along time:

- For 80 ms bin sequence `B` (each row 1,280-d), given `n_pos` positions, `span_bins` (span in 80 ms ticks), and `end_off` (end offset in ticks from current tick to window end, for lookahead alignment):
  `offs = round(linspace(end_off - span_bins, end_off, n_pos))` → row `j` vector = `concat(B[clip(j + off, 0, N-1)] for off in offs)` (`n_pos × 1280` features).

Early exploration (`whisper_temporal_probe.py`):

- Fit on internal streams `0..9`, selected on disjoint `10..11`, refit on `0..15`.
- Grid: `(n_pos, span_bins)` in `{(8,14), (12,15), (6,10)}`, `end_off ∈ {0, 2}` (`end_off=2` = `+160 ms` lookahead offset, with labels rolled by `-end_off` to align to window-end time), linear probes (`wd` `0.01`/`0.1`, `lr` `5e-3`) and MLP (`hidden=128`, ReLU, Dropout `0.25`, `lr` `2e-3`), ranked by internal recall at negative event budgets `2/h` and `10/h`. Also reported both pure-background (`1 h`) and background-plus-near-miss (`2 h`) threshold sets — an approach **superseded** later in favor of `calA`-only thresholds with `negval_nm` kept strictly as held-out stress.

Final teacher (`whisper_kws_teacher.py`, `teacher-v2`):

- Sweep on fit streams `0..11` and disjoint internal validation streams `12..15`:
  - `(n_pos, span)` in `{(8,14), (10,15)}`, `end_off ∈ {0, 2}`, configs: linear `wd=0.01, lr=5e-3`, linear `wd=0.1, lr=5e-3`, MLP `wd=0.05, lr=2e-3, hidden=128`.
  - Ranked by **internal quantile recall at q99.9 and q99.99 of internal negative scores** — explicitly chosen to be **sample-size independent** rather than Poisson-noisy event counts on tiny 4-stream IV hour totals. (A genuinely reusable technique for small-IV model selection.)
- **Final `teacher-v2` recipe (`teacher_cfg0.pt`):**
  - `n_pos = 10` evenly spaced positions over `span_bins = 15` ticks of 80 ms (`1.2 s` span, spacing `~0.133 s`), `end_off = 0` → **`10 × 1280 = 12,800` features**.
  - Pure **linear** layer `nn.Linear(12800, 1)` trained with `BCEWithLogitsLoss` (`AdamW`, `wd = 0.01`, `lr = 0.005`, **`epochs = 10`**, batch `1024` sampled uniformly with replacement, minimum `250` steps), feature standardization `(x - mu)/sd` applied outside `forward` with **`sd` floor `0.03`**, positive per-sample weight **`sqrt(neg_n / pos_n)`**.
  - **3-seed ensemble** (seeds `0, 1, 2`) averaged in logit space, fitted on all `16` training streams.
- **Hit window discovery:** score peaks occurred **`~0.16–0.21 s` before** filename `end_s` (synthetic clips carried trailing silence). Earlier evaluation window `[end_s - 0.1, end_s + 0.8]` clipped peaks and reported artificially low recall. Corrected evaluation windows:
  - **Hit window:** **`[end_s - 0.75, end_s + 0.35]`** (utterance hit if `max` score inside window `>= T`).
  - **Protection zone:** **`[start_s - 0.3, end_s + 0.6]`**.

### 7.4 Two threshold/stream-length bugs caught and fixed

1. **`choose_threshold_neg_only` returning `inf` for zero-event budgets:**
   - Early helper built candidates only from **observed** negative scores plus `np.inf`. At `T = max_observed_score`, `score >= T` still includes the maximum itself → at least **1 event**. On `~3.11 h` calibration data, budgets `< 1/3.11 ≈ 0.32/h` require **0 events**, so only `np.inf` qualified — function returned **`inf`**.
   - Later `neg_only_threshold` / `neg_threshold_exact` appended candidate **`max + 1.0`** and binary searched ascending unique candidates for smallest `T` with `event_count <= floor(budget * hours + 1e-9)`, always producing a **finite** threshold.
2. **Byte length vs sample length on `fleurs_test_cont`:**
   - One script computed stream length as `wav_file_size - 44` (**bytes**) where **int16 sample count** was expected — double the true sample count. Pooling padded `B` to the doubled tick count by repeating the last frame vector (`np.repeat(B[-1:], ...)`).
   - `fleurs_test_cont` therefore extended to **189,005 80 ms ticks** with a constant repeated tail whose score was **`1.01`**. True length is **94,503 80 ms ticks** (`94,503 × 0.08 = 7,560.24 s` = **2.10007 h**, corresponding to `31,501` rows on a 0.24 s row grid).
   - **Earlier max/event results were unaffected:** padded tail score `1.01` was far below every threshold and far below `fleurs_test_cont` max **`14.34`**. Length calculation was fixed to bytes `// 2` and downstream scores recomputed at true length.
   - **Denominator quirk documented:** some helpers used nominal `FT_H = 2.1139` (`1.0 + FT_H = 3.1139 h`) while `results_win_kws.json` computed row-grid hours `(15,000 + 31,501) × 0.24 / 3600 = 3.1000667 h`. For all reported budgets (`0`, `0.05`, `0.1`, `0.33`, `0.5`, `1.0`), `floor(budget × hours)` is **identical** under both hour denominators (`0`, `0`, `0`, `1`, `1`, `3`), so every `T_logit_exact` value is identical either way.

### 7.5 `teacher-v2` verified results (80 ms ticks, 2.0 s cooldown)

Calibration pool `calA` for teacher-v2: `negval_bg` (**1.0 h** AudioSet background, disjoint from training/frozen/validation-bed pools) + `fleurs_test_cont` (continuous FLEURS `test` speech — recorded notes describe `0.12–0.35 s` gaps between `758` utterances, nominal `2.1139 h` / grid `2.10007 h` — used **only** for calibration, never training; FLEURS **CC BY 4.0**). Event cooldown **2.0 s** (`25` frames × 80 ms), hit window `[end_s - 0.75, end_s + 0.35]`.

Numbers verbatim from recorded verified `teacher-v2` summary table (`T` displayed rounded to 2 decimals; `42.52` threshold was above `negval_bg` max `42.518`):

| Threshold `T` (logit) | `calA` events: bg (1 h) / FLEURS `test` (~2.1 h) | `calA` FA/h | `s2` (of 20) | `speaker_b_val` (of 5) | `speaker_c_diag` (of 12) | `synthetic_val` recall (of 1,000) | Unprotected `synthetic_val` background events/h | Near-miss stress events/h (`negval_nm`, 1 h) |
|---:|---|---:|---:|---:|---:|---:|---:|---:|
| **`42.52`** (0-event budget; max bg `42.518`) | **0 / 0** | **0.00** | **19/20** | 4/5 | **12/12** | **99.3%** | **0.00** | **7** |
| **`40.50`** | 1 / 0 | 0.32 | **20/20** | **5/5** | **12/12** | **99.5%** | 0.00 | 11 |
| **`37.24`** | 2 / 0 | 0.64 | **20/20** | **5/5** | **12/12** | **99.7%** | 0.00 | 15 |

Additional recorded margins:

- On the full ~2.1 h continuous FLEURS `test` speech stream, **maximum teacher logit was `14.34`**, while `s2` utterance maximum logits were **`41–73` (median ~`69`)** — huge natural-speech separation on this probe. The `42.52` zero-event threshold came from AudioSet background max (`42.518`), not FLEURS speech.
- **Near-miss stress remained the weak point:** `7–15` events/h on `negval_nm` (~680 held-out near-miss placements/h). `s2` and `speaker_c_diag` numbers here follow the subset glosses in the conventions box (`s2` prior exploratory exposure; `speaker_b_val` held out; `speaker_c_diag` diagnostic, not held out).

**Why `teacher-v2` could not run online directly:** features were computed on **non-overlapping 30 s blocks**, which would add **up to 30 s latency** online; sliding a 30 s window every `0.24 s` instead would encode 30 s for each 0.24 s step — **`30 / 0.24 = 125×` redundant encoder compute** — infeasible alongside ASR on a 4 GB GPU. Solution: exact **2.0 s** local windows stepped every **0.24 s**.

---

## 8. Phase 6: distillation into openWakeWord features — negative result

**Hypothesis:** if a strong teacher (Whisper encoder states) has a clean boundary, a small MLP student on cheap openWakeWord `16×96` features could **imitate that teacher's boundary** and run on CPU without a GPU encoder.

**Pre-check logic:** first verify linear separability on the teacher (Sections 6–7). Only then ask whether student features carry enough information to approximate the teacher boundary.

Common student architecture (`StudentMLP`, matching openWakeWord v5 ONNX graph topology so a passing student could slot into an OWW-style runtime):

- `Flatten` (`16×96` → `1536`) → `Linear(1536, H)` → `LayerNorm(H)` → `ReLU` → `Linear(H, H)` → `LayerNorm(H)` → `ReLU` → `Linear(H, 1)` (`logits()`), with `forward()` returning `torch.sigmoid(logits(x))`. Students were exported to ONNX with **sigmoid** probability output — later contributing to threshold saturation pain and motivating raw-logit export for the final window model.

### 8.1 `student_distill_v1.py` — negative result from data scale and clip-identity leakage

Setup and recorded outcome:

- Student features: exact streaming OWW `16×96` windows on an 80 ms grid aligned 1:1 with teacher ticks (`end_off=0`).
- Training scale: only **16 mixed training streams × 160 s (~43 min)** drawn from a small source positive pool (few distinct underlying source clips — exact source clip counts omitted; pool smallness itself was the recorded finding). Hidden sizes `H ∈ {32, 64}`.
- **Clip-identity leakage in internal validation:** internal model selection used streams sharing source clips and acoustic profiles with training streams — teaching the student specific clip fingerprints instead of a transferable phonetic boundary.
- **Recorded v1 result:**

| Metric | Internal validation at q99.9 negative quantile (leaky clip pool) | External evaluation at threshold calibrated to **0 false events on ~3.11 h negative calibration streams** |
|---|---|---|
| Internal validation | **87% synthetic / 62% real** recall — looked promising | — |
| `s2` | — | **0/20** |
| `speaker_b_val` | — | **0/5** |
| `speaker_c_diag` | — | **0/12** |
| `synthetic_val` | — | **~0% recall** |
| Score distributions | — | Student peak scores on `s2` clustered tightly around **~13.5**, **below** negative maxima around **~14.4** — complete overlap |

Lesson recorded: a from-scratch student on OWW features needed far greater data scale and genuine source diversity, and internal validation had to be built from **disjoint source clips and streams**.

### 8.2 `student_distill_v2.py` — 12× stream scale-up with clean disjoint validation, still negative

Stage 2 tested whether v1 failed purely from too little data and leaky internal validation:

**Method and scale (failed distillation experiment):**

- **Streams:** **192 new streams × 160 s** (`192 × 160 s = 30,720 s = 8.53 h ≈ 8.5 h`) plus the original `16` legacy streams added at final refit (**208 refit streams total**). Deterministic seed (`20261228` for stream construction).
- **Stream composition at a general level (no pool source clip counts or mixture ratios listed):** streams mixed synthetic positive utterances (isolated and context-embedded), training-pool real-speech positive clips, training phrase-type near-miss negatives, general synthetic negatives with bare `her`/`mes` syllables excluded, and non-calibration speech negatives over ambient beds of varied types. Held-out stress near-miss phrase types (**13 held-out phrase types**) were asserted identical across metadata files and kept out of fitting. Explicit assertions checked zero overlap between training positive manifests and held-out validation subsets (`s2` and `speaker_b_val` roles) and holdout.
- **Augmentation (general categories only):** reverb, pitch/tempo variation, spectral filtering, gain and noise mixing, and negative-speech level normalization — **exact augmentation recipes and positive mixture proportions for the released final model are outside the scope of this document** (and were not the deciding factor in this negative result, since the teacher representation comparison below isolates the feature ceiling).
- **Teacher targets and student hyperparameter sweep (method):**
  - OWW streaming `16×96` features computed for every stream (`2,000` ticks per 160 s stream); teacher ensemble logits computed on the same tick grid.
  - **Clean disjoint internal validation:** 24 held-out streams (`d2_train_168..191`, `24 × 160 s = 64 min ≈ 1.07 h`), disjoint from fit keys; early warmup rows and guard bands excluded from fitting.
  - **8-config sweep:** `hidden ∈ {32, 96}`, `mode ∈ {"soft", "hybrid"}`, `steps ∈ {10,000, 20,000}`:
    - Soft target: `y_soft = sigmoid((T_teacher - 36.0) / 4.0)` (temperature-scaled teacher logit).
    - `soft` mode trains toward `y_soft` with positive sample weight `clip(sqrt(N / sum(y_soft)), 1, 8)` on positions where target `> 0.5`; `hybrid` additionally forces ground-truth active positive positions to target `1.0` and scales positive weight by `clip(sqrt((1-p)/p), 1, 10)` where `p` is positive-target fraction.
    - Optimizer: `AdamW(lr=2e-3, weight_decay=1e-4)` with cosine annealing to `5%` of initial LR (`1e-4`), batch `1024` with replacement, per-feature std floor `0.05`, sample-weighted BCE averaged per batch.
  - Selection on internal IV using recall at IV negative quantiles `q99.9` (`0.999`) and `q99.95` (`0.9995`) combined with unprotected event counts.
- **Refit, evaluation, export:**
  - Refit best config on all `208` streams for seeds `0` and `1`, also evaluating the mean-logit ensemble (`ens2`).
  - Thresholds from **`calA` negative streams only** (`negval_bg` + `fleurs_test_cont`) at budgets `0.0, 0.1, 0.33, 0.5, 1.0, 2.0` with finite `max+1` candidate handling; reported `negval_nm` stress separately. Evaluated on `synthetic_val`, `s2`, `speaker_b_val`, `speaker_b_train4_diag`, and `speaker_c_diag`.
  - Exported ONNX with first-layer normalization folded into weights (`W' = W/sd`, `b' = b - W @ (mu/sd)`), opset 17, ONNX Runtime parity checked against PyTorch probabilities. TFLite conversion and PyTorch-vs-TFLite parity scripts were also built (`export_v2_tflite.py`, targeting eventual on-device runtime) — never reached production.

**Recorded outcome:**

- Window-KWS research notes state the conclusion directly: **distillation of teacher knowledge into OWW `16×96` features ended in a negative result — the bottleneck is the OWW feature representation, not the capacity of the probe.** The canonical linear check on OWW features (`diag_linear_oww_probe.py`) reinforced this with weak linear separability (linear probe AUCs ~`0.72–0.85`).
- **Transparency note on missing tables:** final numeric v2 refit recall tables (`results_v2.json` / `summary_v2_exact.json` tables) were not preserved in the published evaluation artifacts, so we do **not** quote numeric recall percentages for v2 student refits here — only the recorded negative conclusion, methods, and v1 numbers above (which are recorded).

**What the two experiments together proved:** scaling from `16` to `208` mixed streams (~8.5+ h of dense augmented streams), sweeping MLP widths and soft/hybrid targets and seed ensembles still failed to transfer teacher separation into OWW `16×96` features. Switching the **frontend** from OWW `16×96` embeddings to **Whisper `large-v3-turbo` encoder states** with simple **linear** temporal probes immediately produced clean linear margins — you cannot recover in a student the phonetic information discarded upstream by the feature extractor.

---

## 9. Final approach: WhisperWinKws on exact 2.0 s sliding windows

**Model license and provenance for the shipped model (`hermes-wake-pl`):**

- **Weights license:** model weights (`hermes_win_linear_dyn.onnx`, `weights_folded.npz`) are **released under the MIT license** by the project owner. Companion GitHub code (`hermes-l05g`) is also MIT.
- **Model provenance:** the released Polish linear probe was **trained on a combination of real and synthetic speech**. The final linear probe was trained on real and synthetic speech recordings (positive utterances plus hard/contextual negatives for calibration and evaluation); training recordings are not redistributed. The remainder of this section documents architecture, window geometry, offsets, probe folding, parity rules, and evaluation methodology and metrics.

### 9.1 Exact 2.0 s window geometry and `out[84:88]` slice

All three implementations — offline pipeline (`kws/whisper_win_kws.py`, `win_stream_eval_lib.py`) and online wrapper (`server/whisper_win_kws_wake.py`) — implement the same geometry:

1. **Base tick and step:** tick = **80 ms = 1,280 samples** at 16 kHz; step = **`3` ticks = `3,840` samples = `0.24 s`**.
2. **Window per `B` row `s`:** tick index `j = 3*s`; window covers **25 ticks** (`25 × 1280 = 32,000` samples = **2.0 s**): samples **`[(j - 21) * 1280, (j + 4) * 1280)`**, zero-padded outside available history `[0, total_received)`.
   - Left context before tick `j` start: `21` ticks = **1.68 s**.
   - Tick `j` itself: **0.08 s** (`[j*0.08, (j+1)*0.08)`).
   - Right context after tick `j` end: ticks `j+1, j+2, j+3` = `3` ticks = **0.24 s** inside window (window ends at `(j+4)*0.08`). Check: `1.68 + 0.08 + 0.24 = 2.00 s`.
3. **Log-mel frontend with `padding=0`:** `faster_whisper` feature extractor on the 2.0 s segment → **`(128, 200)`** mel tensor (`32,000 / 160 = 200` mel frames at 10 ms hop, no 30 s zero-padding to 3,000 frames).
4. **Encoder output and frame slice:**
   - Whisper conv stride 2 downsamples `200` mel frames → **`(batch, 100, 1280)`** encoder states at 20 ms/frame.
   - Tick `j` starts `21 × 1280 = 26,880` samples into window = `26,880 / 160 = 168` mel frames = `168 / 2 = 84` encoder frames.
   - One 80 ms tick = 8 mel frames = **4 encoder frames** → slice **`out[84:88]`** (indices 84, 85, 86, 87).
   - **`B_s = mean(out[84:88], axis=0)`** → 1,280-d float32 vector. Window KWS `B` rows are computed on **2.0 s local windows** (not extracted from 30 s encodings as in `teacher-v2`), so the probe head was fitted specifically on window-KWS `B` features rather than reusing `teacher-v2` weights.
5. **Why no 30 s mel padding here, while ASR decoding needs it (Section 11.4):** Whisper's **decoder** relies on 30 s cross-attention positional/timestamp structure (`1,500` frames) — truncating mel caused WER blowup (`5.15%` → `21.9%` / `40.4%`). KWS uses **encoder hidden states only** on a fixed `(128, 200)` input and fixed window-relative indices `84:88` — no decoder or timestamp tokens, identical relative geometry offline and online, proven bit-identical in parity tests.
6. **Probe offsets and row label time:**
   - Selected offsets **`offs = [-4, -3, -2, -1, 0, 1, 2]`** (`mid7`) → `7 × 1280 = 8,960` features: row `r` concatenates `B_{r+off}`. Offline `window_features` clips indices to `[0, n-1]`; online wrapper clips negative indices at `0` and scores row `r` only after `r + max_off < _next_b` so upper indices are already computed (never need upper clipping in steady state).
   - Nominal row label/hit time in evaluation scripts: **`t_r = (3*r + 1) * 0.08` s** (`0.24*r + 0.08` — end of base tick `3r`).
   - **Algorithmic latency math (computed estimate from code geometry, not a stopwatch measurement):**
     - `B_{r+2}` (`max_off = +2`) averages tick `3r + 6`, whose audio spans **`t_r + 0.40 s` to `t_r + 0.48 s`**; its full 2.0 s window ends at **`t_r + 0.72 s`** (`0.24 s` window right context included). Group of 8 containing index `r+2` is encoded only when audio reaches that window end.
     - Because `_next_b` advances in multiples of `8`, scoring row `r` (loop guard `r + max_off < _next_b`) waits for `_next_b = 8 * ceil((r + max_off + 1)/8)` — **0 to 7 extra row positions** beyond strict `B_{r+2}` availability (`0–1.68 s`, uniform-phase average `3.5` rows ≈ **`0.84 s`**). One group GPU encode takes measured `~0.30 s`.
     - **Computed latency estimate from `t_r`:** roughly **`~0.72–2.70 s`** depending on group phase (`0.72 s` + `0–1.68 s` + `~0.30 s`), with a uniform-phase model midpoint of **`0.72 + 0.84 + 0.30 = 1.86 s`** — explicitly a **computed estimate**, since end-to-end reaction-time percentiles were not measured by a stopwatch benchmark. Output grid step is `0.24 s`.

### 9.2 Label-handling lesson: context-embedded positives must be labelled and protected as positives

Earlier continuous stream builders placed **context-embedded positive examples** (wake word inside short phrases, as distinct from isolated single-word utterances) as a distinct placement category. An inherited label helper from the isolated-word teacher probe only recognized isolated positive categories.

Consequence in the early window-KWS pilot: context-embedded positive placements fell through the positive branch and were treated as **label `0` (negative)** wherever outside other guard bands, and were **not** included in the positive protection mask. In hard-label BCE fitting, that explicitly taught the probe to reject the wake word inside natural phrases.

**Fix applied in final probe pipeline:** one shared positive-category set covering isolated positive and context-embedded positive placements, used **identically** by:

1. positive label generation (with surrounding guard/ignore bands excluded from the loss), and
2. the evaluation **protection mask** (so neighborhoods of all positive placements are masked out of negative event counts).

Keep this principle in any custom wake-word training: **never maintain two separate hardcoded positive-kind lists** — one for labels and one for masks — and for multi-word phrases prefer **word-level alignment timestamps** over whole-phrase energy bounds so label bands bracket the wake word itself rather than trailing phrase syllables.

### 9.3 Probe fit, `offs` selection on disjoint IV, and folded linear ensemble

Full fit procedure (historical subcommand `fit_full`; shipped `kws/whisper_win_kws.py` accepts both `fit` and `fit_full` with `--n-d2-fit 48`, `--n-d2-iv 16`, `--work-dir` options — see [`kws/README.md`](../kws/README.md)):

- **Fit pool vs IV pool separation:**
  - **Fit set: `64` streams** (`48` newer mixed streams `d2_train_000..047` + `16` earlier probe training streams).
  - **Disjoint IV set: `16` streams** (`d2_train_048..063`) — used **only** to select temporal `offs`. Crucially, these IV streams were **also excluded from the final probe refit** (final fit stayed on the 64 fit streams), and never touched for threshold calibration.
  - Guard bands and initial warmup rows (first `6` rows) were excluded from fitting so negative temporal offsets are not dominated by boundary-clipped row-0 duplicates.
- **Selection metric for `offs`:** recall on primary isolated positive placements at the **q99.9 quantile of IV unprotected negative scores** (`hr / tr`); reported table also includes all-positive recall (including context-embedded placements). Strict `>` comparison kept ties on the earlier candidate.

Recorded `offs_selection` numbers (verified from `results_win_kws.json` `offs_selection` and confirmed in `kws/README.md`):

| Candidate | `offs` | IV all-positive recall @ q99.9 | IV primary positive recall @ q99.9 (**selection metric**) | IV all-positive recall @ q99.99 |
|---|---|---:|---:|---:|
| `back6` | `[-5, -4, -3, -2, -1, 0]` | `0.581` (`190/327`) | `154/263` (computed `0.5856`, `58.56%`) | `0.2661` (`87/327`) |
| **`mid7` (selected)** | **`[-4, -3, -2, -1, 0, 1, 2]`** | **`0.6789` (`222/327`)** | **`177/263` (computed `0.6730`, `67.30%` — highest)** | **`0.3884` (`127/327`)** |
| `center7` | `[-3, -2, -1, 0, 1, 2, 3]` | `0.6667` (`218/327`) | `174/263` (computed `0.6616`, `66.16%`) | `0.3792` (`124/327`) |

**Prior exploratory exposure disclosure (required context for `s2` metrics):** earlier exploratory offset variants had been inspected against `s2` diagnostics during pilot work before the clean IV-only selection script was finalized. Final `mid7` selection itself used only disjoint IV `d2_train_048..063`, but **`s2` was not a pristine never-inspected holdout** — hence preserving and running the locked 30 s holdout once at the very end. Everywhere `s2` appears, read it with the gloss *"inspected during earlier exploration — not a pristine holdout"*.

**Probe training and algebraic 3-seed fold:**

- With `mid7` selected, trained **3 linear probes** on the 64 fit streams with `wd = 0.01`, `lr = 0.005`, `epochs = 10`, `pos_weight = sqrt(neg/pos)` (seed `0, 1, 2` each), feature standardization `(x - mu)/sd` with std floor `0.03`.
- Fold standardization into raw-feature linear weights per model, then average across seeds:
  - `w_raw = w_n / sd`
  - `b_raw = b_n - sum(mu * (w_n / sd))`
  - `w = mean_s(w_raw_s)`, `b = mean_s(b_raw_s)` → single linear map **`score(x) = x @ w + b`** on unstandardized 8,960-d float32 concatenated features (`score_folded` does `float32` matmul + bias). Average of linear functions is exactly linear — no ensemble network needed at inference.
- Verified directly on published model files in `hf/hermes-wake-pl/` (computed by us — Section 13):
  - `weights_folded.npz` holds `w` `(8960,)` float32, `b` scalar **`-4.136007308959961`**, and `offs` `[-4, -3, -2, -1, 0, 1, 2]`.
  - ONNX `lin.weight` matches `weights_folded.npz` `w` with **max abs difference `0.0`**; `‖w‖₂ ≈ 16.94` and `max|w| ≈ 1.13` (computed).

### 9.4 Raw logits instead of sigmoid thresholds — and stale parity fields explained

Why raw logit thresholds:

- At `T ≈ 12.8`, sigmoid slope `p(1-p) ≈ 2.74e-6` per logit unit — a meaningful **`0.1` logit difference** changes probability by only **`~2.7e-7`**, only a few float32 steps below `1.0`. Earlier teacher logit thresholds (`37.24–42.52`) map to sigmoid **`1.0` even in float64** (`1 - p ≈ 4e-19` below float64 epsilon). Raw logits preserve exact score ordering and threshold precision.
- Computed sigmoid equivalents (computed via `math.exp` float64 and numpy `float32` sigmoid):

| Raw logit threshold `T` | Sigmoid (float64 computed) | Sigmoid (`float32` computed) |
|---:|---:|---:|
| `10.738729476928711` | `0.9999783120` | `0.9999783039` |
| `11.79725170135498` | `0.9999924748` | `0.9999924898` |
| **`12.79725170135498`** (deployed) | **`0.9999972316`** | `0.9999972582` |

**Explaining the historical metadata fields `fold_parity_max_abs: 35.2` and `onnx_parity_max_abs: 1.0`:**

The archived `results_win_kws.json` (also present at time of check in `hf/hermes-wake-pl/eval/results_win_kws.json`) carries `"fold_parity_max_abs": 35.20003128051758` and `"onnx_parity_max_abs": 1.0` alongside `"score_type": "logit"` and `"onnx_logit_parity_note"`. Do **not** read those two fields as evidence of broken logit parity — they came from two specific pre-fix checks (also explained in [`kws/README.md`](../kws/README.md) §5 Step 6):

1. **`fold_parity_max_abs: 35.2` was a test-harness input-normalization bug, not a folding error.** `fold_ensemble` bakes `(x - mu)/sd` into raw-feature `(w_raw, b_raw)` for `score_folded(X, w, b)` on **raw** `X`. The original check compared that against `m(X)` — calling the model's `forward` directly on **raw** `X`, when `forward` expects **already standardized** input (normalization lives in helper `score_features`, outside `forward`). Comparing raw-input `forward` output against standardized fold math produced `~35.2`.
   - Cleaned public `kws/whisper_win_kws.py` fixes the check to compare `score_folded(X[:512], w, b)` against `mean_i(score_features(m_i, X[:512]))` (properly normalized) and **raises if difference `>= 1e-3`** (normally `~1e-5`).
2. **`onnx_parity_max_abs: 1.0` was left over from an earlier sigmoid-head export block** before ONNX was re-exported as raw linear output. Cleaned public `kws/export_win_onnx.py` exports raw linear (`nn.Linear(8960, 1)` + `squeeze`, no sigmoid, `dynamo=False`, opset 17, IR 8 — matching released ONNX node layout) and **asserts real ONNX Runtime vs `X @ w + b` parity `< 1e-4`**.

We verified the **actual released model files** in this repository directly rather than trusting metadata fields (Section 13 gives exact reproduced commands/values):

- ONNX graph has nodes **`Gemm`**, **`Constant`**, **`Squeeze`** — **no `Sigmoid` node** — input `features` `['batch', 8960]`, output `score` `['batch']`, IR `8`, opset `17`.
- ONNX weights match `weights_folded.npz` with **max abs difference `0.0`**; bias `-4.136007308959961`.
- Across all **7** matching `scores_*.npy` (numpy reference logits) and `onnx_scores_*.npy` (ONNX CPU logits) pairs in published `eval/scores/`, maximum absolute logit difference ranges only from **`7.629e-6` to `2.670e-5`** (computed).
- Running `neg_threshold_exact` binary search **on the published ONNX `calA` score arrays** reproduces **all six** `T_logit_exact` values (`12.79725170135498`, `11.79725170135498`, `10.738729476928711`) **bit-for-bit**.

Lesson: when re-exporting a model with a new output head, update or delete stale summary parity fields and verify graph `op_type` lists programmatically. For verifying a downloaded model as a user, run `python3 kws/verify_model.py --model-dir <dir>` (offline checks of integrity, interface, linearity/no-sigmoid, and ONNX-vs-`X @ w + b` parity).

### 9.5 Critical parity discovery: CTranslate2 `int8` batch-dependent GEMM (`encode_bs=8`)

One of the highest-value engineering findings in the project:

- CTranslate2 `int8` selects **different GEMM kernels depending on batch size `B`**. Encoding windows one at a time (`B = 1`) vs in a batch of `8` (`B = 8`) gave encoder `B` feature vectors differing by recorded **cosine similarity `~0.97–0.996`** and **max absolute feature difference `~0.9`**.
- Because the folded linear weight norm is `‖w‖ ≈ 16.9`, feature perturbations of that size shift logits by **whole logit units** — while our 0-event threshold sits only `1.0` logit above calibration maximum (`12.797` vs `11.797`). Encoding online with a different batch size or non-multiple-of-8 phase would invalidate the calibrated threshold.
- Offline features were encoded in `bs = 8` batches from row `0`. Online `WhisperWinKwsWake` reproduces exact alignment:
  - `_next_b` starts at `0` and advances **only by `encode_bs` (8)** after encoding full groups.
  - Group `k0` encoded only once `_received >= (STEP_TICKS * (k0 + encode_bs - 1) + 4) * SAMPLES_PER_TICK` samples have arrived — i.e., audio covers the end of the newest window in the group (`(3*(k0+7) + 4)*0.08` s for `bs=8`).
  - Probe row `r` scored only once `_next_r + max_off < _next_b` (all needed `B_{r+off}` computed).
  - Result: groups are always indices `0–7, 8–15, 16–23, …` — identical to offline `range(0, n_rows, 8)` complete groups (trailing partial group at file end not used for steady-state scoring; parity test compares boundary-safe rows inside full-group coverage).
- **Measured parity results:**
  - Aligned groups of 8 processed at `bs=8` are **bit-identical** to offline `B` (`max abs diff = 0.0`).
  - Public `kws/test_win_kws_streaming.py` verifies online `WhisperWinKwsWake.feed()` on random irregular PCM chunks (with `reset()` calls) vs fixed 80 ms feeds, and online features vs offline `encode_b_matrix` on covered rows — asserts `< 1e-4` and recorded `max input diff = 0.0` / online-vs-offline `0.0` on CUDA int8 `bs=8` (see [`kws/README.md`](../kws/README.md) Step 7).
  - Runtime streaming test passes a huge dummy threshold (default `1e9` in parity script) so cooldown suppression never hides feature rows during feature comparison.
- **Operational rule:** changing `encode_bs` invalidates `T_logit_exact`. Cleaned bridge allows `HERMES_SPEAKER_KWS_ENCODE_BS` but prints a prominent warning if it differs from `8`. Standalone reference scorer `kws/score_wav.py` pads any trailing partial group by repeating the last window to batch size 8 and discarding padded outputs so batch shape stays 8 at stream/file tail (while offline full groups align identically — documented in `kws/README.md` §1). Also keep `device=cuda`, `compute_type=int8` for threshold parity: CPU/float32 features are **not** bit-identical to CUDA int8 (scorer warns on non-default device/compute).

### 9.6 Ring buffer size and `feed()` chunk normalization

- Socket receiver uses `reader.read1(65536)` on mono S16 bytes → a single `push` can deliver up to `65,536` bytes = `32,768` samples = **`2.048 s`** of audio in one burst (TCP/Wi-Fi and Python scheduling dependent).
- With `async_feed=True`, socket thread enqueues faster than background KWS worker runs mel + GPU encode (~0.30 s per group), so by the time worker encodes group `k0`, `_received` has advanced beyond group minimum.
- History required by group `k0` (`8` rows `k0 … k0+7`): oldest window start sample `(3*k0 - 21)*1280`; newest required window end sample `(3*(k0+7) + 4)*1280 = (3*k0 + 25)*1280`. Span between them = `(25 - (-21)) * 1280 = 46 × 1280 = 58,880` samples = **`3.68 s`**.
- A **4 s ring** had only **`0.32 s`** of margin beyond `3.68 s` — easily exceeded by socket bursts and queue delay, letting wrapped-around future samples overwrite oldest window samples before `_slice_samples` read them. Fix: **16 s ring** (`WIN_SAMPLES * 8 = 256,000` float32 samples = 1 MiB) and `feed()` splitting input into **≤8,192-byte (4,096-sample = `0.256 s`)** slices (and buffering trailing odd bytes in `_partial_byte` for byte-exact int16 framing) so socket read sizes never change ring write cadence or group alignment.

### 9.7 Calibration, IV selection, stress stream, frozen corpus, and holdout — strictly separated roles

Four distinct data roles in the final model protocol (protocol separation kept explicit; positive training audio provenance is only the provenance statement at the start of Section 9):

| Role / pool | Size and composition (negative sets given with full numbers) | Used for | Never used for |
|---|---|---|---|
| **Fit** | **`64` fit streams** (`48` from `d2_train_000..047` + `16` earlier probe streams) | Fitting 3 linear probe seeds on positive/guard-masked labels (linear BCE) | Threshold selection or IV `offs` choice |
| **IV (`offs` selection)** | **`16` disjoint streams** `d2_train_048..063` (never in fit) | Selecting `mid7` offsets via IV positive recall at IV negative q99.9 | Final probe weight fit (excluded from final refit) and threshold calibration |
| **`calA` (threshold calibration)** | `negval_bg` (**`1 h`** background negative stream; `15,000` rows on 0.24 s grid = `1.000 h`) + `fleurs_test_cont` (**`2.1 h`** continuous FLEURS `test` negative speech; `31,501` rows = `2.10007 h` grid; nominal `2.1139 h` in some helpers) → grid total **`3.10007 h`** (`calA_hours` exact `3.1000666666666667`) | Selecting locked `T_logit_exact` values for pre-registered budgets using **negative-only** event counts (`cooldown = 9` rows = `2.16 s`) | Probe fitting or `offs` selection |
| **Near-miss stress** (`negval_nm`) | **`1.0 h`** grid (`15,000` rows), background + roughly **`~680`** placements of **held-out near-miss phrase types** | Reported **separately** at `calA` thresholds (`nm_stress_ev`, `nm_stress_per_h`) | **Never** passed to `neg_threshold_exact` (excluded from `calA` thresholds) |
| **Frozen negative corpus** | FLEURS `train` (`fleurs_train`, **2,841 WAVs, `9.1799 h`** — exact `9.1798833 h`) + AudioSet frozen negative mirror (**`348` clips, `0.9584 h`** — exact `0.958414 h`) = **3,189 files, `10.1383 h`** clip-only hours (exact `10.138297 h`). **FLEURS `google/fleurs` is CC BY 4.0** | **One-shot negative-only confirmation** after model and thresholds locked on `calA`; thresholds passed verbatim via `--thresh` | Any training, checkpoint selection, or threshold adjustment |
| **Locked 30 s holdout** | **25 locked files** (one 30 s stereo recording + channel WAVs and derivative segment/metadata files; SHA-256 lock plus byte-copy guard) | **One-shot final sanity check**, run **last** after frozen confirmation and complete model + threshold lock | Everything before final run; outputs never used to re-select or tune |

**`neg_threshold_exact` mechanics and why three budgets share one threshold:**

- Allowed integer event count: `max_events = floor(budget_per_h * hours + 1e-9)` with `hours = (len(sc_bg) + len(sc_ft)) * 0.24 / 3600 = 3.1000667 h`; events counted separately per negative stream with `cooldown = 9` rows and summed.
- Candidates: `np.unique` of all `sc_bg` scores, `sc_ft` scores, plus one synthetic candidate `max(sc_bg.max(), sc_ft.max()) + 1.0`. Binary search ascending candidates for smallest `T` where `event_count(sc_bg, T, 9) + event_count(sc_ft, T, 9) <= max_events`.
- On `3.10007 h`, budgets `0.0`, `0.05`, and `0.1` all yield `max_events = floor(budget * 3.10007) = 0` (any budget `< 1/3.10007 = 0.3226/h` permits 0 events).
- At `T = max_observed = 11.79725170135498` there is still **1 event** (its own maximum point → `0.32257/h`); the smallest candidate **strictly above** `11.79725170135498` in the unique candidate set is the synthetic `max + 1.0` candidate (no observed score lay between `11.79725` and `12.79725`). Hence exact `T = 11.79725170135498 + 1.0 = 12.79725170135498` for all three zero-event budgets.

**Frozen scoring details** (`kws/eval_frozen_win.py`; cleaned public script behavior documented in `kws/README.md` Step 8):

- Asserts expected default file counts (`2,841` FLEURS `train` WAVs and `348` AudioSet files by default; CLI `--expected-*-count` options for custom corpora); calls holdout lock verification; applies `--thresh` thresholds verbatim.
- Decodes files to 16 kHz mono float32 and concatenates into ~`1,800 s` (30 min) blocks with **`0.2 s`** digital silence gaps between clips; encodes `B` per block with `bs = 8` (default), scores ONNX on CPU, sums `event_count` **per block** (cooldown resets across block boundaries, reflected in published scoring conventions).
- Hours accounting in published JSON: `hours_by_source` = sum of decoded source clip durations **excluding** inserted gaps (`9.1798833 h` + `0.9584141 h` = **`10.1382974 h`**) — denominator for `events_per_h` and `all_frozen.events_per_h`. Cleaned evaluator also reports block-duration hours (including gaps) and row-array hours so alternative denominators are transparent. We also computed approximate row-grid hours including gaps from saved array lengths (`~10.32 h`); official reported rates below use `10.138297 h` as published.

**Holdout protocol guarantees (public `kws/eval_holdout_win.py` and `kws/README.md` Step 9):**

- Runs **only after** frozen step and final lock; verifies every file in `--lock-file` against recorded size and SHA-256 and verifies scored channel WAVs match locked hashes; refuses overwrite without explicit `--force`; strips local `path` strings from written JSON metadata.
- Reports both counting conventions in `channels` (`n_events_cooldown_event_count` production semantics and legacy interval envelope fields), with row label times `t = (3*r + 1)*0.08` s and envelope interval bounds `[t_first - 0.08, t_last]`. Published artifact JSON linked below preserves the original recorded fields; we also computed production `event_count` directly from the published score arrays (next section).

### 9.8 Full results

Sources for metric tables below: published JSONs [`results_win_kws.json`](../hf/hermes-wake-pl/eval/results_win_kws.json), [`frozen_10h_win_kws_v1.json`](../hf/hermes-wake-pl/eval/frozen_10h_win_kws_v1.json), and [`holdout_eval_win_kws_v1_locked_final.json`](../hf/hermes-wake-pl/eval/holdout_eval_win_kws_v1_locked_final.json) plus score arrays in `hf/hermes-wake-pl/eval/scores/`, cross-checked by our own Python computation (Section 13). Subset IDs `s2`, `speaker_b_val`, `speaker_b_train4_diag`, `speaker_c_diag` and `synthetic_val` match `results_win_kws.json` `tables` keys.

#### Table A — `calA` budgets and evaluation recalls (verbatim JSON values; percentages and dB-free arithmetic computed)

`T` thresholds in `results_win_kws.json` `tables` (`score_type: "logit"`); cooldown `9` rows (`2.16 s`). Note `results_win_kws.json` includes `0.33` and `0.5` identical rows (`floor` event budget `1` for both).

| Budget(s) on `calA` | `T_logit_exact` (raw logit) | `calA` events bg / FLEURS `test` | `calA` FA/h (`3.10007 h`) | Near-miss stress (`negval_nm`, `1.0 h`) | `synthetic_val` recall (of `1,000`) | `synthetic_val` unprotected bg events/h | `s2` (of 20) | `speaker_b_val` (of 5) | `speaker_b_train4_diag` (of 4) | `speaker_c_diag` (of 12) |
|---|---|---|---:|---|---:|---:|---:|---:|---:|---:|
| `0.0`, `0.05`, `0.1` | **`12.79725170135498`** | `0 / 0` | **`0.0`** | **2 events (`2.0/h`)** | **`960/1000` (96.0%)** | `0.0` | **`19/20` (95%)** | `4/5` (80%) | `4/4` | `9/12` (75%) |
| `0.33`, `0.5` | **`11.79725170135498`** | `1 / 0` | **`0.32257`** | `5` events (`5.0/h`) | `967/1000` (96.7%) | `0.0` | `19/20` (95%) | `4/5` (80%) | `4/4` | `10/12` (83.3%) |
| `1.0` | **`10.738729476928711`** | `3 / 0` | **`0.96772`** | `5` events (`5.0/h`) | `978/1000` (97.8%) | **`3.786`** | `20/20` (100%) | `4/5` (80%) | `4/4` | `11/12` (91.7%) |

Gloss reminder for columns above: `s2` = real-speech validation subset A (inspected during earlier exploration — not a pristine holdout); `speaker_b_val` = real-speech held-out validation subset B; `speaker_b_train4_diag` = small diagnostic subset, not held out; `speaker_c_diag` = diagnostic subset, not held out.

**Score distribution cross-section from published ONNX score arrays in `hf/hermes-wake-pl/eval/scores/` (computed by us from published `.npy` files):**

| Stream (label) | Rows | Grid duration (`rows × 0.24 s`) | Maximum logit | 99.9th percentile logit (computed) | 99.99th percentile logit (computed) |
|---|---:|---:|---:|---:|---:|
| `negval_bg` (background calibration negative) | 15,000 | `1.000 h` | **`11.797252`** | `7.172` | `10.813` |
| `fleurs_test_cont` (FLEURS `test` calibration speech) | 31,501 | `2.10007 h` | **`8.392984`** | `4.986` | `7.471` |
| `negval_nm` (near-miss stress negative) | 15,000 | `1.000 h` | **`17.011452`** | `9.755` | `14.452` |
| `synthetic_val` (synthetic validation stream) | 15,480 | `1.032 h` | **`66.367973`** | `58.701` | `64.422` |
| `s2` (real-speech subset A score stream — published array `val_real_a`) | 125 | `30.0 s` | **`33.532745`** | `32.981` | `33.478` |
| Real-speech stream for `speaker_b_val`/`speaker_b_train4_diag` source array | 125 | `30.0 s` | **`33.236687`** | `32.914` | `33.204` |
| Real-speech stream for `speaker_c_diag` source array | 125 | `30.0 s` | **`41.193840`** | `40.115` | `41.086` |

What these distributions explain:

- On continuous FLEURS `test` Polish speech, scores peak at only **`8.39`** — far below `T = 12.797` (and below `11.797`). Ordinary read Polish speech triggers essentially nothing.
- Highest natural calibration pressure comes from **AudioSet background sound events** (`max 11.797`) and **near-miss phrases** (`max 17.011`).
- Lowering threshold from `12.797` to `11.797` gives **zero** additional `s2` hits (`19/20` unchanged) and **zero** additional `speaker_b_val` hits (`4/5` unchanged), while adding `1` `calA` background event (`0 → 0.32257/h`) and pushing near-miss stress from `2` to `5` events/h. The only recall improvements at `11.797` are on diagnostic/non-held-out and synthetic streams (`speaker_c_diag` `9/12 → 10/12`, `synthetic_val` `960 → 967/1000`). That is why `12.797` is the better default trade for false-alarm control.

#### Table B — Frozen 10.1383 h negative corpus (verbatim published JSON, thresholds never tuned on frozen)

Source hours: `fleurs_train` `9.1798833 h` (`2,841` WAVs, FLEURS **CC BY 4.0**), `audioset_frozen` `0.9584141 h` (`348` clips), total **`10.1382974 h`** (`~10.1383 h`). Cooldown `9` rows = `2.16 s`; model and thresholds frozen before running.

| Locked `calA` threshold `T` | FLEURS `train` events (rate/h) | FLEURS `train` max score | AudioSet frozen events (rate/h) | AudioSet frozen max score | Total frozen events | **All frozen FA/h** |
|---|---:|---:|---:|---:|---:|---:|
| **`12.79725170135498`** (deployed `T`, `calA` 0-event budget) | **2** (`0.21787/h`) | **`17.7822`** | **0** (`0.0/h`) | `10.8927` | **2** | **`0.19727` (`~0.197/h`)** |
| `11.79725170135498` (`calA` `0.33`/`0.5` budgets) | `4` (`0.43574/h`) | `17.7822` | `0` (`0.0/h`) | `10.8927` | `4` | `0.39454` |
| `10.738729476928711` (`calA` `1.0` budget) | `5` (`0.54467/h`) | `17.7822` | `1` (`1.04339/h`) | `10.8927` | `6` | `0.59182` |

Exact Poisson interval for deployed threshold (`k = 2` events over `T_obs = 10.1382974 h`; **computed** via exact Poisson CDF inversion):

- Two-sided central 95% CI: **`[0.023891, 0.712614]` events/h** (rounded **`[0.0239, 0.7126]`/h**; corresponds to expected-count interval `≈ [0.242, 7.225]` events). One-sided 95% upper bound: **`0.620991/h`** (`~0.621/h`).
- Interpretation:
  - Point estimate `0.19727/h` **fails** the `<0.1/h` production gate.
  - With only 2 events observed, the true rate is only loosely bounded (`0.0239–0.7126/h`) — cannot claim tight certainty either way from 10.14 h alone.
  - **Domain/split tail effect:** AudioSet max stayed `10.8927` (between `10.73873` and `11.79725`, explaining why AudioSet has 0 events at the top two thresholds and 1 at the lowest). All 2 frozen events at deployed threshold came from FLEURS **`train`** speech with max **`17.7822`**, whereas `calA` FLEURS **`test`** speech peaked at only **`8.393`**. Different official FLEURS splits (`train` vs `test`) contain different phonetic material; `3.10 h` of calibration speech simply did not sample that upper tail — and `0` events on `3.10 h` had a two-sided 95% CI upper bound of **`1.19/h`** anyway (Section 12.10). Notice also `17.78` on two frozen negative utterances is comparable to some real positive peak logits — lowering KWS threshold to catch embedded mid-sentence occurrences (`8.36`–`12.14`) would cross many negative speech peaks.

#### Locked 30 s holdout results — both counting conventions, exact numbers

Published artifact: [`holdout_eval_win_kws_v1_locked_final.json`](../hf/hermes-wake-pl/eval/holdout_eval_win_kws_v1_locked_final.json) (`locked_files_count: 25`, `thresh: 12.79725170135498`, `score_type: "logit"`), plus published score arrays `holdout_ch0_scores.npy` and `holdout_ch1_scores.npy` in `hf/hermes-wake-pl/eval/scores/` (all verified by us on those published files — Section 13).

Context for interpreting this evaluation, stated plainly: **this is one recorded 30 s session; segment labels in metadata are Whisper ASR outputs, not human-verified transcripts; it is a single-session sanity check, not a multi-speaker benchmark.**

**1. Recorded JSON summary fields and legacy chained interval envelopes:**

| Channel | `n_rows` | `duration_s` | `max_score` | `p99_score` | `n_event_clusters_cooldown2.16s` (legacy chained envelopes) | `event_intervals_row_t_s` (s) |
|---|---:|---:|---:|---:|---:|---|
| `ch0` (deployment channel) | 125 | `30.0` | **`42.5238`** | `29.2058` | **3** | `[[1.68, 2.0], [4.08, 4.64], [8.4, 13.28]]` |
| `ch1` (second channel) | 125 | `30.0` | **`50.326`** | `35.5571` | **3** | `[[1.68, 2.0], [4.08, 4.64], [8.4, 13.04]]` |

**2. Production online `event_count` semantics (computed by us on published arrays — matches cleaned evaluator `n_events_cooldown_event_count` documented in `kws/README.md` Step 9):**

In online `WhisperWinKwsWake` and `event_count`, cooldown is measured from the **last counted event**: `_last_event_row` updates **only** on emitted hits. Running that exact loop (`cooldown = 9` rows = `2.16 s`, `T = 12.79725170135498`) on the published holdout score arrays gives **`5` events per channel** — **one inside each of the 5 ASR-labelled `"Hermes"` segments and `0` on non-target segments**.

| Production event # | Row index `r` | Tick start `(3r)*0.08` (s) | Row label time `(3r+1)*0.08` (s) | `ch0` first-crossing logit | `ch1` first-crossing logit | Containing segment span (ASR label) |
|---:|---:|---:|---:|---:|---:|---|
| 1 | 7 | `1.68` | `1.76` | `16.9131` | `24.0821` | `[1.55, 2.06]` (`Hermes`) |
| 2 | 17 | `4.08` | `4.16` | `27.8282` | `33.3961` | `[4.04, 4.60]` (`Hermes`) |
| 3 | 35 | `8.40` | `8.48` | `27.4948` | `31.4422` | `[8.31, 8.99]` (`Hermes`) |
| 4 | 44 | `10.56` | `10.64` | `22.8584` | `30.5374` | `[10.26, 11.09]` (`Hermes`) |
| 5 | 53 | `12.72` | `12.80` | `25.6007` | `21.5515` | `[12.70, 13.00]` (`Hermes`) |

**Why 5 production events vs 3 legacy envelopes (wall-clock envelope-bridging explanation):**

- Legacy interval builder extended the envelope's last-row index on **every** above-threshold row (`intervals[-1][2] = idx`), merging rows whose gap to the **previous above-threshold row** was `< 9` rows.
- There are **13 rows above `T` on `ch0`** at label times `[1.76, 2.00, 4.16, 4.40, 4.64, 8.48, 8.72, 8.96, 10.64, 10.88, 12.80, 13.04, 13.28]` s (and **13 on `ch1`**: `[1.76, 2.00, 4.16, 4.40, 4.64, 8.48, 8.72, 8.96, 10.64, 10.88, 11.12, 12.80, 13.04]`).
- After counting production event 3 at row `35` (`8.48 s`), row `44` (`10.64 s`) is `44 - 35 = 9` rows away — **exactly `2.16 s` cooldown (`>= 9`)**, so production `event_count` counts it as a **new** event. Legacy envelope grouping had bridged across intermediate above rows up to row `40` (`8.96 s`), so gap `8.96 → 10.64` was only `1.68 s` (`< 2.16 s`) and merged them. Same bridging merged row `53` (`12.80`) after intermediate rows at `12.80`/`10.88` (`10.88 → 12.80` gap `1.92 s` between utterance bursts, bridged by intermediate above-threshold rows). Result: legacy display envelopes span `[8.40, 13.28]` (ch0) and `[8.40, 13.04]` (ch1), whereas production trigger counting emits 5 separate events. Under **both** conventions there are **zero false events on non-target segments** in this 30 s recording. In the live bridge, `clear()`/`flush()` also resets cooldown on state transitions.

**3. Segment-level score separation (computed on published arrays):**

The JSON `segments_json_metadata` lists **20** energy-segmented spans with ASR `text` labels; **5** have `text == "Hermes"` (`1.55–2.06`, `4.04–4.60`, `8.31–8.99`, `10.26–11.09`, `12.70–13.00` s). Taking `max(p[i])` over rows with label time `t_i` strictly inside `[start, end]`:

- **5 `"Hermes"`-labelled segments:** `ch0` maxima **`16.9131, 42.5238, 28.5957, 22.8584, 25.6007`** (all `5/5 ≥ T`, minimum `16.9131`); `ch1` maxima **`24.0821, 50.3260, 31.4422, 30.5374, 21.5515`** (all `5/5 ≥ T`, minimum `21.5515`).
- **15 other segments** (segments labelled with non-target words or Whisper hallucination strings on non-target audio): maximum inside exact `[start, end]` span is **`3.0423`** on `ch0` and **`2.6853`** on `ch1` — i.e., non-target max logits **`≤3.05` ch0 and `≤2.69` ch1** (rounded conservative bounds), far below target segment minima **`≥16.91` ch0 and `≥21.55` ch1**.
- Margin on `ch0` between lowest target segment max (`16.9131`) and highest non-target segment max (`3.0423`) is **`13.87` logit units** (computed). (Using wide overlapping hit windows such as `[end - 0.75, end + 0.35]` blends neighboring close utterances into each other's windows; strict `[start, end]` avoids window bleed — we state exact masks used.)

**4. Statistical meaning of 0 non-target detections in 30 s:**

`30 s = 0.008333 h`. Even with **zero non-target false detections**, exact Poisson statistics give a two-sided 95% upper confidence bound of **`~443/h`** (exact computed `442.67/h`) and a one-sided 95% upper bound of **`359.5/h`** (`359.49/h`) — see Section 12.10 formulas. A 30 s holdout validates presence of clean separation on that clip, **never** an hourly false-accept rate. Only the 10.14 h frozen run measured hourly negative rate (`0.19727/h`).

---

## 10. Honest limitations of the final model and how the bridge compensates

### 10.1 What still did not pass

1. **Frozen `<0.1 FA/h` gate failed:** `0.19727 FA/h` (2 events in `10.1383 h` clip-only negative hours, both on FLEURS `train` speech with max score `17.7822`). `calA` `0` events on `3.10 h` only bounded rate to `< 1.19/h` (two-sided 95% upper) — small-sample zero-count optimism caught up on the larger frozen set, which is why frozen thresholds must never be retuned after seeing frozen results.
2. **Near-miss stress remains elevated:** **2 events in `1.0 h` (`2.0/h`)** on `negval_nm` at `T = 12.797` (`5/h` at `11.797`; `teacher-v2` had `7/h` at its zero-`calA` setting — real progress from 7/h to 2/h, still not zero). Stress stream density is high (~`680` held-out near-miss placements/h, far denser than natural minimal-pair occurrence), so it is a stress metric, not a natural-speech FA estimate.
3. **Embedded mid-sentence wake words missed by KWS at safe threshold:** continuous unpaused mid-sentence "Hermes" examples scored logits **`8.36`** and **`12.14`**, both `< 12.79725`. Lowering threshold below background max `11.80` or frozen FLEURS `train` max `17.78` would unleash false positives.
4. **Limited real-speech evaluation coverage and small subset sizes (no broad generalization claim):**
   - Real-speech results come from small fixed evaluation subsets with mixed independence status — not a broad benchmark across many speakers or ages:
     - **`s2`:** `19/20` (`20` utterances) — real-speech validation subset A; **inspected during earlier exploration — not a pristine holdout**.
     - **`speaker_b_val`:** `4/5` at all three tested thresholds (`5` utterances) — real-speech held-out validation subset B; tiny 5-utterance sample size.
     - **`speaker_b_train4_diag`:** `4/4` (`4` utterances) — **small diagnostic subset, not held out**.
     - **`speaker_c_diag`:** `9/12` at `12.79725` (`10/12` at `11.79725`, `11/12` at `10.73873`) — **diagnostic subset, not held out**.
   - Performance on additional speakers outside these evaluation subsets, on children's voices, on strong accents/dialects, and across different rooms and noise/reverb levels was **not established** by these results. Do not assume uniform ~95% recall for arbitrary new users.
5. **Holdout sample and label limits:** one recorded 30 s session; 20 embedded segment labels are automatic segmentation + Whisper ASR outputs, **not human-verified** (5 carry exact `"Hermes"` label; others include non-target words and ASR noise hallucinations); single-session sanity check, not a multi-speaker benchmark; 30 s duration has no statistical power on hourly FA rates (`0` non-target events still allows `< ~443/h` at two-sided 95%).
6. **Server GPU dependency (on-speaker goal not reached):** detector runs `large-v3-turbo` int8 encoder on a **CUDA GPU server** with continuous 16 kHz PCM streamed off the L05G over Wi-Fi, not a self-contained TFLite model on the L05G's 512 MiB SoC. No-network or no-server standalone operation is not supported by this backend (CPU alternatives `pyopen_wakeword` or Raven run on the **server** CPU, not the speaker MCU/SoC either).
7. **GPU memory budget and native-hang blind spots on 4 GB cards:** production `large-v3-turbo` ASR instance (~1.7 GB VRAM) plus KWS encoder instance (~0.9–1.0 GiB extra VRAM reported) fit tightly on a 4 GB GTX 1050 Ti. Loading another CUDA model caused OOM in bring-up. Shipped bridge detects error-raising KWS failures (`/healthz` **503 degraded** after worker error ceiling or repeated `feed()` exceptions) and pairs with optional `health-watchdog.sh`, but a native CUDA call that hangs without raising a Python exception may never increment error counters — restart after real OOM rather than expecting in-process recovery. Online detection latency from row label time is roughly `~0.72–2.70 s` (computed geometry estimate, Section 9.1), not the `0.24 s` grid step.

### 10.2 Model card, weights, and usage docs

- **Model weights license: MIT** (released by project owner) — Polish model repository `hermes-wake-pl`, files `hermes_win_linear_dyn.onnx` and `weights_folded.npz`.
- Hugging Face model card: **`https://huggingface.co/sorekuk/hermes-wake-pl`**
- GitHub repository `hermes-l05g`: **`https://github.com/handmade0octopus/hermes-l05g`**
- Public evaluation JSONs in repo: [`results_win_kws.json`](../hf/hermes-wake-pl/eval/results_win_kws.json), [`frozen_10h_win_kws_v1.json`](../hf/hermes-wake-pl/eval/frozen_10h_win_kws_v1.json), [`holdout_eval_win_kws_v1_locked_final.json`](../hf/hermes-wake-pl/eval/holdout_eval_win_kws_v1_locked_final.json).
- Setup, backend selection, and threshold tuning for users: **[WAKE-WORDS.md](WAKE-WORDS.md)**. Training/evaluation script reference: **[`kws/README.md`](../kws/README.md)**.

### 10.3 Bridge-level configuration (`whisper_win`) and compensation mechanisms

Configuration verified in shipped `build_kws_engine()` (`server/speaker_audio_server.py`):

- Select with **`HERMES_SPEAKER_KWS_BACKEND=whisper_win`**. Config file path from `HERMES_SPEAKER_KWS_CONFIG` (`deploy_config.json`):
  - `onnx` (env `HERMES_SPEAKER_KWS_ONNX` or config `onnx`, **required** — relative paths resolved **relative to config file directory**).
  - `threshold` (env `HERMES_SPEAKER_KWS_THRESHOLD` or config `threshold`, **required**, `float` raw logit threshold — not 0–1 probability).
  - `whisper_model_path` (env `HERMES_SPEAKER_KWS_WHISPER` or config value or default `"mobiuslabsgmbh/faster-whisper-large-v3-turbo"`).
  - `offs` (env `HERMES_SPEAKER_KWS_OFFS` comma-separated ints, or config `offs`, or default `-4,-3,-2,-1,0,1,2` — must match trained head).
  - `encode_bs` (env `HERMES_SPEAKER_KWS_ENCODE_BS` or config `encode_bs`, default `8` — keep `8`; bridge warns if different).
  - Encoder device/compute: `HERMES_SPEAKER_KWS_DEVICE` (default `cuda`), `HERMES_SPEAKER_KWS_COMPUTE` (default `int8`). Constructed with `async_feed=True`. Informational fields like `score_type` and `cooldown_frames` in JSON are not threshold logic inputs in loader (`cooldown_frames` uses wrapper default `9` — keep aligned with `deploy_config.json` `9`).
- `RealtimeWhisperWake` treats **any non-empty list** returned by `feed()` as a wake candidate; `label` strings are cosmetic/log-only.

How the bridge compensates for detector limits (all verified in `realtime_whisper_wake.py`; details in [ARCHITECTURE.md](ARCHITECTURE.md)):

- **Two-stage session containment:** first KWS hit in `IDLE` → white `SESSION` (`session_seconds` default **`600` s**, white LED, quiet session chime, `session_active=True`, `clear()`+`flush()`) — no LLM call. Second KWS hit in `SESSION` → red `ARMED` (`CHIME1`, 20 s initial `deadline`).
- **KWS endpoint guards in `ARMED`:** KWS hits become endpoint candidates only after `now - armed_at >= 1.5 s`; endpoint cuts with `<0.5 s` of buffered PCM (`<16,000` bytes) are rejected and return to `ARMED` with `deadline` at least `now + 2 s`.
- **Whisper word-timestamp text endpoint** (`_session_endpoint_slice_locked`): first wake-word match with non-empty prefix text before it; cut at `m_end_sec + 0.12 s` rounded to whole 20 ms (`640` byte) frames anchored to snapshot ring position; requires `audio_pos_sec >= 1.2 s`, local segment RMS `>= 200`, and fallback text (`max` word count of `before` cleaned text and `pending_command`) containing `≥1` word — catches embedded "Hermes" that KWS misses.
- **Acoustic end-of-speech with ASR catch-up guard:** session `ARMED` accepts `pending_command` after `end_of_speech_seconds` (default `4` s) since last chunk RMS `>= speech_rms_threshold` (`HERMES_SPEAKER_SPEECH_RMS`, default `250` ≈ `−42.35 dBFS`), provided `not (asr_busy and asr_snap_at < last_speech_at - 0.25)`; hard cap `max_command_seconds` (default `60` s).
- **Fresh final buffer and interior-safe `clean_command_text`:** acceptance snapshots fresh audio up to cut/accept moment (not earlier `pending_audio`); final full-buffer transcription (`improved_prompt` with VAD, `beam_size=5`, `no_speech_threshold=0.6`, `hallucination_silence_threshold=1.5`, clean generic prompt or `HERMES_SPEAKER_ASR_PROMPT`) strips only leading/trailing standalone wake words.
- **Candidate quality guards:** session timed `pending_command` needs `≥2` words and ignores text changes when last 1 s preview RMS `< 300`; non-session `ARMED` and non-explicit `FOLLOWUP` require `quiet_samples >= 9600` (0.6 s in chunks with RMS `< 700`) unless `explicit_end` trailing wake word.
- **Transition resets (`clear()` + `flush()`):** wipes ring, queued PCM, feature history, and pending hits so chimes, TTS replies, and pre-chime speech cannot stitch or double-trigger.
- **Residual risk stated honestly:** false hits during an open white session can enter `ARMED`, and clear non-target speech captured there that transcribes to plausible multi-word commands with 4 s trailing silence can reach the agent. In quiet environments `calA`-like false alarms are very low; with loud continuous speech/TV near the speaker, consider raising `HERMES_SPEAKER_KWS_THRESHOLD` (trading recall) or physical mic mute during loud playback. Tune on **your own recorded negative hours** using `kws/calibrate_threshold.py` and validate on separate frozen negatives (`kws/eval_frozen_win.py`) — see `kws/README.md` and [WAKE-WORDS.md](WAKE-WORDS.md).

### 10.4 Alternative KWS backends shipped in the public bridge

All options below are user-facing bridge backends selected via `HERMES_SPEAKER_KWS_BACKEND` (details in [WAKE-WORDS.md](WAKE-WORDS.md) and [SERVER.md](SERVER.md)):

- **`whisper_win` — Polish `WhisperWinKws` (`hermes-wake-pl`):** encoder `large-v3-turbo` on CUDA (`int8`), linear ONNX head on CPU, raw logit threshold `12.79725…`, `encode_bs=8`. **Model weights MIT.** Best choice for Polish "Hermes" in this project.
- **`pyopen_wakeword` — CPU TFLite backend (zero extra GPU VRAM):** `PyOpenWakeKws` (`server/pyopen_kws_wake.py`) on third-party **`pyopen-wakeword` (`Apache-2.0`)** using `OpenWakeWordFeatures` (bundled feature models) and `OpenWakeWord` TFLite inference. Defaults to bundled `server/models/hey_hermes.tflite` (**Nous Research's English "Hey Hermes" model — MIT license, not trained by this project**; license file included) when `HERMES_SPEAKER_TFLITE_MODEL` is unset/`hey_hermes`/`bundled`/`default`, or custom openWakeWord-compatible `.tflite` path.
  - Uses **probability threshold in `[0, 1]`**: `HERMES_SPEAKER_KWS_THRESHOLD` default **`0.6`**. Requires `confirmation_frames` consecutive over-threshold 80 ms (`1,280`-sample) frames — `HERMES_SPEAKER_KWS_CONFIRM_FRAMES` default **`3`** (~`240 ms` sustained above threshold; any frame with max score below threshold resets streak to 0). Event label from `HERMES_SPEAKER_KWS_LABEL` (bridge default `"hey_hermes"`).
  - `healthy` returns True (pure CPU); `reset()` clears streak only; `flush()` clears streak, pending partial bytes, and resets rolling feature/prediction buffers via `.reset()` on feature/model objects — used by `clear()` on bridge transitions. `PyOpenWakeKws` feeds byte-exact 80 ms frames from `_pending` buffer.
  - Pair English `"hey hermes"` with `HERMES_SPEAKER_WAKE_LANGUAGE=en` (matches text wake regex with optional `hey`/`hei` prefix for endpointing). We **do not** claim Polish wake-word recall numbers for Nous Research's English model — Polish standalone use here is WhisperWinKws.
- **`raven` — legacy CPU template/DTW (`RavenWake`):** `rhasspywake-raven` (**MIT**), lazy import; `HERMES_SPEAKER_WAKE_TEMPLATES` directory of your own `.wav` templates (never shipped), `HERMES_SPEAKER_RAVEN_THRESHOLD` default **`0.5`**, `minimum_matches=1`, `keyword_name` default `"hermes"`. Also selectable via `HERMES_SPEAKER_RAVEN_GATE=1` when `KWS_BACKEND` unset/`none`/`off`. Low CPU cost (~2.7% of one core in early benchmark) but brittle false positives as shown in Section 4.
- **`none` / `off` / unset (without Raven gate) — ASR-only text wake:** `raven=None`; `asr_worker` transcribes 2.5 s windows in `IDLE`/`SESSION` (4.0 s in `ARMED`/`FOLLOWUP`) and matches wake words in Whisper text (`LANGUAGE` `pl` default `hermes`/`hermesie`/`hermez`, `en` `hermes` with optional `hey` prefix). Avoids a separate KWS model (no extra KWS VRAM), at the cost of continuous preview ASR compute in listening states and text-hallucination sensitivity.

---

## 11. ASR model and preset evaluation summary

Wake-word KWS decides when to listen; **ASR quality, word timestamps, and hallucination behavior on silence determine both command text quality and endpoint reliability** (because `_session_endpoint_slice_locked` relies on ASR text matching wake words with timestamps, guarded by acoustic RMS).

### 11.1 Benchmark design and scripts (`asr_eval/`)

Cleaned scripts ship in `kws/asr_eval/` — see **[`kws/asr_eval/README.md`](../kws/asr_eval/README.md)**. Research scripts verified: `build_asr_data.py`, `run_whisper_asr.py`, `run_lfm3_asr.py`, `score_asr.py`, `wer_utils.py`, and shell runners `run_whisper_suite.sh`, `run_whisper_rest.sh`, `run_whisper_full_ip.sh`, `run_whisper_cpu_check.sh`, `run_lfm3_eval.sh`.

**Benchmark groups (`build_asr_data.py` — stored on local SSD with `TMPDIR` on SSD, umask 077, never touches locked holdout files, FLEURS `test` used strictly for ASR evaluation):**

| Group | Count | Construction and reference labels |
|---|---:|---|
| `fleurs_clean` | **160** | FLEURS `pl_pl` **`test`** utterances — **160 distinct public dataset speakers** (selected after deterministic TSV shuffle `random.Random(4242)`, duration `4–12 s` filter). References: dataset normalized text (**FLEURS `google/fleurs`, CC BY 4.0**) |
| `fleurs_far` | **160** | Same 160 FLEURS clips through synthetic far-field simulator `far_field`: synthetic room reverb response (`rt60 = 0.38 s`, frequency-dependent decay, 11 ms early direct path factor `0.15`, energy-normalized) convolved and mixed with pink noise (`1/sqrt(f)` spectrum) at **12 dB SNR**, peak-limited to `0.92` |
| `cmd_clean` | **160** | **40 smart-home / assistant Polish command and question strings** × **4 synthetic TTS voices** = 160 clips. Coverage: light switching, brightness percentages, temperature queries, timers, numeric values and arithmetic, Polish inflections, wake-word-prefixed and vocative forms, safety-critical negations, and a near-neighbor root adjective (`hermetyczne` — tests near-phonetic robustness). Randomized synthesis variation per item (seed `90000 + ci*131 + vi*17`): `speed` `0.88–1.12`, `pitch_shift` `±0.06`, `pitch_range` `0.9–1.1`, resampled to 16 kHz mono S16 |
| `cmd_far` | **160** | Same 160 synthetic commands through `far_field` at **`snr_db = 10.0`** (harder room reverberation + pink noise) |
| `noise` | **20** | Non-speech / near-silence clips (`2.5–5.0 s`, `ref = ""`) in 4 types: pink noise (items 0–5), low-frequency hum + fan-like pink noise (6–11, 50 Hz component), low-amplitude white noise (12–15), digital near-zero with tiny click impulses (16–19). Measures **hallucination on non-speech** (excluded from WER denominators) |

Other deterministic seed: `np.random.default_rng(20261227)` for far-field/noise synthesis. Total clips per full Whisper configuration = **`160×4 + 20 = 660`** (**computed** sum); runner reduced subsets used `--max-per-group 50` (`50×4 + 20 = 220` clips) for paired model comparisons and `--max-per-group 40` (`180` clips) for LFM3.

**Whisper decoding presets evaluated (`run_whisper_asr.py --preset`):**

Exact decoding kwargs (`language` passed as language code — `"pl"` in Polish runs):

| Preset | `beam_size` | `vad_filter` | `condition_on_previous_text` | `no_speech_threshold` | `hallucination_silence_threshold` | `initial_prompt` |
|---|---|---|---|---|---|---|
| `bridge` | `1` | `False` | `False` | default | default | none in file runner |
| `improved` | `5` | `True` | `False` | `0.6` | `1.5` | none |
| `improved_prompt` | `5` | `True` | `False` | `0.6` | `1.5` | Smart-home domain prompt (public bridge uses clean generic prompt or `HERMES_SPEAKER_ASR_PROMPT`) |
| `beam1_vad` (runner choice) | `1` | `True` | `False` | `0.6` | `1.5` | none |

**Models and runs executed in shell runners:**

- `large-v3-turbo` (`mobiuslabsgmbh/faster-whisper-large-v3-turbo`) `int8` on `cuda`: `turbo_int8_bridge`, `turbo_int8_improved`, `turbo_int8_improved_prompt` (full and 50-per-group runs), full `turbo_int8_improved_prompt_full` with per-process peak VRAM logged to `whisper_vram.jsonl` (poll `nvidia-smi --query-compute-apps` every 2 s while PID alive), plus CPU check `turbo_int8_cpu_improved_prompt` on `cpu` `int8` `cpu_threads=2` (`cmd_clean`, `cmd_far`, `noise` subsets).
- `small` (`Systran/faster-whisper-small`) `int8` on `cuda`: `small_int8_improved`, `small_int8_bridge`.
- Runner environment: `OMP_NUM_THREADS=2`, `HF_HUB_OFFLINE=1` (local HF cache snapshots so benchmarks don't hit network mid-run), `TMPDIR` on SSD, `LD_LIBRARY_PATH` set to venv cuBLAS/cuDNN lib directories. Guard scripts refuse to run alongside active student/OWW training processes.

**Scoring metrics (`score_asr.py` + `wer_utils.py`):**

- `norm_text`: lowercase; unit normalization (`°c`/`°` → degree word, `%` → percent word); strips `<|...|>` special tokens and punctuation; keeps letters/digits/spaces; converts numeric tokens to number words (0–900 via `num_to_pl_words` — digits and spoken number words match, critical for brightness/temperature commands); optional `strip_diacritics=True` via NFD removal of combining marks.
- Per speech group reports **corpus micro WER** (`sum(edit_distance) / sum(ref_words)`), **`wer_no_diacritics`**, **`exact_norm_match`**, latency **`lat_mean_s`**, **`lat_p50_s`**, **`lat_p95_s`** (`sorted_times[min(n-1, int(n*0.95))]`) over items with `time_s > 0`, and top 5 word-count discrepancy examples (`sample_errors`).
- On `noise` group (`ref == ""`) skips WER and reports **`hallucinated_clips`** = count of items where `norm_text(hyp) != ""` (any non-empty text emitted on non-speech!) plus up to 6 examples. A preset with slightly better clean WER but high noise hallucinations is risky for an always-listening endpoint detector.

### 11.2 Which ASR summary numbers were and were not preserved

**Transparency statement:** full per-group result JSON files from the `asr_eval` suite (`whisper_*.json` outputs and aggregate `score_asr.py` JSON tables comparing every preset across all 660 clips) were **not preserved** in the published evaluation artifacts (`hf/hermes-wake-pl/eval/` contains KWS artifacts, not ASR suite result JSONs). Therefore we **do not invent** full-suite `improved_prompt` WER, `beam1_vad` WER, group latency p50/p95, or LFM3 ASR WER numbers. Re-running `kws/asr_eval/` scripts per `kws/asr_eval/README.md` reproduces those tables directly via `score_asr.py`.

Recorded measurements that **are** preserved come from the production performance, mel-padding, model-size, CPU, and adapter measurements logged on 2026-12-28 (reproduced in the tables below).

### 11.3 Measured Whisper GPU/CPU performance and FLEURS WER numbers on target hardware

Hardware/runtime stack recorded (measurements dated **2026-12-28**):

- **GPU:** NVIDIA **GTX 1050 Ti** — compute capability **6.1 (Pascal)**, **4 GB VRAM**, **no Tensor Cores** (75 W board).
- **CPU:** Intel **i5-4690K** (4 cores, AVX2, system load ~`6.5` during measurements).
- **Runtime:** CTranslate2 **4.9.5** (`Allow INT8: true`, `Allow FP16: false (with Tensor Cores: false)`) → `int8_float32` (`int8` weights, FP32 accumulation).

| Configuration tested (single `faster-whisper` model unless noted) | Measured result |
|---|---|
| `large-v3-turbo` `int8` CUDA on **4 s `bridge` window** | **`~1.7–2.2 s`** (`word_timestamps=True` adds only **`~0.04 s`**) |
| `large-v3-turbo` `int8` CUDA on **31 s command audio with VAD** | **`~3.2–3.6 s`** (`beam_size=1` vs `5` differs by only **`~0.3 s`** — encoder forward dominates latency, not beam width) |
| `large-v3-turbo` `int8` CUDA on **48 s audio** | **`~4.7–5.3 s`** |
| `BatchedInferencePipeline` with VAD on single long utterance | **`~4.46 s` vs `~4.75 s`** single-stream — negligible gain (~6%) for batch-1 audio |
| `float16` compute type on GTX 1050 Ti | **Rejected immediately**: `ValueError: Requested float16 compute type...` — Pascal CC 6.1 unsupported for FP16 CT2 compute; use `int8` |
| `float32` on GPU alongside running bridge | **Cannot fit on 4 GB** — `float32` weights alone ~`3.2 GB` → OOM |
| `small` `int8` GPU on **4 s preview windows** | **`~0.70–0.98 s`** (mean **`~0.81 s`**, ~`2.5×` faster than turbo), **but FLEURS `pl_pl` WER worsened to `14.23%` vs `5.15%`** recorded for stock `large-v3-turbo` in these FLEURS `pl_pl` checks, with word-merging and English-term misrecognition errors. Not adopted for production windows (bridge lets users opt into `HERMES_SPEAKER_LIVE_MODEL=small` if they accept WER loss) |
| `faster-whisper` `large-v3-turbo` **CPU `int8`** on 4 s audio (i5-4690K 4 cores, load ~6.5) | **`107 s` per 4 s audio** (**`107 / 4 = 26.75×`** real-time duration (**computed ratio**)) — unusable for interactive windows |
| `whisper.cpp` **`Q8_0`** (`ggml-large-v3-turbo-q8_0.bin` via `pywhispercpp`, 4 threads) on CPU | Ran **7 minutes wall time** (`15 min 42 s` CPU time) with **no result returned** → process aborted. Host also lacked `nvcc`/`cmake` to build CUDA `whisper.cpp` for Pascal |

Architectural consequences (matching bridge design):

- Preview `bridge` windows taking ~1.7–2.2 s compute must run in a **separate `asr_worker` thread** with generation-checked stale-result discarding — never on socket reader or control thread.
- End-of-speech timing uses **acoustic `last_speech_at`** (mic RMS) plus `asr_catching_up` guard, not Whisper wall-clock return time, because window ASR lags by seconds of compute.
- One shared `LIVE_WHISPER` ASR model for preview and final command transcription avoids duplicating ASR weights in VRAM; KWS uses a separate `WhisperModel` for direct `encode` calls.
- `word_timestamps=True` costing only `~0.04 s` per window makes Whisper text endpoint alignment affordable on every preview window.
- On Pascal GTX 1050 Ti `int8` is mandatory (`float16` unsupported, `float32` doesn't fit beside bridge, CPU turbo **`107 / 4 = 26.75×`** real-time duration (**computed ratio**)).

### 11.4 Negative experiment: removing 30 s mel padding (`pad_or_trim`)

Two methods tested to strip Whisper's 30 s (`3,000` mel-frame) padding on short ASR inputs:

1. Overriding `feature_extractor.pad_or_trim`.
2. Truncating the tensor passed into `WhisperModel.encode` to actual mel frame count.

**Both failed with measured regressions:**

- FLEURS `pl_pl` WER rose from **`5.15%` to `21.9%` / `40.4%`** (FLEURS **CC BY 4.0**).
- Decoder fell into **repetition hallucination loops** (repeated short words/phrases) and timestamp behavior degraded.
- Processing a 4 s window **slowed from ~1.7–2.2 s to `6–11 s`** (non-standard shapes hit slower kernel paths, opposite of intended speedup).

Conclusion: **never shorten mel input for Whisper `transcribe()` decoding** — decoder cross-attention, learned positional embeddings, and timestamp tokens assume the 30 s (`1,500`-frame) layout. KWS encoder slicing `out[84:88]` is different: it never runs a decoder and always uses identical fixed `(128, 200)` relative window indices verified bit-exact between online and offline `bs=8` encoding.

### 11.5 Polish medical-domain LoRA adapter — tested and rejected

Tested public Polish adapter conversion `kokoso/whisper-large-v3-turbo_pl` to check whether Polish fine-tuning helped ASR on commands:

- **Upstream contents:** GGML repo for `whisper.cpp` built from `openai/whisper-large-v3-turbo` plus adapter **`AleksanderObuchowski/whisper-large-v3-turbo-med-pl-lora-r16-decoder-only-lr5e-05-ep3-whisper_bigos_all_fair`** — **decoder-only LoRA (`r16`) trained on a medical speech corpus** (`whisper_bigos_all_fair`). Upstream card text had been AI-drafted with known errors, so adapter details were verified from Hugging Face metadata directly.
- **Conversion:** merged properly via FP32 `merge_and_unload()` and converted to **CTranslate2 `int8`** in an isolated build venv (not connected to production).
- **Weight delta verified real:** relative RMS weight deltas of **4–17%** across matrices relative to weight RMS (e.g. `v_proj` **`16.9%`**).
- **Quality result (recorded):** on **24 FLEURS `pl_pl` test samples** and **a recorded command test clip** (duration `31 s`):
  - Stock `large-v3-turbo` WER: **`5.15%`**
  - Merged PL-LoRA WER: **`5.15%`**
  - All **24** FLEURS transcripts and the command-clip transcript were **identical word-for-word and punctuation-for-punctuation** between stock and LoRA.
- **Conclusion:** a **medical-domain decoder-only** adapter gives no benefit on general smart-home command Polish — and cannot affect encoder KWS features anyway (decoder-only). Production stayed on stock `large-v3-turbo`.

### 11.6 Why production pairs `bridge` preview windows with `improved_prompt` final commands

Two-stage ASR division of labor (verified in code — see [ARCHITECTURE.md](ARCHITECTURE.md#66-asr-model-instances-and-decoding-presets)):

- **Preview windows (`HERMES_SPEAKER_WAKE_ASR_PRESET`, default `bridge`):** fast incremental candidates and `word_timestamps=True` endpoint alignment. `beam_size=1, vad_filter=False` keeps window compute at ~1.7–2.2 s without VAD cutting short words. Preview `bridge` adds `initial_prompt` hint (`HERMES_SPEAKER_WAKE_PROMPT_HINT`, default `"Hermes"`) only in `RealtimeWhisperWake` preview branch (file-level `bridge` sets none) to stabilize spelling of wake variants for regex endpointing.
  - Tradeoff of `Hermes` prompt bias: can slightly bias hallucinations toward the word on borderline audio — why `_session_endpoint_slice_locked` requires local acoustic **RMS `≥200`** and **`≥1.2 s`** position and final command always re-transcribes full audio independently.
- **Final command and `/query` (`HERMES_SPEAKER_ASR_PRESET` — Polish production `improved_prompt`):**
  - `beam_size=5` improves word disambiguation at negligible extra latency over beam 1 (`~0.3 s` difference on 31 s because encoder dominates).
  - `vad_filter=True` with `no_speech_threshold=0.6` and `hallucination_silence_threshold=1.5` drops non-speech segments inside bounded command buffer (trailing silence/chime after endpoint) so silence doesn't become trailing commands.
  - `condition_on_previous_text=False` prevents cross-segment repetition loops on longer (up to 60 s) buffers.
  - Clean generic `initial_prompt` (`HERMES_SPEAKER_ASR_PROMPT` override or `default_asr_prompt(lang)`) primes common smart-home vocabulary without private names or room lists (`initial_prompt` applies **only** to `improved_prompt`, not `improved` — verified in `whisper_asr_kwargs`).
- **Model/device defaults in shipped public bridge:** `HERMES_SPEAKER_LIVE_MODEL` default `large-v3-turbo`, `LIVE_DEVICE` default `cuda`, `LIVE_COMPUTE` default `int8` (matching unit template). Pre-release staging script literals `small`/`cpu` were overridden by unit settings.

---

## 12. Lessons learned and practical advice for others (especially Polish wake words)

### 12.1 Feature representation dominates classifier size and distillation magic

- A small `32`-unit MLP on weak frontend features cannot beat a **linear probe** on features that retain phonetic structure. OWW `16×96` linear probe AUCs were **~0.72–0.85**; Whisper `large-v3-turbo` encoder states with an order-preserving linear probe reached `s2` peak logits `41–73` (`teacher-v2`) against FLEURS `test` max **`14.34`** — a linear boundary clean enough for one `Gemm` node.
- Distillation transfers boundaries **only across features that contain the needed information**. OWW-feature students failed at **16 streams (~43 min)** and again at **208 refit streams (~8.5+ h of new streams)** with soft/hybrid targets and ensembles — and were never published with passing metrics. Before distilling into a cheap frontend, run a **plain linear probe directly on the cheap student features** (`diag_linear_oww_probe.py` approach). If linear AUC on student features is ~0.75–0.85, distilling a strong teacher into that frontend hits the same ceiling.

### 12.2 Preserve temporal order — bag-of-frames pooling destroys short-word phonetics

- Two-syllable words differ from near-neighbors by **syllable sequence order** (`her` then `mes` vs `ter` then `mos` in `termos`). Averaging encoder frames across a window threw away order and collapsed Whisper linear probe AUC to **~0.75**.
- Concatenating **ordered temporal positions** (`10` positions over `15` 80 ms ticks in teacher-v2; `7` offsets `[-4..2]` of `B` rows in final window KWS) into a **linear** classifier recovered separability **without** RNNs or deep MLPs — and linear heads let you **algebraically fold** standardization and a 3-seed ensemble into a single tiny CPU `Gemm` ONNX (~36 KB, microseconds per row).

### 12.3 Human-audit both training and validation labels before trusting metrics

What automated selection and ASR labels got wrong before human listening audit:

- Auto-selected real-speech training items included background speech and truncated tails.
- **All four** legacy reference validation clips were rated unusable — so `"legacy real 0/20"` measured bad reference labels, not model blindness, and sent us optimizing against noise for weeks.
- Energy segmentation extracted **inter-word pauses** as standalone clips; Whisper then hallucinated fluent short text on silence. A transcript from Whisper on an unverified segment is **never proof that the target word was spoken**.
- `positive` feature arrays linked from v1 carried those early unverified real clips forward into versions whose notes claimed synthetic-only positives — verify actual feature array provenance (manifests/hashes/symlink targets), not directory nicknames.

Practical rules:

1. Listen to real-speech clips in both training and validation; segregate unverified auto-filtered clips into **training-only** roles explicitly marked unconfirmed.
2. In review UIs make label polarity unmistakable and display live counts (our early inverted checkbox "checked = bad" invited misreading).
3. Never use ASR transcript text alone as a positive gate on short/uncertain segments; check timestamps against energy activity and review borderline clips by ear.

### 12.4 Deduplicate by audio hash, split source groups before augmentation, and lock final holdout

- File inventory of **514 WAVs** contained only **146 unique PCM byte streams**. Without content-hash deduplication and inherited source-session grouping, duplicate audio leaks straight across train/val splits under different filenames.
- Split by **source clip and recording group before augmentation** (reverb, pitch, gain, noise). Validating on streams built from the same underlying source clips as training gave **`87%` synthetic / `62%` real** internal recall for student v1 — which collapsed to **0** real-world transfer (`0/20`, `0/5`, `0/12`, `~0%` synthetic across held-out subsets at 0-FA thresholds).
- Protect final holdout with a **SHA-256 lock manifest** verified at the start of training/eval scripts, and reject **byte-identical copies by hash at new paths** (`holdout.py` `assert_allowed` pattern — filename blocklists fail when someone renames a copy). Verify scored input files' hashes match locked hashes at holdout time (cleaned `eval_holdout_win.py` checks channel WAV hashes against lock), refuse accidental report overwrite, and run holdout **once, last**. Never tune on holdout and still call it holdout-tested — if it fails, build a **new** untouched holdout for the next model iteration.

### 12.5 Label context-embedded positives consistently and guard boundaries

- Adding context-embedded positive placements ("Hermes" inside short phrases) to streams without updating label helpers caused an older positive-category check to label them `0` (negative) and omit them from protection masks — actively training against natural phrase usage. Fix by defining **one shared positive-kind set** imported by label, guard-band, and protection-mask builders alike.
- Always leave **guard/ignore bands** between positive spans and negative training labels (neither forced to 1 nor to 0 in transition regions) and exclude them from loss rather than pushing uncertain frames to negative.
- Base label bands on **target-word alignment timestamps** (or verified word timestamps cross-checked by listening) where possible: energy bounds over a whole multi-word phrase measure the end of the *phrase*, not the end of the *wake word*, so phrases with trailing words after "Hermes" can get misaligned positive bands and boundary noise. Consistent label/protection masks plus accurate word timing prevent both false supervision and overcounting false accepts around utterance tails.

### 12.6 Design negative pools like adversaries — and hold out phrases, not just clips

Use and report **distinct negative categories** separately:

1. **Ambient/background sound and noise** (AudioSet evaluation mirror background clips — on our `calA`, background peaks reached `11.797` logit).
2. **Continuous target-language speech** (FLEURS `test` `pl_pl` continuous speech — CC BY 4.0): speech negatives behave very differently from noise! `calA` FLEURS `test` peaked at only **`8.393`**, while frozen **FLEURS `train`** speech (different official split) produced events up to **`17.7822`** — one speech negative pool cannot bound tail phonetic accidents across all speech splits.
3. **Phonetic minimal-pair near-misses** (`termos`, `herbata`, `hermetyczny`, `termin`, `herold` — thermos, tea, hermetic, deadline, herald): `negval_nm` peaked at **`17.011`** with **2 events/h** at `T = 12.797` (`5/h` at lower threshold).

Negative hygiene rules that mattered:

- **Never put bare syllables of the target word (`her`, `mes`) into negatives** — early negative phrase lists did, teaching the model to reject its own syllables; removed in later experiments.
- **Hold out entire near-miss phrase types**, not random clips of the same phrases — holding out 13 unseen phrase types for `negval_nm` tests generalization to unseen lexical confusers rather than memorized recordings. Keep that phrase-type split deterministic and recorded in metadata so stress phrases never leak into fitting pools.
- **Report near-miss stress separately from natural speech/noise FA rates** (next-but-one lesson below).

### 12.7 Exact numerical parity in int8 streaming: batch shape is part of the model

- CTranslate2 `int8` GEMM kernels depend on **batch size**: `B=1` vs `B=8` feature vectors differed by cosine `0.97–0.996` and max diff `~0.9`, enough to move logits by several units against a `1.0`-logit-above-max threshold.
- Match **exact batch size and alignment phase offline and online** (`encode_bs=8`, `_next_b` multiples of 8 starting at 0) and score row `r` only after `B_{r+max_off}` is computed. With aligned groups, online features were **bit-identical (`max abs diff = 0.0`)** to offline `bs=8` features under random PCM chunk sizes and `reset()` calls (tests assert `< 1e-4`).
- Size ring buffers for **oldest sample read**, not just window step: group-of-8 needs `3.68 s` from oldest window start to newest window end, before socket bursts and queue backlog — a 4 s ring was too tight and caused sample overwrite; **16 s** ring plus normalized `≤0.256 s` `feed()` slices eliminated it. Verify with parity tests on random chunk lengths, `reset()` calls, and boundary-safe row counts.

### 12.8 Threshold on raw logits, not saturated sigmoid probabilities — and verify exported graph

- Above logit ~`17` sigmoid loses float32 resolution; by logit `37–42` it is `1.0` even in float64. Thresholds like `0.9995–0.9997` compress ordering into a few float32 steps and obscure score margins.
- Export **raw linear logit** from ONNX and verify `op_type` list programmatically (`Gemm`, `Constant`, `Squeeze` — no `Sigmoid`). Check exported weights directly against reference arrays (`max abs diff = 0.0` on `lin.weight`) and compare ONNX CPU logits against numpy `X @ w + b` on real feature arrays (we measured `7.63e-6` to `2.67e-5` max abs logit difference).
- Beware **stale or buggy parity fields** in summary JSON: `fold_parity_max_abs: 35.2` came from passing unnormalized `X` into `forward` that expects `(x - mu)/sd`; `onnx_parity_max_abs: 1.0` was left over from an earlier sigmoid export block. Real checks normalize identically and assert small tolerances (`fold_diff < 1e-3`, ONNX logit parity `< 1e-4`), and update all summary fields on re-export.

### 12.9 Understand discrete event budgets — and never pick thresholds using positives

- Threshold search used `max_events = floor(budget_per_h * hours)`. On `3.10007 h` of `calA` negatives, budgets `0.0`, `0.05`, and `0.1` **all compute `max_events = 0`** — they are **identical constraints** and select the **identical** threshold. On 3.1 hours you cannot resolve `0.1/h` from `0.05/h` by integer event counts: 1 event already equals `0.32/h`.
- Include candidate **`max(score) + 1.0`** (not just observed scores and `inf`) so zero-event budgets yield a finite `max + 1.0` threshold rather than `inf`.
- **Thresholds come only from dedicated negative streams** — never optimize a threshold against positive recall on your 20 test utterances (that overfits thresholds to those specific takes and speakers).

### 12.10 Report Poisson confidence intervals — "0 FA/h in 3 hours" is not proof of safety

For a Poisson process at true rate `λ` observed for `T` hours with `k` events:

- **Zero events (`k = 0`):**
  - One-sided 95% upper bound: `e^(-λT) = 0.05` → **`λ_upper(95% one-sided) = -ln(0.05)/T = 2.995732/T`**.
  - Two-sided central 95% interval upper bound: `e^(-λT) = 0.025` → **`λ_upper(two-sided 95%) = -ln(0.025)/T = 3.688879/T`** (lower bound `0`).
- **General `k` events (exact Garwood / Poisson CDF limits):** two-sided 95% expected-count bounds `[0.5·χ²(0.025; 2k), 0.5·χ²(0.975; 2(k+1))]` divided by `T` (or solve `P(X ≤ k | λT) = 0.025` for `λ_low` and `P(X ≥ k | λT) = 0.025` for `λ_high` numerically).

**Computed intervals (verified by exact Poisson CDF bisection in Python — method in Section 13):**

| Observed data | Point estimate | Two-sided central 95% CI (per hour) | One-sided 95% upper bound (per hour) | Takeaway |
|---|---:|---:|---:|---|
| **0 events in `3.1000667 h`** (`calA` 0-FA budget) | `0.00/h` | **`[0.00, 1.1899]`** (upper **`1.189936/h` ≈ `1.19/h`** — matches `-ln(0.025)/3.10 ≈ 1.19`) | `0.9663/h` | "0 FA on calibration" is consistent with nearly **1 false accept/hour** — nowhere near proving `<0.1/h` |
| 0 events in exactly `3.00 h` of negatives | `0.00/h` | `[0.00, 1.2296]` (`1.229626`) | `0.9986/h` (~`1.0/h`) | Even 0 events in 3 h only proves `< ~1/h` one-sided at 95% |
| **2 events in `10.1383 h`** (frozen test at default `T`) | `0.1973/h` | **`[0.023891, 0.712614]`** (`0.0239–0.7126/h`) | `0.6210/h` | Point estimate fails `<0.1/h` and CI is wide — 2 events give coarse precision |
| **0 non-target false events in 30 s holdout** (`0.008333 h`) | `0/h` | `[0, 442.67]` (**`~443/h` upper bound**) | `359.5/h` | A clean 30 s holdout validates recall on its items, **nothing** about hourly false rates |

**Design targets computed from these formulas:**

- To demonstrate **`< 0.1 FA/h` at one-sided 95% confidence with 0 observed events**, you need at least **`T = 2.995732 / 0.1 = 29.957 h` ≈ `29.96 h` (~30 hours)** of clean negatives — 3× longer than a 10 h corpus.
- With **2** events in 10 h, even showing upper bound `<0.1/h` is mathematically impossible at any reasonable duration (2 events already implies observed rate `0.2/h`). Always pair point rates with exact confidence intervals on model cards.

### 12.11 Measure near-miss stress separately from natural background and speech

Never average all negatives into one blended FA/h without category breakdown:

- Our final model had **0 events on `calA`** (AudioSet background `1 h` + continuous FLEURS `test` speech `2.1 h`), **2 events/h** on `negval_nm` (~`680` held-out near-miss placements/h), and **`2` events in `10.138 h`** on frozen negatives (2 FLEURS `train` vs 0 AudioSet frozen — even two frozen negative sources differed!).
- A 1 h stress stream of minimal pairs every few seconds is ~hundreds of times denser in hard confusers than natural conversation; blending it into an 11 h negative pool hides minimal-pair weakness, while reporting only natural speech hides it too.
- Always report side by side: background negative FA/h, target-language continuous speech negative FA/h (and frozen split breakdown), and near-miss stress events/h **with stress density (`~680` placements/h) and held-out phrase-type count stated**.

### 12.12 Report results per evaluation subset — never hide weak subsets in an average

Original gate rightly asked for explicit per-subset breakdowns rather than one aggregate recall number. Keep **subset roles** explicit and don't mix held-out and non-held-out items into one headline average:

- **`speaker_b_val`** — real-speech held-out validation subset B (`4/5` at tested thresholds; 5-utterance sample, report sample size alongside fraction — `4/5` and `80%` look different statistically).
- **`s2`** — real-speech validation subset A (`19/20` of 20 — **inspected during earlier exploration, not a pristine holdout**; disclose prior exploratory exposure whenever quoted).
- **`speaker_b_train4_diag` and `speaker_c_diag`** — diagnostic subsets, **not held out** (`4/4` and `9/12` etc. — report as diagnostic columns, never average them into held-out recall to inflate numbers).

Also state utterance denominators and binomial uncertainty: `19/20` has wide binomial 95% error bars (roughly `±15` percentage points in exact two-sided terms — qualitative scale note, not a substitute for more utterances). For future wake-word work, evaluate on **larger, independently recorded validation sets per subset**, keep diagnostic and held-out columns separate on model cards, and do not generalize from a handful of utterances to untested populations.

### 12.13 Layered system architecture compensates for imperfect KWS — within stated bounds

An imperfect KWS (`0.197 FA/h` on frozen negatives and occasional embedded-word misses) became useful daily through bridge design:

- Two-stage `IDLE → white SESSION → red ARMED` gating with distinct LED colors and chimes, so one false `IDLE` wake does not execute or speak an agent reply.
- Hard resets (`clear()` + `flush()`) on transitions to prevent pre-chime/TTS audio stitching and self-trigger loops (no AEC in pipeline — state gating is the echo defense).
- Three complementary end-of-command mechanisms: high-threshold KWS cut, guarded Whisper text endpoint (`word_timestamps`, local RMS `≥200`, position `≥1.2 s`), and `4 s` acoustic RMS silence fallback (plus `60 s` hard cap).
- Interior-safe `clean_command_text` on fresh full-buffer final transcription instead of last-match slicing.

Residual limits remain: false wakes inside white session can open `ARMED`, and clear background speech captured in `ARMED` can still be sent as a command. Document those risks and keep physical mute easily accessible; never market two-stage gating as eliminating false triggers.

### 12.14 Research infrastructure stability: network page cache, VFIO pinned RAM, and cgroup swap

Documented incident on **2026-12-27 (~05:12)** during large feature-matrix training — a cautionary systems lesson for GPU-passthrough VMs on RAM-tight hosts exporting network filesystems:

- **Conditions before crash:**
  - Bare-metal virtualization host with **23.3 GiB RAM** exporting an NFS filesystem backed by a copy-on-write storage pool while also hosting a VFIO GPU-passthrough VM and a second VM.
  - Memory assignment: passthrough VM given **`16 GiB`** RAM and second VM **`4 GiB`** → host had only **`~1.0 GiB` `MemAvailable`**. VFIO-pinned guest DMA pages are **non-swappable** on the host.
  - Jobs wrote large `.npy` feature matrices **over NFS**, filling host **file page cache** (which must be written back over NFS before reclaim) while tasks ran in cgroups with **`MemorySwapMax=0`** (swap disabled). Disabling anonymous-memory swap forced aggressive reclaim of NFS page cache under memory pressure.
- **Failure:** kernel I/O deadlock in uninterruptible **`D` sleep** (`TASK_UNINTERRUPTIBLE`) — neither OOM killer nor swap can recover threads stuck in uninterruptible storage wait. Host logs stopped ~**04:58**, VM logs at **05:12**, manual host reset at **05:19**.
- **Verified fixes:**
  1. Reduced VM memory to fixed **`12 GB`** (`memory: 12288`, **`balloon: 0`** — ballooning cannot reclaim VFIO pinned memory and creates false headroom). Host `MemAvailable` immediately rose to **`~5.4 GB`**; VM retained ~9 GB usable RAM plus a real **8 GB swap** on local SSD filesystem.
  2. Wrote large `.npy` caches/streams/embeddings **only to local SSD storage**, keeping only small models/manifests/JSON results on network storage.
  3. Used cgroup memory limits **with swap allowed** (`MemoryMax=7.5G`, `MemorySwapMax=4G`) so anonymous memory can swap locally under pressure instead of thrashing network page cache.
  4. Kept training polite next to live services: `OMP_NUM_THREADS=2–3`, `nice 8–12`, low `ionice`, `mmap` reads processed in batches of **1,000–4,000 windows**, no recursive directory-tree scans over large network trees, killing only by verified numeric PID.

Also keep the GPU VRAM rule from Section 10.1: never load extra CUDA models on a 4 GB GPU alongside the live bridge — it can OOM/corrupt the KWS CUDA context and require service restart.

---

## 13. Reproducible verification on published artifacts (no private files needed)

All checks below run on **published files inside this repository or downloaded model card artifacts** — no private recordings required. Commands run with `PYTHONDONTWRITEBYTECODE=1` and `python3 -B` leave no `__pycache__` files.

### 13.1 Published artifacts in this repository

- Model weights and config: `hf/hermes-wake-pl/hermes_win_linear_dyn.onnx`, `hf/hermes-wake-pl/weights_folded.npz`, `hf/hermes-wake-pl/deploy_config.json`.
- Published metric JSONs: [`results_win_kws.json`](../hf/hermes-wake-pl/eval/results_win_kws.json), [`frozen_10h_win_kws_v1.json`](../hf/hermes-wake-pl/eval/frozen_10h_win_kws_v1.json), [`holdout_eval_win_kws_v1_locked_final.json`](../hf/hermes-wake-pl/eval/holdout_eval_win_kws_v1_locked_final.json).
- Published score arrays (NumPy `.npy`): `hf/hermes-wake-pl/eval/scores/` — includes `scores_*.npy` (numpy reference logits) and `onnx_scores_*.npy` (ONNX CPU logits) with matching suffix keys (`negval_bg`, `fleurs_test_cont`, `negval_nm`, `synthetic_val`, `val_real_a`, plus stream arrays for diagnostic/validation subset sources), plus `holdout_ch0_scores.npy` and `holdout_ch1_scores.npy`, plus frozen arrays (`frozen_fleurs_train_scores.npy`, `frozen_audioset_scores.npy`).
- Offline verification CLI: `python3 kws/verify_model.py --model-dir <model-dir>` (checks model SHA-256, `weights_folded.npz` shapes, `deploy_config.json` consistency including relative `onnx` resolution, ONNX `features`/`score` names and shapes, linearity/no-sigmoid, and ONNX vs `X @ w + b` parity — see [`kws/README.md`](../kws/README.md)).

### 13.2 Exact checks we ran ourselves on those published files (results verified)

1. **ONNX graph and folded weights check** (Python `onnx` + `numpy` on `hf/hermes-wake-pl/` files):
   - IR version **`8`**, opset **`17`**, producer **`pytorch 2.6.0`**.
   - Input `features` shape **`['batch', 8960]`**, output `score` shape **`['batch']`**.
   - Node `op_type` list: **`Gemm`, `Constant`, `Squeeze`** (no `Sigmoid`).
   - `lin.weight` vs `weights_folded.npz` `w` max abs difference: **`0.0`**; `lin.bias` = **`-4.136007308959961`** (matches `weights_folded.npz` `b` exactly).
   - Computed weight norm `‖w‖₂ = 16.9445` (`~16.94`), `max|w| = 1.1320` (`~1.13`).
2. **Numpy-vs-ONNX logit parity on published `eval/scores/` pairs:**
   - Paired `scores_<key>.npy` with `onnx_scores_<key>.npy` for all **7** matching suffixes found in `scores/` (`negval_bg`, `fleurs_test_cont`, `negval_nm`, `synthetic_val`, `val_real_a`, and the two subset source stream arrays):
   - Per-pair maximum absolute difference range: **`7.6293945e-6` to `2.6702881e-5`** (computed via `np.max(np.abs(a - b))`):
     - `negval_bg`: `8.583e-6`; `fleurs_test_cont`: `1.144e-5`; `negval_nm`: `1.192e-5`; `synthetic_val`: `2.670e-5`; `val_real_a`: `1.144e-5`; two stream arrays: `7.629e-6` each.
3. **Threshold re-derivation from published ONNX `calA` arrays:**
   - Inputs: `onnx_scores_negval_bg.npy` (`15,000` rows, max `11.797252`) and `onnx_scores_fleurs_test_cont.npy` (`31,501` rows, max `8.392984`).
   - Method: `hours = (len(sbg) + len(sft)) * 0.24 / 3600` (`3.1000666666666667`), `max_events = floor(budget * hours + 1e-9)`, candidate array `np.unique(concatenate([sbg, sft, [max(sbg.max(), sft.max()) + 1.0]]))`, ascending binary search for smallest `T` with `event_count(sbg, T, 9) + event_count(sft, T, 9) <= max_events` (where `event_count` updates `last` only on counted indices `i - last >= 9`).
   - Re-derived results on published arrays — **exact match to JSON `T_logit_exact` for all six budgets**:
     - budgets `0.0`, `0.05`, `0.1` → `12.79725170135498`
     - budgets `0.33`, `0.5` → `11.79725170135498`
     - budget `1.0` → `10.738729476928711`
4. **Holdout metrics computed from published arrays and JSON segment metadata:**
   - Loaded `holdout_ch0_scores.npy` and `holdout_ch1_scores.npy` from `hf/hermes-wake-pl/eval/scores/` (`125` rows each) and `segments_json_metadata` from `holdout_eval_win_kws_v1_locked_final.json` (`20` segments; `5` with `text == "Hermes"`). Only numeric `start`/`end` and `text` fields were used.
   - Label times `t = (np.arange(len(p)) * 3 + 1) * 0.08`:
     - Production `event_count` (`cooldown=9`, update `last` only on counted events) at `T = 12.79725170135498` → **`5` on `ch0` and `5` on `ch1`**, at row indices **`[7, 17, 35, 44, 53]`** on both channels. First-crossing scores at those rows (4 decimals): `ch0` `[16.9131, 27.8282, 27.4948, 22.8584, 25.6007]`, `ch1` `[24.0821, 33.3961, 31.4422, 30.5374, 21.5515]`.
     - Chained interval envelope count (update last row on every above-threshold row, new envelope at gap `>= 9`) → **`3` on both channels** with intervals matching JSON `event_intervals_row_t_s` verbatim. Above-threshold row count = **`13`** per channel.
     - Strict segment-span max (`start <= t <= end`):
       - 5 `"Hermes"`-labelled segments maxima: `ch0` `[16.9131, 42.5238, 28.5957, 22.8584, 25.6007]` (min `16.9131`), `ch1` `[24.0821, 50.3260, 31.4422, 30.5374, 21.5515]` (min `21.5515`).
       - 15 non-`Hermes` segments maximum: **`3.0423`** on `ch0`, **`2.6853`** on `ch1` → bounds `≤3.05` / `≤2.69` and target lower bounds `≥16.91` / `≥21.55` all confirmed.
5. **Poisson confidence intervals and sigmoid values (computed in Python):**
   - Exact CDF function `cdf(k, l) = sum_{i=0}^{k} exp(-l) * pow(l, i) / i!` evaluated by direct series, inverted by 200-step bisection on expected-count `l = λT` (`f(mid)` monotonic), divided by `T` hours:
     - `k=0, T=3.1000666666666667`: two-sided 95% `[0, 1.189936]`/h; one-sided 95% upper `0.966344`/h.
     - `k=0, T=3.00`: two-sided 95% `[0, 1.229626]`/h; one-sided 95% upper `0.998577`/h.
     - `k=2, T=10.138297413194445`: two-sided 95% `[0.023891, 0.712614]`/h; one-sided 95% upper `0.620991`/h.
     - `k=0, T=30/3600` (`0.0083333 h`): two-sided 95% upper `442.665534`/h (`~443/h`); one-sided 95% upper `359.487873`/h.
     - Hours needed for 0-event one-sided 95% upper `< 0.1/h`: `-ln(0.05)/0.1 = 29.957323 h`.
   - Sigmoid at `T` values computed with `1/(1+math.exp(-T))` (float64) and `np.float32(1)/(np.float32(1)+np.exp(np.float32(-T)))` (`float32`) — exact decimals in Section 9.4 table.

---

## 14. Model license, provenance, and third-party credits

### Model license and provenance (Polish `hermes-wake-pl`)

- **Model weights license: MIT.** The Polish wake-word model weights (`hermes_win_linear_dyn.onnx` and `weights_folded.npz` in `hermes-wake-pl`, plus derived linear-probe weights redistributed from them) are **released under the MIT license** by the project owner, who holds ownership of the model weights. License text for model artifacts is distributed with the model repository (`LICENSE`), and repository code in **`hermes-l05g`** (`https://github.com/handmade0octopus/hermes-l05g`) is also MIT-licensed.
  - Links (placeholders intentionally kept): model card `https://huggingface.co/sorekuk/hermes-wake-pl` and GitHub repository `https://github.com/handmade0octopus/hermes-l05g`.
- **Model provenance (complete statement):** the released Polish linear probe was **trained on a combination of real and synthetic speech** — trained on real and synthetic speech recordings (positive utterances plus hard/contextual negatives for calibration and evaluation). Training recordings are not redistributed. No further provenance or production recipe of the training voices is stated here.
- **Evaluation results and metrics:** aggregate metric tables and score arrays published in `hf/hermes-wake-pl/eval/` are provided to reproduce the numbers in this retrospective (`verify_model.py`, `score_wav.py`, and JSON/array checks in Section 13).

### Software and model-architecture credits (general library credits only)

| Software / model component | Role in project or experiments | License |
|---|---|---|
| Project source code in **`hermes-l05g`** (`server/`, `speaker/` own sources, `kws/` scripts, `docs/`) | Original bridge, C++ daemons, KWS wrappers, training/eval scripts written for this project | **MIT** |
| **`faster-whisper` / CTranslate2 / Whisper `large-v3-turbo` (`mobiuslabsgmbh/faster-whisper-large-v3-turbo`)** | Frozen encoder for `WhisperWinKws` (`model.model.encode` `int8` on CUDA) and command/preview ASR via `transcribe`; not redistributed in this repo — fetched from upstream Hugging Face or local cache | **MIT** |
| **`openWakeWord` (`dscripka/openWakeWord`)** | Research framework for early `16×96` feature and `auto_train` experiments (v1–v8 failed approaches) and upstream open-source wake-word training ideas. **The released `hermes-wake-pl` model does not use openWakeWord `16×96` features or head** | **Apache-2.0** |
| **`pyopen-wakeword`** | Optional CPU TFLite KWS runtime package used by `server/pyopen_kws_wake.py` (`pyopen_wakeword` backend) | **Apache-2.0** |
| **`hey_hermes.tflite` (Nous Research, `NousResearch/hermes-agent`)** — bundled at `server/models/hey_hermes.tflite` | Optional English **"Hey Hermes"** CPU TFLite wake model via `pyopen_wakeword`. **Nous Research's model — not trained by this project**; upstream README notes trained with openWakeWord pipeline. Upstream MIT license text included at `server/models/LICENSE-hermes-agent.txt` | **MIT** (model); **Apache-2.0** (openWakeWord / pyopen-wakeword runtime) |
| **Raven (`rhasspy/rhasspy-wake-raven`)** | Optional legacy template/DTW KWS backend (`server/raven_wake.py`, `raven` selector) — requires user's own `.wav` templates | **MIT** |

Related research tooling referenced in experiments (software architectures/methods, not final model frontend): LFM3-Audio 2B audio model architecture probed as an alternative teacher/ASR candidate (not adopted), microWakeWord (candidate architecture whose preparation was halted before training), `llama.cpp` (`libllama` / `libmtmd` libraries used for local inference/extraction experiments), ONNX Runtime (`onnxruntime`, CPU inference of tiny linear/ONNX heads), PyTorch (probe fitting offline). See each upstream repository for its own license terms.

### Evaluation and calibration negative datasets (with dataset credits)

These public datasets were used for **negative evaluation, stress testing, and negative threshold calibration** — not redistributed in this GitHub repository or model repository:

| Dataset / mirror | Role in evaluation and calibration | License / terms |
|---|---|---|
| **FLEURS (`google/fleurs`, `pl_pl`)** — `https://huggingface.co/datasets/google/fleurs` | Negative calibration and negative evaluation speech: `fleurs_test_cont` continuous FLEURS **`test`** speech in `calA` (`~2.1 h`, part of `3.10007 h` calibration span) and frozen negative `fleurs_train` corpus (**`2,841` WAVs, `9.1799 h`** of the `10.1383 h` frozen negative corpus). Also used as clean/read Polish reference speech for ASR WER benchmarks (`pl_pl` `test`) | **CC BY 4.0** (Creative Commons Attribution 4.0 International) — credit Google FLEURS dataset (`google/fleurs`) |
| **AudioSet evaluation mirror** (AudioSet clips via the `agkphysics/AudioSet` mirror on Hugging Face — `https://huggingface.co/datasets/agkphysics/AudioSet`) | Negative background streams for `calA` calibration (`negval_bg` **`1 h`** stream) and frozen negative evaluation (`audioset_frozen` **`348` clips, `0.9584 h`** of the `10.1383 h` frozen corpus); also ambient background beds in streaming evaluation checks | Per upstream dataset listing, **annotations CC BY 4.0**; **underlying audio clips originate from YouTube** — used locally for negative calibration/evaluation only and **not redistributed**. Users must comply with YouTube terms and original content creators' rights |

Additional negative feature baselines in **failed** early OWW runs used upstream openWakeWord ACAV negative feature sample arrays (downloaded from openWakeWord's published feature datasets for local experiments) — used for negative classifier features only and never redistributed here.
