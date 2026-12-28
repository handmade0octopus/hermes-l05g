#!/usr/bin/env python3
"""Whisper large-v3-turbo sliding-window encoder KWS: feature encoding, probe fitting, export.

Model architecture (released `hermes_win_linear_dyn.onnx` recipe):
  - Features `B_k` on exact 2.0 s sliding windows (32,000 samples at 16 kHz, zero-padded
    outside stream history) stepping every 0.24 s (3 x 80 ms ticks = 3,840 samples):
      * row `r` uses tick `j = 3*r`; window covers samples `[(j-21)*1280, (j+4)*1280)`;
      * `faster_whisper` `FeatureExtractor(seg, padding=0)` -> log-mel `(128, 200)`;
      * CTranslate2 encoder (`model.model.encode`) -> `(100, 1280)` frames at 20 ms;
      * `B_r = mean(out[84:88], axis=0)` (4 frames = 80 ms at tick `j`, 1,280 floats);
      * nominal label time of row `r` is `t_row = (3*r + 1) * 0.08` s.
  - Temporal probe input: concatenation of `B` at offsets `offs` (default selected
    `[-4, -3, -2, -1, 0, 1, 2]`) -> `7 * 1280 = 8960` float32 features.
  - Head: linear raw-logit probe ensemble (seeds 0, 1, 2) folded algebraically into one
    linear `(w, b)` on raw features, exported directly as ONNX `features` -> `score`
    (no sigmoid, opset 17, dynamic batch) via `export_win_onnx.py`.

Workspace layout (all under `--work-dir`, default `./kws_work`):
  streams/      16 kHz mono PCM16 WAVs built by `build_streams.py` (`<key>.wav`)
  manifests/    placement & utterance JSON manifests (`d2_placements.json`,
                `train_placements.json`, `s2_utterances.json`,
                `speaker_b_utterances.json`, `speaker_b_val_stems.json`,
                `speaker_c_utterances.json`, `wilga_val_placements.json`)
  feat/         cached float32 `<stem>_B.npy` matrices of shape `(n_rows, 1280)`
  model/        `fit` / `fit_full` outputs: `hermes_win_linear_dyn.onnx`,
                `weights_folded.npz`, `deploy_config.json`, `results_win_kws.json`,
                `scores_<key>.npy` (NumPy fold) and `onnx_scores_<key>.npy` (ONNX logits)

Commands (torch is needed only for `fit_pilot` / `fit` / `fit_full`, never for `encode`):
  python kws/whisper_win_kws.py encode --mode full --work-dir work --whisper-model mobiuslabsgmbh/faster-whisper-large-v3-turbo
  python kws/whisper_win_kws.py fit --work-dir work --lock-file work/holdout-lock.json
  python kws/whisper_win_kws.py fit_pilot --work-dir work

Threshold discipline:
  Thresholds (`tables`) are calibrated ONLY on `calA` (`negval_bg` + `fleurs_test_cont`),
  computed from ONNX raw logits with cooldown 9 rows. `negval_nm` (near-miss stress) is
  reported separately and never enters `calA` or threshold selection.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import math
from pathlib import Path
import sys
import time
import wave

import numpy as np

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

SR = 16000
SAMPLES_PER_TICK = 1280                         # 80 ms
STEP_TICKS = 3                                  # 0.24 s row step
STEP_S = STEP_TICKS * SAMPLES_PER_TICK / SR     # 0.24
WIN_TICKS = 25                                  # 2.0 s window
WIN_SAMPLES = WIN_TICKS * SAMPLES_PER_TICK      # 32,000 samples
FEAT_TICK_OFF = 21                              # tick j offset from window start
FEAT_F0, FEAT_F1 = 4 * FEAT_TICK_OFF, 4 * (FEAT_TICK_OFF + 1)  # 84, 88
DIM = 1280
MIN_TRAIN_ROW = 6                               # skip first 6 cold-start rows during fitting
COOLDOWN_FRAMES = int(math.ceil(2.0 / STEP_S - 1e-9))  # 9 frames = 2.16 s

POS_KINDS = ("wilga_pos", "real_pos", "ctx_pos")
DEFAULT_OFFS = (-4, -3, -2, -1, 0, 1, 2)
PILOT_OFFS = (-3, -2, -1, 0, 1, 2, 3)
DEFAULT_WHISPER_MODEL = "mobiuslabsgmbh/faster-whisper-large-v3-turbo"

# Optional evaluation streams scored if their cached B matrices exist.
EVAL_STREAM_CANDIDATES = (
    "negval_bg",
    "fleurs_test_cont",
    "negval_nm",
    "wilga_val_stream",
    "s2_user",
    "speaker_b",
    "speaker_c",
)

CANDIDATE_OFFS = {
    "back6": np.array([-5, -4, -3, -2, -1, 0], dtype=int),
    "mid7": np.array([-4, -3, -2, -1, 0, 1, 2], dtype=int),
    "center7": np.array([-3, -2, -1, 0, 1, 2, 3], dtype=int),
}


@dataclass(frozen=True)
class WorkPaths:
    work_dir: Path
    streams_dir: Path
    feat_dir: Path
    manifest_dir: Path
    model_dir: Path

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> "WorkPaths":
        w = Path(args.work_dir).expanduser().resolve()
        return cls(
            work_dir=w,
            streams_dir=Path(args.streams_dir).expanduser().resolve() if args.streams_dir else w / "streams",
            feat_dir=Path(args.feat_dir).expanduser().resolve() if args.feat_dir else w / "feat",
            manifest_dir=Path(args.manifest_dir).expanduser().resolve() if args.manifest_dir else w / "manifests",
            model_dir=Path(args.model_dir).expanduser().resolve() if args.model_dir else w / "model",
        )

    def stream_wav(self, key: str) -> Path:
        return self.streams_dir / f"{key}.wav"

    def feat_path(self, stem: str) -> Path:
        return self.feat_dir / f"{stem}_B.npy"


def read_wav_f32(path: Path) -> np.ndarray:
    """Read 16 kHz mono 16-bit PCM WAV as float32 (`int16 / 32768.0`)."""
    with wave.open(str(path), "rb") as wf:
        if wf.getnchannels() != 1 or wf.getframerate() != SR or wf.getsampwidth() != 2:
            raise RuntimeError(
                f"Unexpected WAV format {path}: {wf.getnchannels()}ch, {wf.getframerate()}Hz, "
                f"{wf.getsampwidth() * 8}-bit (expected 1ch 16000Hz 16-bit PCM)"
            )
        pcm = np.frombuffer(wf.readframes(wf.getnframes()), dtype="<i2")
    return (pcm.astype(np.float32) / 32768.0).copy()


def wav_num_frames(path: Path) -> int:
    with wave.open(str(path), "rb") as wf:
        return wf.getnframes()


def n_ticks_for(n_samples: int) -> int:
    return (n_samples + SAMPLES_PER_TICK - 1) // SAMPLES_PER_TICK


def n_rows_for(n_samples: int) -> int:
    n_ticks = n_ticks_for(n_samples)
    return (n_ticks + STEP_TICKS - 1) // STEP_TICKS


def window_indices_for_row(s: int) -> tuple[int, int]:
    tick_j = STEP_TICKS * s
    win_start = (tick_j - FEAT_TICK_OFF) * SAMPLES_PER_TICK
    return win_start, win_start + WIN_SAMPLES


def make_labels_80(pls: list[dict], n80: int, step_s: float = 0.08) -> tuple[np.ndarray, np.ndarray]:
    """Return `(labels, guard_mask)` at 80 ms resolution for `POS_KINDS` placements.

    Positive window: `t in [max(act_a, act_b - 0.65), act_b + 0.12]`.
    Guard band (ignored in fitting): `[act_a - 0.35, a)` and `(b, act_b + 0.45]`.
    Includes `ctx_pos` as positive — critical for context-embedded wake words.
    """
    t = (np.arange(n80) + 1) * step_s
    lab = np.zeros(n80, dtype=np.int8)
    guard = np.zeros(n80, dtype=bool)
    for p in pls:
        if p["kind"] in POS_KINDS:
            a = max(p["act_a"], p["act_b"] - 0.65)
            b = p["act_b"] + 0.12
            pm = (t >= a) & (t <= b)
            gm = ((t >= p["act_a"] - 0.35) & (t < a)) | ((t > b) & (t <= p["act_b"] + 0.45))
            lab[pm] = 1
            guard |= (gm & ~pm)
    return lab, guard


def prot_mask_80(pls: list[dict], n80: int, step_s: float = 0.08) -> np.ndarray:
    """Protection mask `[start_s - 0.3, end_s + 0.6]` over `POS_KINDS` placements (includes `ctx_pos`)."""
    t = (np.arange(n80) + 1) * step_s
    prot = np.zeros(n80, dtype=bool)
    for p in pls:
        if p["kind"] in POS_KINDS:
            prot |= (t >= p["start_s"] - 0.3) & (t <= p["end_s"] + 0.6)
    return prot


def window_features(B: np.ndarray, offs: np.ndarray) -> np.ndarray:
    """Concatenate `B` at clipped integer offsets `offs` into `(n, len(offs)*DIM)`."""
    B = np.asarray(B, dtype=np.float32)
    n = len(B)
    if n == 0:
        return np.zeros((0, len(offs) * B.shape[1]), dtype=np.float32)
    offs = np.asarray(offs, dtype=np.int64)
    jgrid = np.clip(np.arange(n)[:, None] + offs[None, :], 0, n - 1)
    return B[jgrid].reshape(n, -1)


def event_count(sc: np.ndarray, T: float, cooldown: int = COOLDOWN_FRAMES) -> int:
    """Exact `event_count` semantics: first `sc[i] >= T` is an event, next counted when `i - last >= cooldown`."""
    ix = np.flatnonzero(np.asarray(sc) >= T)
    if len(ix) == 0:
        return 0
    k = 1
    last = int(ix[0])
    for i in ix[1:]:
        i = int(i)
        if i - last >= cooldown:
            k += 1
            last = i
    return k


def unprotected_events(sc: np.ndarray, prot: np.ndarray, T: float, cooldown: int = COOLDOWN_FRAMES) -> int:
    """Count events on `sc` restricted to unprotected rows `~prot`, with cooldown in original row indices."""
    ok = (~prot) & (sc >= T)
    ix = np.flatnonzero(ok)
    if len(ix) == 0:
        return 0
    k = 1
    last = int(ix[0])
    for i in ix[1:]:
        i = int(i)
        if i - last >= cooldown:
            k += 1
            last = i
    return k


def neg_threshold_exact_multi(
    score_streams: list[np.ndarray],
    hours: float,
    budget_per_h: float,
    cooldown: int = COOLDOWN_FRAMES,
) -> float:
    """Smallest candidate threshold giving `<= floor(budget_per_h * hours + 1e-9)` total events.

    Candidate set = unique score values across all provided streams plus `max(score) + 1.0`.
    Binary search over sorted ascending candidates using exact `event_count` per stream.
    """
    if not score_streams:
        raise ValueError("score_streams must be non-empty")
    max_events = math.floor(budget_per_h * hours + 1e-9)
    all_sc = np.concatenate(list(score_streams) + [np.array([max(float(s.max()) for s in score_streams) + 1.0], dtype=np.float64)])
    cand = np.unique(all_sc)
    lo, hi, best = 0, len(cand) - 1, len(cand) - 1
    while lo <= hi:
        mid = (lo + hi) // 2
        T = float(cand[mid])
        ev = sum(event_count(s, T, cooldown) for s in score_streams)
        if ev <= max_events:
            best, hi = mid, mid - 1
        else:
            lo = mid + 1
    return float(cand[best])


def neg_threshold_exact(sc_bg: np.ndarray, sc_ft: np.ndarray, hours: float, budget_per_h: float) -> float:
    """`calA` two-stream threshold selection using only negative calibration scores."""
    return neg_threshold_exact_multi([sc_bg, sc_ft], hours, budget_per_h, COOLDOWN_FRAMES)


def fold_ensemble(models, dev: str = "cpu") -> tuple[np.ndarray, float]:
    """Fold normalized linear ensemble into one raw-feature linear `(w, b)` (mean of logits).

    Each model `m` satisfies `m((x - mu)/sd) = (w_n/sd).x + (b_n - sum(mu*w_n/sd))` on raw `x`.
    """
    w_sum = None
    b_sum = 0.0
    for m in models:
        w_n = m.net[0].weight.detach().cpu().numpy()[0].astype(np.float64)
        b_n = float(m.net[0].bias.detach().cpu().numpy()[0])
        mu = m.mu.detach().cpu().numpy().astype(np.float64)
        sd = m.sd.detach().cpu().numpy().astype(np.float64)
        w_raw = w_n / sd
        b_raw = b_n - float(np.sum(mu * w_n / sd))
        w_sum = w_raw if w_sum is None else w_sum + w_raw
        b_sum += b_raw
    if w_sum is None:
        raise ValueError("fold_ensemble called with empty model list")
    n = len(models)
    return (w_sum / n).astype(np.float32), float(b_sum / n)


def score_folded(X: np.ndarray, w: np.ndarray, b: float) -> np.ndarray:
    """Score raw features with folded linear weights (`float32` arithmetic as in original)."""
    return (X.astype(np.float32) @ w + np.float32(b)).astype(np.float32)


def load_pl_map(manifest_dir: Path) -> dict:
    """Load optional `d2_placements.json` and `train_placements.json` merged by stream key."""
    pl_map: dict = {}
    for name in ("train_placements.json", "d2_placements.json"):
        p = manifest_dir / name
        if p.is_file():
            pl_map.update(json.loads(p.read_text(encoding="utf-8")))
    return pl_map


def build_XY(keys: list[str], pl_map: dict, paths: WorkPaths, offs: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Build `(X, y)` training matrices from cached `B` matrices and placement manifests."""
    Xs, Ys = [], []
    for k in keys:
        bp = paths.feat_path(k)
        wp = paths.stream_wav(k)
        if not bp.is_file():
            raise FileNotFoundError(f"Missing cached features for stream {k!r}: {bp}. Run `whisper_win_kws.py encode` first.")
        if not wp.is_file():
            raise FileNotFoundError(f"Missing stream WAV for {k!r}: {wp}")
        if k not in pl_map:
            raise KeyError(f"No placements found for stream {k!r} in {paths.manifest_dir} manifests")
        B = np.load(bp)
        pls = pl_map[k]
        nsamp = wav_num_frames(wp)
        n80 = n_ticks_for(nsamp)
        if len(B) != n_rows_for(nsamp):
            raise RuntimeError(f"{k}: cached B rows {len(B)} != expected {n_rows_for(nsamp)} (re-run encode --overwrite if stream changed)")
        lab80, guard80 = make_labels_80(pls, n80)
        tick_js = STEP_TICKS * np.arange(len(B))
        lab = lab80[tick_js]
        guard = guard80[tick_js]
        keep = (~guard) & (np.arange(len(B)) >= MIN_TRAIN_ROW)
        Xs.append(window_features(B, offs)[keep].astype(np.float32))
        Ys.append(lab[keep].astype(np.float32))
    return np.concatenate(Xs), np.concatenate(Ys)


