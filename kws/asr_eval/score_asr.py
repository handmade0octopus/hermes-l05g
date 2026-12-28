#!/usr/bin/env python3
"""Score and compare ASR result JSON files produced by run_whisper_asr.py / run_lfm3_asr.py.

Pure standard library (plus sibling `wer_utils.py`). Prints WER (with Polish numeral
normalization), WER without diacritics, exact normalized match rate, latency mean/median/p95,
and hallucination counts on the `noise` group, with sample errors for speech groups.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import statistics
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from wer_utils import norm_text, summarize_wer  # noqa: E402

GROUPS = ["fleurs_clean", "fleurs_far", "cmd_clean", "cmd_far", "noise"]


def score_file(path: str, max_per_group: int = 0) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    items = data["items"]
    out = {"tag": data.get("tag", Path(path).stem), "groups": {}}
    for g in GROUPS:
        rows = [it for it in items if it["group"] == g]
        if max_per_group > 0:
            rows = rows[:max_per_group]
        if not rows:
            continue
        times = sorted(it["time_s"] for it in rows if it.get("time_s", 0) > 0) or [0.0]
        info = summarize_wer([(it["ref"], it["hyp"]) for it in rows])
        info["n"] = len(rows)
        info["lat_mean_s"] = round(statistics.mean(times), 3)
        info["lat_p50_s"] = round(statistics.median(times), 3)
        info["lat_p95_s"] = round(times[min(len(times) - 1, int(len(times) * 0.95))], 3)
        if g == "noise":
            non_empty = [it for it in rows if norm_text(it["hyp"]) != ""]
            info["hallucinated_clips"] = len(non_empty)
            info["hallucinated_examples"] = [it["hyp"] for it in non_empty[:6]]
        else:
            worst = sorted(rows, key=lambda it: abs(len(norm_text(it["hyp"]).split()) - len(norm_text(it["ref"]).split())), reverse=True)[:5]
            info["sample_errors"] = [{"ref": w["ref"], "hyp": w["hyp"]} for w in worst]
        out["groups"][g] = info
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("files", nargs="+", help="Result JSON files to score")
    ap.add_argument("--out", default="", help="Optional JSON output path with detailed metrics and error examples")
    ap.add_argument("--max-per-group", type=int, default=0, help="Only score first N items per group (0 = all present)")
    args = ap.parse_args(argv)
    scored = [score_file(f, args.max_per_group) for f in args.files]
    header = f"{'tag':30s} | {'set':13s} | {'WER':>6s} {'WERnd':>6s} {'exact':>6s} | {'lat50':>6s} {'lat95':>6s} | noise/err"
    print(header)
    print("-" * len(header))
    for s in scored:
        for g, info in s["groups"].items():
            extra = f"halluc={info['hallucinated_clips']}/{info['n']}" if g == "noise" else ""
            n_col = info.get("n", 0)
            print(f"{s['tag'][:30]:30s} | {g:13s} | {info['wer']:6.3f} {info['wer_no_diacritics']:6.3f} {info['exact_norm_match']:6.3f} | {info['lat_p50_s']:6.2f} {info['lat_p95_s']:6.2f} | {extra or 'n=' + str(n_col)}")
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(scored, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
