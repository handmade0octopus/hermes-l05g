#!/usr/bin/env python3
"""One-shot locked holdout evaluation for WhisperWinKws (run LAST, never tune on outputs).

Prerequisites (enforced):
  - `--lock-file` exists, passes SHA-256 `verify_lock`, and the evaluated channel WAV(s)
    are byte-identical to at least one file inside the lock (`sha256` in locked hashes).
  - Model and threshold are already frozen (from `calA` and confirmed on the frozen
    negative corpus, never on this holdout).

Output JSON records BOTH counting conventions so results are never ambiguous:
  1. `n_events_cooldown_event_count` + `event_count_event_rows` +
     `event_count_label_times_s`: production online trigger rule (`WhisperWinKwsWake` and
     `event_count`: cooldown measured from last COUNTED event row).
  2. `n_event_clusters_cooldown2.16s` + `event_intervals_row_t_s` (when cooldown == 9):
     exact legacy `eval_holdout_win.py` display envelope grouping (merges consecutive
     above-threshold rows separated by `< cooldown` from the PREVIOUS above-threshold row).
     Never compare envelope count 2 directly with `event_count` without reading this note.

All file paths are omitted from the JSON report (only counts and SHA-256 lock digest
are recorded), and `"path"` fields are stripped from optional segment metadata.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

import numpy as np

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from win_stream_eval_lib import compute_b_matrix, decode_mono16k, event_count, onnx_score, window_features_np


def holdout_interval_clusters(sc: np.ndarray, threshold: float, cooldown: int = 9) -> tuple[list[list[float]], list[int]]:
    """Exact original `eval_holdout_win.py` interval envelope grouping."""
    tt = (np.arange(len(sc)) * 3 + 1) * 0.08
    above = np.flatnonzero(sc >= threshold)
    intervals: list[list] = []
    for idx in above:
        idx = int(idx)
        t0 = round(float(tt[idx] - 0.08), 2)
        if not intervals or (idx - intervals[-1][2]) >= cooldown:
            intervals.append([t0, round(float(tt[idx]), 2), idx])
        else:
            intervals[-1][1] = round(float(tt[idx]), 2)
            intervals[-1][2] = idx
    return [[iv[0], iv[1]] for iv in intervals], [iv[2] for iv in intervals]


def event_indices_count(sc: np.ndarray, threshold: float, cooldown: int) -> list[int]:
    ix = np.flatnonzero(sc >= threshold)
    if len(ix) == 0:
        return []
    out = [int(ix[0])]
    last = int(ix[0])
    for i in ix[1:]:
        i = int(i)
        if i - last >= cooldown:
            out.append(i)
            last = i
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--onnx", required=True)
    ap.add_argument("--offs", type=int, nargs="+", default=[-4, -3, -2, -1, 0, 1, 2])
    ap.add_argument("--thresh", type=float, required=True, help="Locked raw logit threshold, verbatim")
    ap.add_argument("--label", default="holdout")
    ap.add_argument("--out-dir", type=Path, required=True)
    ap.add_argument("--ch0-wav", type=Path, default=None, help="Locked holdout channel 0 WAV")
    ap.add_argument("--ch1-wav", type=Path, default=None, help="Locked holdout channel 1 WAV")
    ap.add_argument("--segments-json", type=Path, default=None, help="Optional ASR segment metadata JSON (labels NOT assumed human-verified)")
    ap.add_argument("--lock-file", type=Path, required=True, help="Holdout SHA-256 lock JSON (verified; channel WAVs must match locked hashes)")
    ap.add_argument("--cooldown", type=int, default=9)
    ap.add_argument("--whisper-model", default="mobiuslabsgmbh/faster-whisper-large-v3-turbo", help="faster-whisper HF repo id or local snapshot path (default: %(default)s)")
    ap.add_argument("--device", default="cuda")
    ap.add_argument("--compute-type", default="int8")
    ap.add_argument("--encode-bs", type=int, default=8)
    ap.add_argument("--force", action="store_true", help="Allow overwriting an existing holdout report (default: refuse to overwrite)")
    args = ap.parse_args(argv)

    if args.ch0_wav is None and args.ch1_wav is None:
        ap.error("Provide at least one of --ch0-wav or --ch1-wav")
    if args.encode_bs != 8:
        print(f"WARNING: --encode-bs={args.encode_bs} != 8 breaks batch-size parity with calibration.", file=sys.stderr)

    from holdout import load_lock, sha256, verify_lock

    lock = load_lock(args.lock_file)
    verify_lock(lock, lock_path=args.lock_file)
    locked_hashes = {row["sha256"] for row in lock["files"]}
    lock_file_sha = sha256(args.lock_file)

    out_dir = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    outp = out_dir / f"holdout_eval_{args.label}.json"
    if outp.exists() and not args.force:
        raise SystemExit(f"Refusing to overwrite existing holdout report {outp}. Choose a new --out-dir or pass --force deliberately.")

    # Validate all channel inputs BEFORE loading multi-GB encoder models (fail fast on unlocked audio).
    for ch_name, wav_p in (("ch0", args.ch0_wav), ("ch1", args.ch1_wav)):
        if wav_p is None:
            continue
        if not wav_p.is_file():
            raise SystemExit(f"Channel WAV not found: {wav_p}")
        wav_sha = sha256(wav_p)
        if wav_sha not in locked_hashes:
            raise SystemExit(
                f"Refusing holdout evaluation: {wav_p} SHA-256 is NOT in the verified lock. "
                "Lock the holdout files with holdout.py create-lock before training."
            )

    import onnxruntime as ort
    from faster_whisper import WhisperModel
    from faster_whisper.transcribe import get_ctranslate2_storage

    model = WhisperModel(args.whisper_model, device=args.device, compute_type=args.compute_type, cpu_threads=2)
    fe = model.feature_extractor
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1
    sess = ort.InferenceSession(args.onnx, sess_options=opts, providers=["CPUExecutionProvider"])

    report = {
        "label": args.label,
        "onnx": Path(args.onnx).name,
        "offs": [int(o) for o in args.offs],
        "score_type": "logit",
        "thresh": args.thresh,
        "locked_files_count": len(lock["files"]),
        "lock_file_sha256": lock_file_sha,
        "cooldown_frames": int(args.cooldown),
        "encode_bs": int(args.encode_bs),
        "channels": {},
    }

    for ch_name, wav_p in (("ch0", args.ch0_wav), ("ch1", args.ch1_wav)):
        if wav_p is None:
            continue
        audio = decode_mono16k(str(wav_p))
        B = compute_b_matrix(audio, model, fe, get_ctranslate2_storage, bs=args.encode_bs, workers=4)
        p = onnx_score(sess, window_features_np(B, np.array(args.offs, dtype=int)))
        np.save(out_dir / f"holdout_ch{ch_name[-1]}_scores_{args.label}.npy", p.astype(np.float32))

        intervals, _ = holdout_interval_clusters(p, args.thresh, args.cooldown)
        ev_rows = event_indices_count(p, args.thresh, args.cooldown)
        tt = (np.arange(len(p)) * 3 + 1) * 0.08
        ch_entry = {
            "n_rows": int(len(p)),
            "duration_s": round(len(audio) / 16000.0, 2),
            "max_score": round(float(p.max()), 4) if len(p) else None,
            "p99_score": round(float(np.quantile(p, 0.99)), 4) if len(p) else None,
            "n_events_cooldown_event_count": len(ev_rows),
            "event_count_rows": ev_rows,
            "event_count_tick_start_s": [round(float(3 * r * 0.08), 2) for r in ev_rows],
            "event_count_label_times_s": [round(float(tt[r]), 2) for r in ev_rows],
            "n_interval_envelopes_chained": len(intervals),
            "interval_envelopes_s": intervals,
        }
        if args.cooldown == 9:
            # Exact original field names for direct schema compatibility.
            ch_entry["n_event_clusters_cooldown2.16s"] = len(intervals)
            ch_entry["event_intervals_row_t_s"] = intervals
        report["channels"][ch_name] = ch_entry

    if args.segments_json is not None and args.segments_json.is_file():
        segs = json.loads(args.segments_json.read_text(encoding="utf-8"))
        clean_segs = []
        for s in segs:
            if isinstance(s, dict):
                clean_segs.append({k: v for k, v in s.items() if k != "path"})
            else:
                clean_segs.append(s)
        report["segments_json_metadata"] = clean_segs

    outp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["channels"], indent=2), flush=True)
    print(f"Holdout report written to {outp}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