def _load_json_list_or_empty(path: Path) -> list:
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []


def person_tables(sc: dict[str, np.ndarray], T: float, manifest_dir: Path) -> dict:
    """Per-utterance peak-in-window recall and background/near-miss event metrics at `T`.

    For each labelled utterance, rows with label time `t_row = (3*r + 1)*0.08` in
    `[end_s - 0.75, end_s + 0.35]` are selected; utterance is a hit iff max score >= T.
    Missing manifest files simply skip their optional group (useful when reproducing
    without personal speaker evaluation recordings).
    """
    manifest_dir = Path(manifest_dir)
    s2_ut = _load_json_list_or_empty(manifest_dir / "s2_utterances.json")
    sb_ut_all = _load_json_list_or_empty(manifest_dir / "speaker_b_utterances.json")
    sb_val_stems = set(_load_json_list_or_empty(manifest_dir / "speaker_b_val_stems.json"))
    sc_ut = _load_json_list_or_empty(manifest_dir / "speaker_c_utterances.json")
    sw_pl = _load_json_list_or_empty(manifest_dir / "wilga_val_placements.json")

    def hit_idxs(n_rows: int, items: list) -> list[np.ndarray]:
        t_row = (np.arange(n_rows) * STEP_TICKS + 1) * (SAMPLES_PER_TICK / SR)
        return [np.flatnonzero((t_row >= u["end_s"] - 0.75) & (t_row <= u["end_s"] + 0.35)) for u in items]

    sb_val = [u for u in sb_ut_all if u["name"] in sb_val_stems]
    sb_tr = [u for u in sb_ut_all if u["name"] not in sb_val_stems]
    groups = [
        ("s2", "s2_user", s2_ut),
        ("speaker_b_val", "speaker_b", sb_val),
        # In the released v1 run this group had 4 clips and key `speaker_b_train4_diag`.
        ("speaker_b_train_diag", "speaker_b", sb_tr),
        ("speaker_c_diag", "speaker_c", sc_ut),
        ("wilga", "wilga_val_stream", sw_pl),
    ]
    out: dict = {}
    for name, skey, items in groups:
        if skey not in sc or len(items) == 0:
            continue
        ixs = [i for i in hit_idxs(len(sc[skey]), items) if len(i) > 0]
        if ixs:
            out[name] = f"{int(sum(np.max(sc[skey][i]) >= T for i in ixs))}/{len(ixs)}"
    if "wilga_val_stream" in sc and sw_pl:
        sw_len = len(sc["wilga_val_stream"])
        t_row = (np.arange(sw_len) * STEP_TICKS + 1) * (SAMPLES_PER_TICK / SR)
        prot = np.zeros(sw_len, dtype=bool)
        for p in sw_pl:
            prot |= (t_row >= p["start_s"] - 0.3) & (t_row <= p["end_s"] + 0.6)
        bg_h = float(np.sum(~prot) * STEP_S / 3600.0)
        out["wilga_bg_ev_per_h"] = round(unprotected_events(sc["wilga_val_stream"], prot, T) / bg_h, 4) if bg_h > 0 else None
    if "negval_nm" in sc:
        out["nm_stress_ev"] = event_count(sc["negval_nm"], T, COOLDOWN_FRAMES)
        out["nm_stress_per_h"] = round(out["nm_stress_ev"] / (len(sc["negval_nm"]) * STEP_S / 3600.0), 3)
    return out


