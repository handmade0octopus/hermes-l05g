#!/usr/bin/env python3
"""Frozen negative-only confirmation on a held-out negative corpus for WhisperWinKws.

STRICT METHODOLOGY RULE:
  Run ONLY AFTER model weights, `offs`, and thresholds have been locked from `calA`
  (and after streaming parity verification). Thresholds are passed verbatim via
  `--thresh` and are NEVER tuned or selected on this frozen corpus.

Scoring geometry matches `whisper_win_kws.py` / production `encode_bs=8`:
  - Each source directory's clips are concatenated with `--gap-seconds` (default 0.2 s)
    of silence into blocks of `--chunk-seconds` (default 1800 s = 30 min).
  - Each block is encoded into `B` matrices at `bs = encode_bs` (default 8) and scored
    with the raw-logit ONNX model on CPU (`CPUExecutionProvider`, `intra_op=1`).
  - `event_count` (cooldown `--cooldown`, default 9 rows = 2.16 s) is computed per block
    and summed per source (so cooldown resets across block boundaries, matching the
    original `eval_frozen_win.py` implementation).

Duration conventions recorded transparently in the report:
  - `hours_by_source`: sum of decoded clip durations ONLY (excludes 0.2 s gaps) — the
    denominator used for `events_per_h` to match the published schema.
  - `scored_block_hours_by_source`: total concatenated block audio duration (includes gaps).
  - `array_row_hours_by_source`: `n_score_rows * 0.24 s / 3600`.
  Rates on both block-duration denominators are reported side by side.

Example:
  python kws/eval_frozen_win.py --fleurs-dir data/frozen/fleurs_train --audioset-dir data/frozen/audioset \
      --onnx work/model/hermes_win_linear_dyn.onnx --offs -4 -3 -2 -1 0 1 2 \
      --thresh 12.79725170135498 11.79725170135498 10.738729476928711 \
      --label my_frozen --out work/frozen/report.json
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time

import numpy as np

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from win_stream_eval_lib import STEP_S, compute_b_matrix, decode_mono16k, event_count, onnx_score, window_features_np


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--fleurs-dir", type=Path, required=True, help="Directory of frozen FLEURS train negative WAVs")
    ap.add_argument("--audioset-dir", type=Path, required=True, help="Directory of frozen AudioSet clips")
    ap.add_argument("--onnx", required=True, help="Path to raw-logit ONNX model")
    ap.add_argument("--offs", type=int, nargs="+", default=[-4, -3, -2, -1, 0, 1, 2], help="Temporal offsets (default: %(default)s)")
    ap.add_argument("--thresh", type=float, nargs="+", required=True, help="Locked raw logit thresholds, passed verbatim")
    ap.add_argument("--label", default="frozen_eval", help="Label recorded in report JSON")
    ap.add_argument("--out", type=Path, required=True, help="Output report JSON path")
    ap.add_argument("--whisper-model", default="mobiuslabsgmbh/faster-whisper-large-v3-turbo", help="faster-whisper HF repo id or local snapshot path (default: %(default)s)")
    ap.add_argument("--device", default="cuda", help="Encoder device (default: cuda)")
    ap.add_argument("--compute-type", default="int8", help="Encoder compute_type (default: int8)")
    ap.add_argument("--encode-bs", type=int, default=8, help="Encoder batch size (default: 8 — must be 8 for offline/online parity)")
    ap.add_argument("--cooldown", type=int, default=9, help="Cooldown in 0.24 s rows (default: 9 = 2.16 s)")
    ap.add_argument("--chunk-seconds", type=float, default=1800.0, help="Target block duration in seconds (default: 1800 = 30 min)")
    ap.add_argument("--gap-seconds", type=float, default=0.2, help="Silence gap between clips (default: 0.2 s)")
    ap.add_argument("--expected-fleurs-count", type=int, default=2841, help="Assert exact file count (default: 2841; pass 0 to disable for custom sets)")
    ap.add_argument("--expected-audioset-count", type=int, default=348, help="Assert exact file count (default: 348; pass 0 to disable for custom sets)")
    ap.add_argument("--gate-fa-per-h", type=float, default=None, help="Optional FA/h gate (e.g. 0.1). Sets pass/fail booleans in report; with --enforce-gate exits non-zero on failure")
    ap.add_argument("--enforce-gate", action="store_true", help="Exit non-zero if any --thresh exceeds --gate-fa-per-h (use only after viewing report)")
    ap.add_argument("--lock-file", type=Path, default=None, help="Optional holdout lock JSON to verify unchanged before running")
    args = ap.parse_args(argv)

    if args.encode_bs != 8:
        print(f"WARNING: --encode-bs={args.encode_bs} != 8 breaks batch-size parity with offline/online calibration.", file=sys.stderr)
    if args.gate_fa_per_h is not None and args.enforce_gate and args.gate_fa_per_h <= 0:
        ap.error("--gate-fa-per-h must be > 0 when --enforce-gate is used")

    if args.lock_file is not None:
        from holdout import verify_optional_lock

        verify_optional_lock(args.lock_file)

    if not Path(args.onnx).is_file():
        ap.error(f"--onnx file not found: {args.onnx}")
    if not args.fleurs_dir.is_dir() or not args.audioset_dir.is_dir():
        ap.error("Both --fleurs-dir and --audioset-dir must be existing directories")

    import onnxruntime as ort
    from faster_whisper import WhisperModel
    from faster_whisper.transcribe import get_ctranslate2_storage

    model = WhisperModel(args.whisper_model, device=args.device, compute_type=args.compute_type, cpu_threads=2)
    fe = model.feature_extractor

    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1
    sess = ort.InferenceSession(args.onnx, sess_options=opts, providers=["CPUExecutionProvider"])

    fleurs_files = sorted(args.fleurs_dir.glob("*.wav"))
    aset_files = sorted(p for p in args.audioset_dir.iterdir() if p.is_file() and p.suffix.lower() in (".wav", ".flac", ".ogg", ".mp3"))
    if args.expected_fleurs_count > 0 and len(fleurs_files) != args.expected_fleurs_count:
        raise SystemExit(f"Expected {args.expected_fleurs_count} FLEURS train wavs in {args.fleurs_dir}, got {len(fleurs_files)} (pass --expected-fleurs-count 0 to override)")
    if args.expected_audioset_count > 0 and len(aset_files) != args.expected_audioset_count:
        raise SystemExit(f"Expected {args.expected_audioset_count} frozen AudioSet files in {args.audioset_dir}, got {len(aset_files)} (pass --expected-audioset-count 0 to override)")
    if not fleurs_files or not aset_files:
        raise SystemExit("Frozen source directories must both contain audio files")

    gap = np.zeros(int(round(args.gap_seconds * 16000)), dtype=np.float32)
    offs = np.array(args.offs, dtype=int)
    scores_by_source: dict[str, np.ndarray] = {}
    src_hours: dict[str, float] = {}
    block_hours: dict[str, float] = {}
    t0 = time.time()

    for source, files in (("fleurs_train", fleurs_files), ("audioset_frozen", aset_files)):
        ps = []
        cur: list[np.ndarray] = []
        cur_s = 0.0
        n_samples_orig = 0
        n_samples_block = 0
        ci = 0

        def flush_chunk() -> None:
            nonlocal cur, cur_s, ci, n_samples_block
            if not cur:
                return
            ch = np.concatenate(cur)
            n_samples_block += len(ch)
            tc = time.time()
            B = compute_b_matrix(ch, model, fe, get_ctranslate2_storage, bs=args.encode_bs, workers=4)
            X = window_features_np(B, offs)
            p = onnx_score(sess, X)
            ps.append(p)
            ci += 1
            cur, cur_s = [], 0.0
            print(f"[frozen] {source} chunk {ci} scored in {time.time() - tc:.1f}s (total {time.time() - t0:.0f}s)", flush=True)

        for f in files:
            a = decode_mono16k(str(f))
            n_samples_orig += len(a)
            cur.append(a)
            cur.append(gap)
            cur_s += len(a) / 16000.0 + args.gap_seconds
            if cur_s >= args.chunk_seconds:
                flush_chunk()
        flush_chunk()

        src_hours[source] = n_samples_orig / 16000.0 / 3600.0
        block_hours[source] = n_samples_block / 16000.0 / 3600.0
        merged = np.concatenate(ps)
        scores_by_source[source] = merged
        score_out = args.out.parent / f"{args.out.stem}_{source}_scores.npy"
        score_out.parent.mkdir(parents=True, exist_ok=True)
        np.save(str(score_out), merged.astype(np.float32))

    tot_h = sum(src_hours.values())
    tot_block_h = sum(block_hours.values())
    report = {
        "label": args.label,
        "onnx": Path(args.onnx).name,
        "offs": [int(x) for x in args.offs],
        "hours_by_source": src_hours,
        "total_hours": tot_h,
        "scored_block_hours_by_source": block_hours,
        "total_scored_block_hours": tot_block_h,
        "duration_note": "hours_by_source sums decoded clip durations excluding inter-clip silence gaps (original convention used for events_per_h). scored_block_hours includes the gaps; event_count runs per block and is summed.",
        "cooldown_frames": int(args.cooldown),
        "cooldown_s": round(args.cooldown * STEP_S, 6),
        "score_type": "logit",
        "encode_bs": int(args.encode_bs),
        "whisper_model": args.whisper_model,
        "gate_fa_per_h": args.gate_fa_per_h,
        "results_by_threshold": {},
    }

    for t in args.thresh:
        row = {}
        for src, sc in scores_by_source.items():
            ev = event_count(sc, t, cooldown=args.cooldown)
            entry = {
                "events": ev,
                "events_per_h": round(ev / src_hours[src], 5),
                "max_score": round(float(sc.max()), 4),
            }
            if block_hours[src] > 0:
                entry["events_per_scored_block_hour"] = round(ev / block_hours[src], 5)
            row[src] = entry
        tot_ev = sum(row[s]["events"] for s in row)
        all_entry = {
            "events": tot_ev,
            "events_per_h": round(tot_ev / tot_h, 5),
        }
        if tot_block_h > 0:
            all_entry["events_per_scored_block_hour"] = round(tot_ev / tot_block_h, 5)
        if args.gate_fa_per_h is not None:
            all_entry["passes_gate"] = bool((tot_ev / tot_h) < args.gate_fa_per_h)
        row["all_frozen"] = all_entry
        report["results_by_threshold"][str(t)] = row

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["results_by_threshold"], indent=2), flush=True)

    if args.enforce_gate:
        if args.gate_fa_per_h is None:
            ap.error("--enforce-gate requires --gate-fa-per-h")
        for t in args.thresh:
            if not report["results_by_threshold"][str(t)]["all_frozen"]["passes_gate"]:
                print(f"FROZEN GATE FAILED at threshold {t}: FA/h >= {args.gate_fa_per_h}", file=sys.stderr)
                return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
