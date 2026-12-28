# Evaluation artifacts — provenance, sanitization, and parity notes

This directory contains the evaluation metadata JSON files and per-row score arrays behind the tables in the [model card](../README.md). **No audio files are included**: every `.npy` file is a 1-D `float32` array of **raw logit** scores, one score per `0.24 s` probe row.

Recompute every threshold, event-count, false-alarm-rate, Poisson confidence interval, holdout-interval, and score-parity number in the model card locally with only `numpy` installed:

```bash
python eval/recompute_metrics.py
# Optional: also run hermes_win_linear_dyn.onnx in onnxruntime CPU and compare to X @ w + b:
python eval/recompute_metrics.py --onnx hermes_win_linear_dyn.onnx
# Optional: evaluate custom logit thresholds:
python eval/recompute_metrics.py --thresholds 12.79725170135498 11.79725170135498 10.738729476928711
```

On the published files, `recompute_metrics.py` passes **79/79** cross-checks without `--onnx` and **82/82** with `--onnx` (adding SHA-256, input/output names, output shape, and ONNX-vs-`X @ w + b` weight parity).

---

## 1. Score arrays (`eval/scores/`) — published names and contents

All 18 `.npy` files are **1:1 byte-identical copies** of the original saved arrays (verified by SHA-256 equality before and after publication); only their on-disk filenames are neutral published names (internal filenames omitted here). The table below maps **published filename → contents** directly. Several historical internal arrays used a `probs` suffix in their filenames despite containing **raw logits**, not probabilities — values routinely exceed `1.0` (e.g., max `17.7822` on frozen FLEURS train, `17.0115` on near-miss stress, `33.533` on the real-speech validation subset array). Published `.npy` filenames therefore consistently use `_scores.npy`, and `results_win_kws.json` / `frozen_10h_win_kws_v1.json` both record `"score_type": "logit"`.

| Published file (`eval/scores/`) | Rows | Row-grid duration (`rows × 0.24 s`) | Contents |
|---|---:|---:|---|
| `scores_negval_bg.npy` | 15,000 | `1.00000 h` | NumPy folded `w, b` logits on `negval_bg` (1 h negative background calibration stream) |
| `scores_fleurs_test_cont.npy` | 31,501 | `2.10007 h` | NumPy folded logits on `fleurs_test_cont` (2.10007 h FLEURS `test` negative speech, CC BY 4.0) |
| `scores_negval_nm.npy` | 15,000 | `1.00000 h` | NumPy folded logits on `negval_nm` (1 h near-miss stress negative stream, measured separately) |
| `scores_synthetic_val.npy` | 15,480 | `1.03200 h` | NumPy folded logits on `synthetic_val` (synthetic-voice validation stream) — renamed to neutral stream filename (internal filename omitted) |
| `scores_val_real_a.npy` | 125 | `0.00833 h` | NumPy folded logits on `val_real_a` (real-speech validation subset, 30 s recording — JSON key `"s2"`) — renamed to neutral stream filename |
| `scores_speaker_b.npy` | 125 | `0.00833 h` | NumPy folded logits on the `speaker_b` stream (scored by `speaker_b_val` and `speaker_b_train4_diag` groups) — neutral filename |
| `scores_speaker_c.npy` | 125 | `0.00833 h` | NumPy folded logits on the `speaker_c` stream (scored by `speaker_c_diag` group) — neutral filename |
| `onnx_scores_negval_bg.npy` | 15,000 | `1.00000 h` | ONNX logit scores (head run via `onnxruntime` CPU on offline `B` features) on `negval_bg` |
| `onnx_scores_fleurs_test_cont.npy` | 31,501 | `2.10007 h` | ONNX logit scores on `fleurs_test_cont` |
| `onnx_scores_negval_nm.npy` | 15,000 | `1.00000 h` | ONNX logit scores on `negval_nm` |
| `onnx_scores_synthetic_val.npy` | 15,480 | `1.03200 h` | ONNX logit scores on `synthetic_val` (neutral published filename) |
| `onnx_scores_val_real_a.npy` | 125 | `0.00833 h` | ONNX logit scores on `val_real_a` (neutral published filename) |
| `onnx_scores_speaker_b.npy` | 125 | `0.00833 h` | ONNX logit scores on `speaker_b` stream |
| `onnx_scores_speaker_c.npy` | 125 | `0.00833 h` | ONNX logit scores on `speaker_c` stream |
| `frozen_fleurs_train_scores.npy` | 140,074 | `9.33827 h` (array rows) / `9.17988 h` (official clip-only hours) | Logits on frozen FLEURS `train` negative blocks (`fleurs_train` source) |
| `frozen_audioset_scores.npy` | 14,668 | `0.97787 h` (array rows) / `0.95841 h` (official clip-only hours) | Logits on frozen AudioSet negative blocks (`audioset_frozen` source) |
| `holdout_ch0_scores.npy` | 125 | `0.00833 h` | ONNX logits on locked holdout channel 0 |
| `holdout_ch1_scores.npy` | 125 | `0.00833 h` | ONNX logits on locked holdout channel 1 |