def _verify_lock_if_given(args: argparse.Namespace) -> None:
    if getattr(args, "lock_file", None):
        from holdout import verify_optional_lock

        verify_optional_lock(args.lock_file)


def _assert_streams_not_holdout(paths: WorkPaths, keys: list[str], lock_file: str | None) -> None:
    if not lock_file:
        return
    from holdout import assert_allowed, load_lock

    lock = load_lock(lock_file)
    for k in keys:
        assert_allowed(paths.stream_wav(k), lock, lock_path=lock_file)


def _build_encode_tasks(mode: str, paths: WorkPaths, n_d2_total: int, n_legacy: int) -> list[tuple[str, str, float]]:
    """Return list of `(out_stem, wav_key, max_seconds)` encoding tasks.

    Only tasks whose source WAV exists in `streams_dir` are returned (with a printed
    notice for skipped optional streams so partial reproductions still work).
    """
    candidates: list[tuple[str, str, float]] = []
    if mode == "pilot":
        for i in range(32):
            candidates.append((f"d2_train_{i:03d}", f"d2_train_{i:03d}", 0))
        for k in ("s2_user", "speaker_c", "speaker_b"):
            candidates.append((k, k, 0))
        # Partial calibration negatives for pilot sanity check ONLY (explicit _part stems).
        candidates.append(("negval_bg_part20m", "negval_bg", 20 * 60))
        candidates.append(("fleurs_test_cont_part30m", "fleurs_test_cont", 30 * 60))
    else:
        for i in range(n_d2_total):
            k = f"d2_train_{i:03d}"
            candidates.append((k, k, 0))
        for i in range(n_legacy):
            k = f"train_{i:02d}"
            candidates.append((k, k, 0))
        for k in EVAL_STREAM_CANDIDATES:
            candidates.append((k, k, 0))

    tasks: list[tuple[str, str, float]] = []
    for stem, key, max_s in candidates:
        if paths.stream_wav(key).is_file():
            tasks.append((stem, key, max_s))
        else:
            print(f"[encode] skipping {stem}: source WAV not found at {paths.stream_wav(key)}", flush=True)
    return tasks


