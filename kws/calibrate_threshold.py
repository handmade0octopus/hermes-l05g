#!/usr/bin/env python3
"""Recalibrate a raw-logit threshold on your own negative room/speech recordings (no retraining).

Given one or more negative WAV files (16 kHz mono PCM16 or any format readable by
faster-whisper `decode_audio`), computes `B` encoder features on the `0.24 s` grid with
`encode_bs=8` and scores them with either:
  - `weights_folded.npz` via pure NumPy `X @ w + b` (no `onnxruntime` needed), or
  - the ONNX model via `onnxruntime` CPUExecutionProvider (matches `tables` convention:
    pass `--score-source onnx` to calibrate on ONNX logits, matching released `calA`).

For each target false-alarm budget `b` per hour, computes `T_logit_exact` via
`neg_threshold_exact_multi` so total cooldown-deduplicated events (`event_count` with
`cooldown` rows, measured separately per WAV stream and summed) stay `<= floor(b * hours)`.

IMPORTANT: Changing `encode_bs` away from 8 or using CPU / non-int8 encoder features breaks
batch-size parity with the released calibration. Keep CUDA int8 `encode_bs=8` for a valid
comparison to published thresholds. Even with `encode_bs=8`, a threshold calibrated on a
small room recording is only an estimate — verify on a separate frozen negative corpus.

Requires `numpy`, `faster_whisper`, `onnxruntime` (unless `--score-source numpy`), all
imported lazily inside functions; no `torch` needed.
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import sys
from typing import Sequence

import numpy as np

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from win_stream_eval_lib import STEP_S, compute_b_matrix, decode_mono16k, onnx_score, window_features_np
from whisper_win_kws import event_count, neg_threshold_exact_multi


def poisson_cdf(k: int, lam: float) -> float:
    if k < 0:
        return 0.0
    if lam <= 0.0:
        return 1.0
    t = math.exp(-lam)
    s = t
    for i in range(1, k + 1):
        t *= lam / i
        s += t
    return min(1.0, s)


def poisson_ci95(k: int, hours: float) -> tuple[float, float]:
    """Exact two-sided 95% (Garwood / Clopper-Pearson) Poisson rate CI per hour."""
    hi_b = float(k) * 100.0 + 1000.0
    if k == 0:
        lo_lam = 0.0
    else:
        lo, hi = 0.0, hi_b
        for _ in range(80):
            mid = (lo + hi) / 2.0
            if poisson_cdf(k - 1, mid) > 0.975:
                lo = mid
            else:
                hi = mid
        lo_lam = (lo + hi) / 2.0
    lo, hi = 0.0, hi_b
    for _ in range(80):
        mid = (lo + hi) / 2.0
        if poisson_cdf(k, mid) > 0.025:
            lo = mid
        else:
            hi = mid
    hi_lam = (lo + hi) / 2.0
    return lo_lam / hours, hi_lam / hours


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--neg-wav", type=Path, nargs="+", required=True, help="Negative WAV files (room background, everyday speech, TV, etc. — NO wake word occurrences, or exclude protected regions). Each file is its own cooldown stream.")
    ap.add_argument("--weights", type=Path, default=None, help="weights_folded.npz (required for numpy score source; also supplies default offs)")
    ap.add_argument("--onnx", type=Path, default=None, help="Path to hermes_win_linear_dyn.onnx (required for onnx score source)")
    ap.add_argument("--score-source", choices=("onnx", "numpy"), default="onnx", help="Score stream used for calibration (default: onnx — matches released calA convention)")
    ap.add_argument("--offs", type=int, nargs="+", default=None, help="Temporal offsets (default: from weights_folded.npz if given, else -4 -3 -2 -1 0 1 2)")
    ap.add_argument("--budgets", type=float, nargs="+", default=[0.0, 0.05, 0.1, 0.33, 0.5, 1.0], help="Target false-alarm budgets per hour (default: %(default)s)")
    ap.add_argument("--target-budget", type=float, default=0.0, help="Budget whose threshold is written into --out-config (default: 0.0)")
    ap.add_argument("--cooldown", type=int, default=9, help="Cooldown in 0.24 s rows (default: 9 = 2.16 s)")
    ap.add_argument("--encode-bs", type=int, default=8, help="Encoder batch size (default: 8 — MUST be 8 for threshold parity)")
    ap.add_argument("--whisper-model", default="mobiuslabsgmbh/faster-whisper-large-v3-turbo", help="faster-whisper repo id or local path (default: %(default)s)")
    ap.add_argument("--device", default="cuda", help="Encoder device (default: cuda — CPU changes features and invalidates released thresholds)")
    ap.add_argument("--compute-type", default="int8", help="CTranslate2 compute type (default: int8)")
    ap.add_argument("--out-json", type=Path, default=None, help="Optional JSON report output path")
    ap.add_argument("--out-config", type=Path, default=None, help="Optional deploy_config.json output path for --target-budget")
    args = ap.parse_args(argv)

    if args.encode_bs != 8:
        print("WARNING: --encode-bs != 8 invalidates parity with the released encode_bs=8 threshold calibration.", file=sys.stderr)
    if args.device != "cuda" or args.compute_type != "int8":
        print(f"WARNING: device={args.device}, compute_type={args.compute_type} — not calibrated CUDA int8 features; treat thresholds as estimates for this exact runtime only.", file=sys.stderr)

    offs = args.offs
    if offs is None and args.weights is not None:
        z0 = np.load(args.weights)
        offs = [int(x) for x in z0["offs"]]
    if offs is None:
        offs = [-4, -3, -2, -1, 0, 1, 2]

    w = b_val = None
    if args.score_source == "numpy":
        if args.weights is None:
            ap.error("--score-source numpy requires --weights")
        z = np.load(args.weights)
        w = z["w"].astype(np.float32)
        b_val = float(z["b"])
    else:
        if args.onnx is None:
            ap.error("--score-source onnx requires --onnx")

    from faster_whisper import WhisperModel
    from faster_whisper.transcribe import get_ctranslate2_storage

    model = WhisperModel(args.whisper_model, device=args.device, compute_type=args.compute_type)
    fe = model.feature_extractor
    sess = None
    if args.score_source == "onnx":
        import onnxruntime as ort

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        sess = ort.InferenceSession(str(args.onnx), sess_options=opts, providers=["CPUExecutionProvider"])

    streams_sc: list[np.ndarray] = []
    per_stream: list[dict] = []
    total_audio_h = 0.0
    for p in args.neg_wav:
        if not p.is_file():
            ap.error(f"--neg-wav file not found: {p}")
        audio = decode_mono16k(str(p))
        B = compute_b_matrix(audio, model, fe, get_ctranslate2_storage, bs=args.encode_bs)
        X = window_features_np(B, np.array(offs, dtype=int))
        if args.score_source == "numpy":
            sc = (X.astype(np.float32) @ w + np.float32(b_val)).astype(np.float32)
        else:
            sc = onnx_score(sess, X)
        streams_sc.append(sc)
        row_h = len(sc) * STEP_S / 3600.0
        aud_h = len(audio) / 16000.0 / 3600.0
        total_audio_h += aud_h
        per_stream.append({
            "wav": p.name,
            "rows": int(len(sc)),
            "row_grid_hours": row_h,
            "decoded_audio_hours": aud_h,
            "max_score": float(sc.max()) if len(sc) else None,
        })
        print(f"Stream {p.name}: {len(audio)/16000.0:.1f}s audio, {len(sc)} rows ({row_h:.5f} h), max score={per_stream[-1]['max_score']}", flush=True)

    # Exact row-grid hours convention (same as fit_full calA_hours).
    total_h = sum(len(s) * STEP_S / 3600.0 for s in streams_sc)
    print(f"\nTotal calibration negative duration (row-grid): {total_h:.6f} h (decoded audio sum: {total_audio_h:.6f} h)")
    print("Event counts below run per WAV stream with cooldown and are summed (cooldown does not span separate files).\n")

    rows = []
    header = f"{'budget (/h)':>11s} | {'max_ev':>6s} | {'T_logit_exact':>20s} | {'events per stream':>22s} | {'total ev (/h)':>14s} | {'95% Poisson CI (/h)':>20s}"
    print(header)
    print("-" * len(header))
    for bud in args.budgets:
        max_ev = math.floor(bud * total_h + 1e-9)
        T = neg_threshold_exact_multi(streams_sc, total_h, float(bud), args.cooldown)
        evs = [event_count(s, T, args.cooldown) for s in streams_sc]
        tot_ev = sum(evs)
        rate = tot_ev / total_h if total_h > 0 else 0.0
        lo, hi = poisson_ci95(tot_ev, total_h)
        print(f"{bud:11.3f} | {max_ev:6d} | {T:20.14f} | {str(evs):>22s} | {tot_ev:3d} ({rate:6.3f}) | [{lo:6.3f}, {hi:6.3f}]")
        rows.append({
            "budget_fa_per_h": float(bud),
            "max_events_allowed": int(max_ev),
            "T_logit_exact": float(T),
            "events_per_stream": evs,
            "total_events": int(tot_ev),
            "events_per_h": rate,
            "ci95_per_h": [lo, hi],
        })

    report = {
        "score_source": args.score_source,
        "whisper_model": args.whisper_model,
        "device": args.device,
        "compute_type": args.compute_type,
        "encode_bs": args.encode_bs,
        "offs": offs,
        "cooldown_frames": args.cooldown,
        "hours_row_grid": total_h,
        "hours_decoded_audio": total_audio_h,
        "streams": per_stream,
        "results": rows,
    }
    if args.out_json:
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        args.out_json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote calibration report to {args.out_json}")

    if args.out_config:
        match = next((r for r in rows if math.isclose(r["budget_fa_per_h"], args.target_budget, rel_tol=0, abs_tol=1e-12)), None)
        if match is None:
            ap.error(f"--target-budget {args.target_budget} is not in --budgets {args.budgets}")
        onnx_name = Path(args.onnx).name if args.onnx else "hermes_win_linear_dyn.onnx"
        cfg = {
            "onnx": onnx_name,
            "threshold": float(match["T_logit_exact"]),
            "offs": [int(x) for x in offs],
            "whisper_model_path": args.whisper_model,
            "score_type": "logit",
            "cooldown_frames": int(args.cooldown),
            "encode_bs": int(args.encode_bs),
        }
        args.out_config.parent.mkdir(parents=True, exist_ok=True)
        args.out_config.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote deploy_config.json with threshold {cfg['threshold']} (budget {args.target_budget}) to {args.out_config}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