**Why threshold tables use `onnx_scores_*.npy` (and reproduce `results_win_kws.json` with exact float equality):** `results_win_kws.json` records `"onnx_logit_parity_note": "ONNX outputs raw logits (float32); thresholds T_logit_exact computed on ONNX calA logits."` Running `neg_threshold_exact` on `onnx_scores_negval_bg.npy` and `onnx_scores_fleurs_test_cont.npy` reproduces all six `T_logit_exact` values in `results_win_kws.json` **with exact float equality** (`12.79725170135498` for budgets `0.0` / `0.05` / `0.1`; `11.79725170135498` for `0.33` / `0.5`; `10.738729476928711` for `1.0`) and exact `ev_bg` (`0, 0, 0, 1, 1, 3`), `ev_fleurs_test` (all `0`), `nm_stress_ev` (`2, 2, 2, 5, 5, 5`), and rates.

By contrast, NumPy-fold `scores_negval_bg.npy` has max `11.797252655029297` (vs ONNX `11.79725170135498`) because of float32 matmul accumulation differences between NumPy and ONNX `Gemm`. Deriving thresholds from `scores_*.npy` instead of `onnx_scores_*.npy` shifts `T_logit_exact` slightly (to `12.797252655029297`, `11.797252655029297`, `10.738728523254395`) and changes the boundary event count at budget `1.0` evaluated at the unadjusted `10.738729476928711` from 3 (ONNX) to 2 (NumPy). This is float32 rounding near a threshold placed exactly `1.0` above the max calibration score (budget `0.0`: `T = max(calA) + 1.0`), not a model difference.

---

## 2. Exact transformations applied to JSON files

Every retained numeric value and string is **100% unchanged** from the original files (verified by recursive type-and-value comparison in Python).

Internal speaker-specific labels and internal stream identifiers used during evaluation were replaced by neutral generic labels (`speaker_b_val`, `speaker_b_train4_diag`, `speaker_c_diag`, `synthetic_val`, `val_real_a`) in JSON keys and `.npy` filenames where needed for consistency. Numeric values are completely unchanged. Original internal labels are omitted here per publication policy.