def cmd_encode(args: argparse.Namespace, paths: WorkPaths) -> None:
    """Encode 2.0 s sliding-window `B` feature matrices on GPU CTranslate2 (no torch needed)."""
    from concurrent.futures import ThreadPoolExecutor

    from faster_whisper import WhisperModel
    from faster_whisper.transcribe import get_ctranslate2_storage

    _verify_lock_if_given(args)
    n_d2_total = args.n_d2_fit + args.n_d2_iv if args.mode == "full" else 32
    n_legacy = args.n_legacy_fit if args.mode == "full" else 0
    tasks = _build_encode_tasks(args.mode, paths, n_d2_total, n_legacy)
    if not tasks:
        raise SystemExit(f"No input streams found in {paths.streams_dir}. Run build_streams.py first.")

    paths.feat_dir.mkdir(parents=True, exist_ok=True)
    model = WhisperModel(
        args.whisper_model,
        device=args.device,
        compute_type=args.compute_type,
        cpu_threads=args.cpu_threads,
    )
    fe = model.feature_extractor

    t_all = time.time()
    with ThreadPoolExecutor(max_workers=args.mel_workers) as pool:
        for idx, (stem, key, max_s) in enumerate(tasks):
            wp = paths.stream_wav(key)
            audio = read_wav_f32(wp)
            if max_s > 0:
                audio = audio[: int(max_s * SR)]
            n_rows = n_rows_for(len(audio))
            out_p = paths.feat_path(stem)
            tmp_p = paths.feat_dir / f"{stem}_B.tmp.npy"
            if out_p.is_file() and not args.overwrite:
                try:
                    arr = np.load(out_p, mmap_mode="r")
                    if arr.shape == (n_rows, DIM):
                        print(f"[{idx + 1}/{len(tasks)}] skip {stem} (cached {arr.shape}; pass --overwrite to re-encode)", flush=True)
                        continue
                except Exception:
                    pass

            t0 = time.time()
            B = np.lib.format.open_memmap(str(tmp_p), mode="w+", dtype=np.float32, shape=(n_rows, DIM))

            def seg_mel(s: int) -> np.ndarray:
                w0, w1 = window_indices_for_row(s)
                seg = np.zeros(WIN_SAMPLES, dtype=np.float32)
                a0, a1 = max(0, w0), min(len(audio), w1)
                if a1 > a0:
                    seg[a0 - w0:a1 - w0] = audio[a0:a1]
                return fe(seg, padding=0)

            bs = args.encode_bs
            s_list = list(range(n_rows))
            for p0 in range(0, len(s_list), bs):
                chunk_s = s_list[p0:p0 + bs]
                mels = list(pool.map(seg_mel, chunk_s))
                mel_batch = np.stack(mels, axis=0).astype(np.float32)
                sv = get_ctranslate2_storage(mel_batch)
                enc = np.asarray(model.model.encode(sv, to_cpu=True))
                bvec = enc[:, FEAT_F0:FEAT_F1, :].mean(axis=1)
                assert bvec.shape == (len(chunk_s), DIM), bvec.shape
                B[p0:p0 + len(chunk_s)] = bvec
            B.flush()
            del B
            os_replace(tmp_p, out_p)
            dt = time.time() - t0
            print(
                f"[{idx + 1}/{len(tasks)}] encoded {stem}: {n_rows} rows in {dt:.1f}s "
                f"({n_rows / max(dt, 1e-6):.1f} rows/s), total {time.time() - t_all:.0f}s",
                flush=True,
            )
    print("ENCODE DONE", args.mode, flush=True)


def os_replace(src: Path, dst: Path) -> None:
    import os

    os.replace(src, dst)


def _fit_linear_torch(X: np.ndarray, y: np.ndarray, wd: float, lr: float, epochs: int, seed: int, dev: str):
    from probe_lib import fit_probe

    return fit_probe(X, y, kind="linear", wd=wd, lr=lr, epochs=epochs, pw_mode="sqrt", seed=seed, dev=dev)


def cmd_fit_pilot(args: argparse.Namespace, paths: WorkPaths) -> None:
    """Quick sanity-check fit on a small subset (NOT final model or thresholds)."""
    import torch

    _verify_lock_if_given(args)
    pl_d2 = json.loads((paths.manifest_dir / "d2_placements.json").read_text(encoding="utf-8"))
    dev = "cuda" if torch.cuda.is_available() else "cpu"
    fit_keys = [f"d2_train_{i:03d}" for i in range(24)]
    iv_keys = [f"d2_train_{i:03d}" for i in range(24, 32)]
    _assert_streams_not_holdout(paths, fit_keys + iv_keys, args.lock_file)

    offs = np.array(PILOT_OFFS, dtype=int)
    X, y = build_XY(fit_keys, pl_d2, paths, offs)
    print(f"pilot fit X={X.shape} pos_rate={y.mean():.5f} offs={PILOT_OFFS}", flush=True)
    models = [_fit_linear_torch(X, y, wd=0.01, lr=0.005, epochs=10, seed=s, dev=dev) for s in (0, 1, 2)]
    w, b = fold_ensemble(models)
    del X, y

    iv_sc, iv_prot = {}, []
    for k in iv_keys:
        B = np.load(paths.feat_path(k))
        iv_sc[k] = score_folded(window_features(B, offs), w, b)
        ns = wav_num_frames(paths.stream_wav(k))
        pr80 = prot_mask_80(pl_d2[k], n_ticks_for(ns))
        iv_prot.append(pr80[STEP_TICKS * np.arange(len(B))])
    neg_streams = [iv_sc[k][~pr] for k, pr in zip(iv_keys, iv_prot)]
    iv_hours = sum(np.sum(~pr) * STEP_S for pr in iv_prot) / 3600.0
    print(f"pilot IV unprotected negative hours: {iv_hours:.3f} h", flush=True)
    for bud in (0.1, 0.5, 1.0):
        T = neg_threshold_exact_multi(neg_streams, iv_hours, bud, COOLDOWN_FRAMES)
        r = {}
        for kind in ("wilga_pos", "real_pos"):
            hits, tot = 0, 0
            for k in iv_keys:
                t_row = (np.arange(len(iv_sc[k])) * STEP_TICKS + 1) * STEP_S
                for p in pl_d2[k]:
                    if p["kind"] == kind:
                        jx = np.flatnonzero((t_row >= p["end_s"] - 0.75) & (t_row <= p["end_s"] + 0.35))
                        tot += 1
                        if len(jx) and np.max(iv_sc[k][jx]) >= T:
                            hits += 1
            r[kind] = f"{hits}/{tot}"
        print(f"IV bud={bud} T={T:.3f} recall={r} (PILOT sanity check only)", flush=True)

    sc: dict[str, np.ndarray] = {}
    for k in ("s2_user", "speaker_b", "speaker_c"):
        fp = paths.feat_path(k)
        if fp.is_file():
            sc[k] = score_folded(window_features(np.load(fp), offs), w, b)

    bg_sc = _pilot_partial_scores("negval_bg", "negval_bg_part20m", 20 * 60, paths, offs, w, b)
    ft_sc = _pilot_partial_scores("fleurs_test_cont", "fleurs_test_cont_part30m", 30 * 60, paths, offs, w, b)
    if bg_sc is not None and ft_sc is not None:
        hours = (len(bg_sc) + len(ft_sc)) * STEP_S / 3600.0
        print(f"pilot partial negatives: bg {len(bg_sc) * STEP_S / 3600:.3f}h max={bg_sc.max():.2f} | "
              f"ft {len(ft_sc) * STEP_S / 3600:.3f}h max={ft_sc.max():.2f} (total {hours:.3f}h)", flush=True)
        sc_cal = dict(sc)
        if paths.feat_path("negval_nm").is_file():
            sc_cal["negval_nm"] = score_folded(window_features(np.load(paths.feat_path("negval_nm")), offs), w, b)
        for bud in (0.0, 0.33, 1.0):
            T = neg_threshold_exact(bg_sc, ft_sc, hours, bud)
            print(f"pilot-calA bud={bud} T={T:.3f} -> {person_tables(sc_cal, T, paths.manifest_dir)} (NOT final threshold)", flush=True)
    print("PILOT FIT DONE", flush=True)