### `eval/results_win_kws.json`
1. Top-level `"onnx"` set to `"hermes_win_linear_dyn.onnx"` (original internal path replaced; `<original path redacted>`).
2. **Omitted top-level metadata fields** (omitted from publication per model owner's provenance policy; numeric evaluation results unaffected):
   - `pos_kinds`
   - `fit_streams`
   - `offs_selection`
3. Inside every `tables[<budget>]` object, metric keys are neutral labels (all values and remaining keys unchanged, including `s2` kept verbatim as a JSON key):
   - `"s2"` — retained as JSON key `"s2"`; described in prose/tables as `val_real_a` ("real-speech validation subset A").
   - `"speaker_b_val"` — real-speech validation subset B (neutral key name retained).
   - `"speaker_b_train4_diag"` — diagnostic subset (neutral key name retained).
   - `"speaker_c_diag"` — diagnostic subset (neutral key name retained).
   - Synthetic-validation metric keys renamed to **`"synthetic_val"`** and **`"synthetic_val_bg_ev_per_h"`** (internal stream-name keys replaced; original key strings omitted).
   - `T_logit_exact`, `p_thresh_exact`, `ev_bg`, `ev_fleurs_test`, `ev_calA_per_h`, and `nm_stress_ev` / `nm_stress_per_h` keys and all values unchanged.
4. All retained top-level geometry/evaluation fields are untouched: `step_s`, `win_ticks`, `feat_f`, `offs`, `span_bins`, `cooldown_frames`, `offs_selected` (`"mid7"`), `fold_parity_max_abs`, `calA_hours`, `tables`, `onnx_parity_max_abs`, `score_type`, `onnx_output_name`, `onnx_logit_parity_note`.

### `eval/frozen_10h_win_kws_v1.json`
1. Top-level `"onnx"` replaced with `"hermes_win_linear_dyn.onnx"` (original internal relative path omitted / `<original internal path redacted>`).
2. Nothing else changed (`hours_by_source`, `total_hours`, `cooldown_frames`, `results_by_threshold`, etc. all byte-value identical after JSON round-trip).

### `eval/holdout_eval_win_kws_v1_locked_final.json`
1. Top-level `"onnx"` replaced with `"hermes_win_linear_dyn.onnx"`.
2. Top-level `"locked_files"` list (25 internal relative file paths) removed; **`"locked_files_count": 25` retained** unchanged.
3. Inside each item of `"segments_json_metadata"`, the `"path"` field removed; `"start"`, `"end"`, `"rms"`, and `"text"` unchanged.
4. Note on `"text"` values: these are verbatim Whisper ASR transcriptions in Polish (including `"Wrocław"`, a Polish city name, and `"Wszelkie prawa zastrzeżone"` silence hallucinations). They are retained verbatim because they are the segment labels analyzed in the card; several are ASR hallucinations on quiet non-speech audio, **not human-verified transcripts**.

---

## 3. Legacy parity fields in `results_win_kws.json` (purely numerical explanation)

Both legacy fields are kept untouched so historical metadata is not silently edited. Here is what they mean mathematically and numerically:

### `fold_parity_max_abs = 35.20003128051758` — verification-input normalization mismatch, NOT a folding error
- The linear probe trainer fits a `nn.Linear(in_dim, 1)` on **standardized** inputs: during training it computes `xb = (X - mu) / sd` before calling `model(xb)` and attaches `model.mu` and `model.sd` afterwards. Thus `m(x)` expects **already-normalized** input `(x - mu) / sd`; scoring raw features via the model requires normalizing first (`(x - mu)/sd` then `m(...)`).
- The historical check computed `m(Xs_chk)` directly on **raw un-normalized** `X` and compared the 3-model mean against `score_folded(X, w, b)` (which evaluates `X @ w_raw + b_raw` in **raw** feature space with `w_raw = w_n / sd` and `b_raw = b_n - sum(mu * w_n / sd)`). Comparing raw-space logits to unnormalized-space outputs on features with non-zero `mu` naturally gives a large difference (`35.2`).
- Folding a linear ensemble is algebraically exact:
  `m_i(x) = (w_{n,i}/sd_i)·x + (b_{n,i} - mu_i·(w_{n,i}/sd_i))`, whose mean over models `i` is `W_fold·x + B_fold` with `W_fold = mean_i(w_{n,i}/sd_i)` and `B_fold = mean_i(b_{n,i} - mu_i·(w_{n,i}/sd_i))`. Only float32 rounding (`~1e-5`) separates the folded dot product from averaged model logits.
- Independent verification on shipped files:
  - `weights_folded.npz["w"]` equals ONNX `lin.weight` with max abs diff **`0.0`**, and `weights_folded.npz["b"]` equals `lin.bias` (`-4.136007308959961`).
  - `f(0)` on the ONNX model equals the bias (`-4.1360073`), and `f(3x) - f(0)` equals `3·(f(x) - f(0))` within float32 rounding (`~3.6e-5`), confirming a pure linear head without sigmoid.
  - Public `kws/whisper_win_kws.py` performs its fold-parity check using normalized model scoring and asserts `fold_diff < 1e-3`.

### `onnx_parity_max_abs = 1.0` — stale value from an intermediate sigmoid export
- The historical export script initially exported a sigmoid head (`torch.sigmoid(self.lin(x))`) with input name `"features"` and output name `"prob"`, and recorded `onnx_parity_max_abs` for that sigmoid model. The model was subsequently exported to output **raw logits** named `"score"` (`"score_type": "logit"`, `"onnx_output_name": "score"`, `"onnx_logit_parity_note"` added), leaving the old sigmoid-export `onnx_parity_max_abs` value (`1.0`, typical scale for sigmoid outputs in `[0, 1]`) in the JSON as stale metadata.
- Verified parity on the actual shipped artifacts:
  - Weights match `0.0` (`w` and `b` vs ONNX `lin.weight`/`lin.bias`).
  - Comparing saved `scores_*.npy` against `onnx_scores_*.npy` across all **7 streams / 77,356 rows** (labels below are neutral published suffixes):

    | Stream suffix | Published files | Rows | max \|NumPy fold − ONNX logit\| |
    |---|---|---:|---:|
    | `negval_bg` | `scores_negval_bg.npy` / `onnx_scores_negval_bg.npy` | 15,000 | `8.583069e-06` |
    | `fleurs_test_cont` | `scores_fleurs_test_cont.npy` / `onnx_scores_fleurs_test_cont.npy` | 31,501 | `1.144409e-05` |
    | `negval_nm` | `scores_negval_nm.npy` / `onnx_scores_negval_nm.npy` | 15,000 | `1.192093e-05` |
    | `synthetic_val` | `scores_synthetic_val.npy` / `onnx_scores_synthetic_val.npy` | 15,480 | `2.670288e-05` |
    | `val_real_a` | `scores_val_real_a.npy` / `onnx_scores_val_real_a.npy` | 125 | `1.144409e-05` |
    | `speaker_b` | `scores_speaker_b.npy` / `onnx_scores_speaker_b.npy` | 125 | `7.629395e-06` |
    | `speaker_c` | `scores_speaker_c.npy` / `onnx_scores_speaker_c.npy` | 125 | `7.629395e-06` |
    | **Total** | 14 `.npy` arrays compared pairwise | **77,356** | **`2.6702880859375e-05`** |

    The `2.67e-5` residual is float32 matrix-multiplication accumulation-order rounding (ONNX `Gemm` with `transB=1` via `onnxruntime` CPU vs NumPy `X @ w + b`).
  - Running the shipped ONNX on 512 standard-normal random 8,960-dimensional vectors vs `X @ w + b` from `weights_folded.npz` gives max abs diff **`3.0517578125e-05`**, with 1-D output shape `(N,)`.
  - Public `kws/export_win_onnx.py` exports folded `(w, b)` directly as raw logits (`features` → `score`, `Gemm` + `Squeeze`, opset 17, dynamic batch) and asserts ONNX-vs-NumPy parity `< 1e-4` at export time.

---

## 4. Calibration and frozen negative datasets (evaluation context) and duration conventions

Evaluation/calibration negative streams and their licenses:
- **`calA` calibration negatives (3.10007 h row-grid total):** `negval_bg` (`1.000 h` negative background stream from our validation corpus) + `fleurs_test_cont` (`2.10007 h` continuous FLEURS `test` negative speech from `google/fleurs`, `pl_pl`, **CC BY 4.0**). Near-miss stress stream `negval_nm` (`1.000 h`, ~680 near-miss phrase utterances) was measured separately and never included in `calA` or in `neg_threshold_exact`.
- **Frozen negative corpus (10.13830 h official clip-only hours):** `fleurs_train` (`2,841` FLEURS `train` negative WAVs, `google/fleurs`, **CC BY 4.0**) + `audioset_frozen` (`348` frozen AudioSet clips via `agkphysics/AudioSet`; annotations **CC BY 4.0**, underlying audio from YouTube — used internally for negative testing only and **not redistributed**).

### Why multiplying frozen `.npy` lengths by `0.24 s` differs from `hours_by_source`
- **`hours_by_source` in `frozen_10h_win_kws_v1.json`:** `n_samples_orig / 16000 / 3600` — sum of **decoded source clip durations only**, excluding the `0.2 s` silence appended after each clip.
- **What was scored and saved in `.npy`:** clips concatenated with `0.2 s` silence after each clip into `~1800 s` blocks; each block encoded on the `0.24 s` row grid (tick and row counts rounded up). `event_count` was computed **per block** and summed across blocks (cooldown resets at block boundaries).

Exact reconciliation (verified with Python):

| Source | Clips | Clip-only duration (JSON `hours_by_source`) | Array rows | Row-grid duration (`rows × 0.24 s`) | Difference | From 0.2 s gaps | Row-grid/block rounding |
|---|---:|---:|---:|---:|---:|---:|---:|
| `fleurs_train` | 2,841 | `33,047.58 s` (`9.17988333 h`) | 140,074 | `33,617.76 s` (`9.33826667 h`) | `570.18 s` | `568.20 s` (`2841 × 0.2 s`) | `1.98 s` |
| `audioset_frozen` | 348 | `3,450.2907 s` (`0.95841408 h`) | 14,668 | `3,520.32 s` (`0.97786667 h`) | `70.0293 s` | `69.60 s` (`348 × 0.2 s`) | `0.4293 s` |
| **Total** | — | **`36,497.8707 s` (`10.13829741 h`)** | **154,742** | **`37,138.08 s` (`10.31613333 h`)** | **`640.2093 s`** | `637.80 s` | `2.4093 s` |

Official rates in `frozen_10h_win_kws_v1.json` and the model card divide by official clip-only `hours_by_source`:
- Default `T = 12.79725170135498`: `2 / 10.13829741 = 0.19727 / h` (official) vs `2 / 10.31613333 = 0.19387 / h` (array-row duration). Both exceed the `< 0.1 / h` gate — **the gate fails under either convention**.

Cleaned `kws/eval_frozen_win.py` additionally records `scored_block_hours_by_source` (block durations including gaps) and `events_per_scored_block_hour` alongside `hours_by_source` in newly generated reports, while keeping `events_per_h` on `hours_by_source` for schema comparability.

---

## 5. Holdout counting, timestamps, and near-miss overlap details

Scope and labels: the holdout is **a single 30.0 s recorded two-channel session** (`125` probe rows per channel, `0.24 s` row step), evaluated once at locked threshold after freeze. Segment labels come from **Whisper ASR metadata, not human-verified transcripts**: multiple quiet segments (low int16 RMS ~214–450) were transcribed by Whisper as `"Wszelkie prawa zastrzeżone"` ("all rights reserved"), a classic Whisper silence hallucination.

Counting and timestamp conventions:
- Row `r` label time: `tt[r] = (3*r + 1) * 0.08` s. `B_r` averages encoder frames `84:88` corresponding to 80 ms tick `j = 3*r` (`[0.24*r, 0.24*r + 0.08)` s acoustic tick) inside the 2.0 s window `[(0.24*r - 1.68), (0.24*r + 0.32))` s.
- Reported `event_intervals_row_t_s` start = `round(tt[idx] - 0.08, 2) = round(0.24*idx, 2)` and end = `round(tt[idx], 2)`.
- **Interval envelopes (3 per channel in JSON):** `eval_holdout_win.py` grouped above-threshold rows into intervals whenever `idx - last_above_row_in_interval >= 9`, updating `last_above_row_in_interval` on **every above-threshold row** (chained merging):
  - `ch0` (max score `42.5238`, p99 `29.2058`): `[[1.68, 2.0], [4.08, 4.64], [8.4, 13.28]]`
  - `ch1` (max score `50.326`, p99 `35.5571`): `[[1.68, 2.0], [4.08, 4.64], [8.4, 13.04]]`
- **`event_count` / production online trigger semantics (5 events per channel):** streaming runtime `WhisperWinKwsWake` and `event_count` update `last_event_row` **only when an event is counted**. On both channels this gives **5 events** at rows `[7, 17, 35, 44, 53]`, tick-start times `[1.68, 4.08, 8.40, 10.56, 12.72]` s and label times `[1.76, 4.16, 8.48, 10.64, 12.80]` s. Each event lies inside one of the 5 ASR-labelled `"Hermes"` segments:
  - `[1.55, 2.06]` s `"Hermes"`: `2` above-threshold rows per channel (max logit `16.91` ch0 / `24.08` ch1).
  - `[4.04, 4.60]` s `"Hermes"`: `2` above-threshold rows per channel (max logit `42.52` ch0 / `50.33` ch1).
  - `[8.31, 8.99]` s `"Hermes"`: `3` above-threshold rows per channel (max logit `28.60` ch0 / `31.44` ch1).
  - `[10.26, 11.09]` s `"Hermes"`: `2` above-threshold rows per channel (max logit `22.86` ch0 / `30.54` ch1).
  - `[12.70, 13.00]` s `"Hermes"`: `1` above-threshold row by label time per channel (`r = 53`, label time `12.80` s, max logit `25.60` ch0 / `21.55` ch1).
  So `event_count` / online triggers hit **5/5** labelled `"Hermes"` segments as **5 separate KWS events**, while the JSON envelope summary displays them as **3 merged intervals**.
- **Near-miss `"Wrocław"` segments** (ASR-labelled at `[0.00, 1.30]`, `[5.56, 6.73]`, `[12.16, 12.41]` s):
  - **Zero above-threshold rows have label time `tt[r]` inside any of the three `"Wrocław"` segments on either channel.** Maximum logits on rows with `tt[r]` inside them:
    - `[0.00, 1.30]` s: `0.07` (ch0), `1.38` (ch1)
    - `[5.56, 6.73]` s: `3.04` (ch0), `2.69` (ch1)
    - `[12.16, 12.41]` s: `-2.33` (ch0), `-1.70` (ch1)
  - **Wall-clock interval overlap caveat:** the third *reported envelope* (`[8.4, 13.28]` ch0 / `[8.4, 13.04]` ch1) spans across `[12.16, 12.41]` on a wall-clock basis because it bridges from above-threshold rows of the `10.26–11.09` s utterance (last above row `44` label time `10.64` s, or `45` at `10.88` s on ch0) to row `53` (label time `12.80` s): consecutive above-threshold indices differ by `8` on ch0 (`53 - 45 = 8 < 9`) and `7` on ch1 (`53 - 46 = 7 < 9`), so chained grouping merged them into one envelope spanning the quiet audio between. All intervening rows (`r = 46..52` on ch0, `r = 47..52` on ch1) are **below threshold**. There were **no detections on `"Wrocław"` itself**.
- **Small-sample bound:** zero non-target detections inside tiny near-miss spans cannot bound hourly false-alarm rate. Even if the **entire 30 s recording** had 0 events, the exact two-sided 95% Poisson confidence interval on its rate would be `0.000 – ~443/h` (`3.68888 events / (30/3600 h) = 442.67/h`).

Finally, the scope limits remain: **one 30 s recorded session**, evaluated once at a locked threshold, with **Whisper-generated unverified segment labels** and a **limited set of voices**. It is not an independent multi-speaker benchmark.