def _pilot_partial_scores(full_key: str, part_stem: str, max_s: float, paths: WorkPaths, offs: np.ndarray, w: np.ndarray, b: float) -> np.ndarray | None:
    part_fp = paths.feat_path(part_stem)
    if part_fp.is_file():
        B = np.load(part_fp)
    else:
        full_fp = paths.feat_path(full_key)
        if not full_fp.is_file():
            return None
        B = np.load(full_fp)[: int(max_s / STEP_S)]
    return score_folded(window_features(B, offs), w, b)


def cmd_fit_full(args: argparse.Namespace, paths: WorkPaths) -> None:
    """Full probe fit, disjoint-IV `offs` selection, `calA` threshold calibration, raw-logit ONNX export."""
    _verify_lock_if_given(args)
    from probe_lib import score_features

    from export_win_onnx import export_linear_onnx
    from holdout import atomic_json
    from win_stream_eval_lib import onnx_score as _ort_score

    import onnxruntime as ort
    import torch

    paths.model_dir.mkdir(parents=True, exist_ok=True)

    d2_manifest_p = paths.manifest_dir / "d2_placements.json"
    if not d2_manifest_p.is_file():
        raise SystemExit(f"Missing {d2_manifest_p}. Build `d2` streams with build_streams.py first.")
    pl_d2 = json.loads(d2_manifest_p.read_text(encoding="utf-8"))
    pl_old_p = paths.manifest_dir / "train_placements.json"
    pl_old = json.loads(pl_old_p.read_text(encoding="utf-8")) if pl_old_p.is_file() else {}
    pl_map = {**pl_d2, **pl_old}
    dev = args.fit_device if args.fit_device != "auto" else ("cuda" if torch.cuda.is_available() else "cpu")

    fit_keys = [f"d2_train_{i:03d}" for i in range(args.n_d2_fit)] + [f"train_{i:02d}" for i in range(args.n_legacy_fit)]
    iv_keys = [f"d2_train_{i:03d}" for i in range(args.n_d2_fit, args.n_d2_fit + args.n_d2_iv)]
    _assert_streams_not_holdout(paths, fit_keys + iv_keys, args.lock_file)

    missing = [
        str(p) for k in fit_keys + iv_keys
        for p in (paths.feat_path(k), paths.stream_wav(k)) if not p.is_file()
    ]
    if missing:
        raise SystemExit(f"Missing {len(missing)} required stream/feature files (first few: {missing[:4]}). Run `encode --mode full` first.")

    # 1. Temporal offset candidate selection on DISJOINT internal validation streams only.
    iv_B = {k: np.load(paths.feat_path(k)) for k in iv_keys}
    iv_prot, iv_t_row = [], []
    for k in iv_keys:
        ns = wav_num_frames(paths.stream_wav(k))
        pr80 = prot_mask_80(pl_d2[k], n_ticks_for(ns))
        iv_prot.append(pr80[STEP_TICKS * np.arange(len(iv_B[k]))])
        iv_t_row.append((np.arange(len(iv_B[k])) * STEP_TICKS + 1) * (SAMPLES_PER_TICK / SR))

    def iv_recall_at_quant(iv_sc: dict, q: float, kinds: tuple[str, ...]) -> tuple[float, int, int]:
        iv_neg = np.concatenate([s[~pr] for s, pr in zip(iv_sc.values(), iv_prot)])
        T = float(np.quantile(iv_neg, q))
        hits, tot = 0, 0
        for k, s, t_row in zip(iv_keys, iv_sc.values(), iv_t_row):
            for p in pl_d2[k]:
                if p["kind"] in kinds:
                    jx = np.flatnonzero((t_row >= p["end_s"] - 0.75) & (t_row <= p["end_s"] + 0.35))
                    tot += 1
                    if len(jx) and np.max(s[jx]) >= T:
                        hits += 1
        return hits / max(1, tot), hits, tot

    sel_results = {}
    best_name, best_score = None, -1.0
    for name, offs_c in CANDIDATE_OFFS.items():
        X, y = build_XY(fit_keys, pl_map, paths, offs_c)
        m = _fit_linear_torch(X, y, wd=0.01, lr=0.005, epochs=10, seed=0, dev=dev)
        del X, y
        w_sel, b_sel = fold_ensemble([m])
        iv_sc = {k: score_folded(window_features(iv_B[k], offs_c), w_sel, b_sel) for k in iv_keys}
        r999, h1, t1 = iv_recall_at_quant(iv_sc, 0.999, POS_KINDS)
        _, hr, tr = iv_recall_at_quant(iv_sc, 0.999, ("wilga_pos", "real_pos"))
        r9999, h9, t9 = iv_recall_at_quant(iv_sc, 0.9999, POS_KINDS)
        sel_results[name] = {
            "offs": offs_c.tolist(),
            "iv_r@q99.9_allpos": round(r999, 4),
            "iv_recall_allpos@q99.9": f"{h1}/{t1}",
            "iv_recall_wilga_real@q99.9": f"{hr}/{tr}",
            "iv_r@q99.99_allpos": round(r9999, 4),
            "iv_recall_allpos@q99.99": f"{h9}/{t9}",
        }
        print(f"IV sel {name} (offs={offs_c.tolist()}): {sel_results[name]}", flush=True)
        # Selection metric: IV recall on wilga_pos + real_pos at IV-neg q99.9 (never touches s2).
        score_val = hr / max(1, tr)
        if score_val > best_score:
            best_score, best_name = score_val, name

    print(f"Selected offs candidate: {best_name} (IV wilga+real recall@q99.9 = {best_score:.4f})", flush=True)
    offs = CANDIDATE_OFFS[best_name]
    del iv_B, iv_prot, iv_t_row

    # 2. Final 3-seed ensemble fit on fit_keys and exact fold into one linear (w, b).
    X, y = build_XY(fit_keys, pl_map, paths, offs)
    print(f"FULL fit X={X.shape} pos_rate={y.mean():.5f} fit_streams={len(fit_keys)}", flush=True)
    models = [_fit_linear_torch(X, y, wd=0.01, lr=0.005, epochs=10, seed=s, dev=dev) for s in (0, 1, 2)]
    w, b = fold_ensemble(models)

    # Fold parity check against PROPERLY NORMALIZED model scoring ((x - mu) / sd inside score_features).
    with torch.no_grad():
        chk = X[:512]
        ref_sc = np.mean([score_features(m, chk, dev=dev) for m in models], axis=0)
    fold_diff = float(np.max(np.abs(score_folded(chk, w, b) - ref_sc)))
    del X, y, chk, ref_sc
    print(f"Folded ensemble parity vs 3-model mean (normalized inputs) max abs diff: {fold_diff:.3e}", flush=True)
    if not fold_diff < 1e-3:
        raise RuntimeError(f"Folded ensemble parity check failed: {fold_diff:.3e} >= 1e-3")

    # 3. Export folded raw-logit ONNX (no sigmoid; interface features -> score) and verify weights.
    onnx_path = paths.model_dir / "hermes_win_linear_dyn.onnx"
    exp_rep = export_linear_onnx(w, b, onnx_path, opset_version=17, parity_tol=1e-4)
    onnx_parity = float(exp_rep["onnx_parity_max_abs"])
    print(f"ONNX raw-logit parity max abs diff (vs X@w+b): {onnx_parity:.3e}, saved {onnx_path}", flush=True)

    # 4. Score evaluation streams once (NumPy fold + ONNX logits), thresholds from calA ONNX logits ONLY.
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1
    sess = ort.InferenceSession(str(onnx_path), sess_options=opts, providers=["CPUExecutionProvider"])

    sc_np: dict[str, np.ndarray] = {}
    sc_onnx: dict[str, np.ndarray] = {}
    np_vs_onnx_max = 0.0
    for k in EVAL_STREAM_CANDIDATES:
        fp = paths.feat_path(k)
        if not fp.is_file():
            print(f"[fit] skipping eval stream {k}: cached features not found ({fp})", flush=True)
            continue
        Xk = window_features(np.load(fp), offs)
        s_np = score_folded(Xk, w, b)
        s_ort = _ort_score(sess, Xk)
        sc_np[k] = s_np
        sc_onnx[k] = s_ort
        np_vs_onnx_max = max(np_vs_onnx_max, float(np.max(np.abs(s_np - s_ort))) if len(s_np) else 0.0)
        np.save(paths.model_dir / f"scores_{k}.npy", s_np)
        np.save(paths.model_dir / f"onnx_scores_{k}.npy", s_ort)
        del Xk

    if "negval_bg" not in sc_onnx or "fleurs_test_cont" not in sc_onnx:
        raise SystemExit("Threshold calibration requires both `negval_bg` and `fleurs_test_cont` features in feat/.")

    hours = (len(sc_onnx["negval_bg"]) + len(sc_onnx["fleurs_test_cont"])) * STEP_S / 3600.0
    tables = {}
    print(
        f"calA exact hours = {hours:.5f} (negval_bg={len(sc_onnx['negval_bg']) * STEP_S / 3600:.4f}h, "
        f"fleurs_test={len(sc_onnx['fleurs_test_cont']) * STEP_S / 3600:.4f}h)",
        flush=True,
    )
    for bud in (0.0, 0.05, 0.1, 0.33, 0.5, 1.0):
        T = neg_threshold_exact(sc_onnx["negval_bg"], sc_onnx["fleurs_test_cont"], hours, bud)
        pT = float(1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, T)))))
        ev_bg = event_count(sc_onnx["negval_bg"], T, COOLDOWN_FRAMES)
        ev_ft = event_count(sc_onnx["fleurs_test_cont"], T, COOLDOWN_FRAMES)
        pt = person_tables(sc_onnx, T, paths.manifest_dir)
        row = {
            "T_logit_exact": T,
            "p_thresh_exact": pT,
            "ev_bg": ev_bg,
            "ev_fleurs_test": ev_ft,
            "ev_calA_per_h": round((ev_bg + ev_ft) / hours, 5),
            **pt,
        }
        tables[str(bud)] = row
        print(f"bud={bud} T={T:.4f} calA={row['ev_calA_per_h']}/h -> {pt}", flush=True)

    np.savez(paths.model_dir / "weights_folded.npz", w=w, b=np.array(b, dtype=np.float32), offs=offs)
    atomic_json(paths.model_dir / "deploy_config.json", {
        "onnx": "hermes_win_linear_dyn.onnx",
        "threshold": float(tables["0.0"]["T_logit_exact"]),
        "offs": offs.tolist(),
        "whisper_model_path": args.whisper_model,
        "score_type": "logit",
        "cooldown_frames": COOLDOWN_FRAMES,
        "encode_bs": int(args.encode_bs),
    })
    atomic_json(paths.model_dir / "results_win_kws.json", {
        "step_s": STEP_S,
        "win_ticks": WIN_TICKS,
        "feat_f": [FEAT_F0, FEAT_F1],
        "offs": offs.tolist(),
        "span_bins": int(max(offs) - min(offs)),
        "cooldown_frames": COOLDOWN_FRAMES,
        "pos_kinds": list(POS_KINDS),
        "fit_streams": len(fit_keys),
        "offs_selection": sel_results,
        "offs_selected": best_name,
        "fold_parity_max_abs": fold_diff,
        "calA_hours": hours,
        "tables": tables,
        "tables_score_source": "onnx_logit",
        "onnx_parity_max_abs": onnx_parity,
        "numpy_vs_onnx_scores_max_abs": np_vs_onnx_max,
        "onnx": "hermes_win_linear_dyn.onnx",
        "score_type": "logit",
        "onnx_output_name": "score",
        "encode_bs": int(args.encode_bs),
        "whisper_model_path": args.whisper_model,
    })
    print(f"FIT FULL DONE. Model, weights, deploy_config.json and results_win_kws.json in {paths.model_dir}", flush=True)


def _add_common_path_args(ap: argparse.ArgumentParser) -> None:
    ap.add_argument("--work-dir", type=Path, default=Path("kws_work"), help="Workspace root (default: ./kws_work)")
    ap.add_argument("--streams-dir", type=Path, default=None, help="Override <work-dir>/streams")
    ap.add_argument("--feat-dir", type=Path, default=None, help="Override <work-dir>/feat")
    ap.add_argument("--manifest-dir", type=Path, default=None, help="Override <work-dir>/manifests")
    ap.add_argument("--model-dir", type=Path, default=None, help="Override <work-dir>/model")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="command", required=True)

    p_enc = sub.add_parser("encode", help="Extract 2.0 s window encoder features B_k to feat/ (CUDA int8)")
    _add_common_path_args(p_enc)
    p_enc.add_argument("--mode", choices=("full", "pilot"), default="full", help="full: fit+IV+eval streams (default); pilot: 32 d2 streams + partial negs")
    p_enc.add_argument("--whisper-model", default=DEFAULT_WHISPER_MODEL, help="HF repo id or local path to faster-whisper model (default: %(default)s)")
    p_enc.add_argument("--device", default="cuda", help="CTranslate2 device (default: cuda)")
    p_enc.add_argument("--compute-type", default="int8", help="CTranslate2 compute_type (default: int8 — required for threshold parity)")
    p_enc.add_argument("--cpu-threads", type=int, default=2, help="CTranslate2 CPU threads setting (default: 2)")
    p_enc.add_argument("--encode-bs", type=int, default=8, help="Encoder batch size (default: 8 — MUST be 8 for threshold parity)")
    p_enc.add_argument("--mel-workers", type=int, default=4, help="Thread count for CPU log-mel extraction (default: 4)")
    p_enc.add_argument("--n-d2-fit", type=int, default=48, help="Number of d2 streams for fitting (default: 48 -> d2_train_000..047)")
    p_enc.add_argument("--n-d2-iv", type=int, default=16, help="Number of d2 streams for disjoint IV (default: 16 -> d2_train_048..063)")
    p_enc.add_argument("--n-legacy-fit", type=int, default=16, help="Number of legacy train_XX streams for fitting (default: 16 -> train_00..15; 0 to skip)")
    p_enc.add_argument("--overwrite", action="store_true", help="Re-encode even if cached B matrix of matching shape exists (use after rebuilding streams)")
    p_enc.add_argument("--lock-file", type=Path, default=None, help="Optional holdout lock JSON to verify before running")

    for name, helptxt in (("fit_pilot", "Quick pilot sanity fit (NOT final thresholds)"), ("fit_full", "Full fit, IV offs selection, calA threshold calibration, raw-logit ONNX export"), ("fit", "Alias for fit_full")):
        p_fit = sub.add_parser(name, help=helptxt)
        _add_common_path_args(p_fit)
        p_fit.add_argument("--fit-device", default="auto", help="Torch device for fitting linear probe: auto, cuda, or cpu (default: auto)")
        p_fit.add_argument("--whisper-model", default=DEFAULT_WHISPER_MODEL, help="Recorded in deploy_config.json (default: %(default)s)")
        p_fit.add_argument("--encode-bs", type=int, default=8, help="Recorded in deploy_config.json and must match offline encoding (default: 8)")
        p_fit.add_argument("--n-d2-fit", type=int, default=48, help="Fit d2 stream count (default: 48)")
        p_fit.add_argument("--n-d2-iv", type=int, default=16, help="Disjoint IV d2 stream count used for offs selection (default: 16)")
        p_fit.add_argument("--n-legacy-fit", type=int, default=16, help="Legacy train_XX fit stream count (default: 16; 0 to skip)")
        p_fit.add_argument("--lock-file", type=Path, default=None, help="Optional holdout lock JSON to verify before fitting and guard training WAVs against")

    args = ap.parse_args(argv)
    paths = WorkPaths.from_args(args)
    if args.command == "encode":
        cmd_encode(args, paths)
    elif args.command == "fit_pilot":
        cmd_fit_pilot(args, paths)
    else:
        cmd_fit_full(args, paths)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
