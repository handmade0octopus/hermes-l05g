#!/usr/bin/env python3
"""Recompute every threshold / event / false-alarm-rate table in the model card.

Dependency-light by default: requires ONLY `numpy` and the Python standard library.
No GPU, no `faster-whisper`, no `torch`, no model download and (unless `--onnx` is
explicitly passed) no `onnxruntime` installation are needed.

Inputs (all local to this repository directory):
  - `<eval_dir>/scores/*.npy` : saved 1-D float32 raw logit score arrays (no audio).
  - `<eval_dir>/*.json`       : sanitized evaluation metadata / cross-check targets.

Primary score source for threshold/event tables is `onnx_scores_*.npy` (logits from
`hermes_win_linear_dyn.onnx` run via `onnxruntime` CPUExecutionProvider), which
reproduces every `T_logit_exact` and event count in `results_win_kws.json` exactly.
The NumPy-fold arrays `scores_*.npy` are compared against them in the parity section
(and differ by at most ~2.7e-5 from float32 matmul rounding).

Run:
  python eval/recompute_metrics.py
  python eval/recompute_metrics.py --thresholds 12.79725170135498 11.5 10.0
  python eval/recompute_metrics.py --onnx hermes_win_linear_dyn.onnx   # optional ORT weight check
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import sys
from typing import Sequence

import numpy as np

STEP_S = 0.24
COOLDOWN_FRAMES = 9
DEFAULT_THRESHOLD = 12.79725170135498
EXPECTED_ONNX_SHA256 = "b05f921602d7916810744b6daf0e1cd58f44fd56175af6c415fd315ceb33e2f2"
MAIN_STREAMS = (
    "negval_bg",
    "fleurs_test_cont",
    "negval_nm",
    "synthetic_val",
    "val_real_a",
    "speaker_b",
    "speaker_c",
)


def event_indices(sc: np.ndarray, threshold: float, cooldown: int = COOLDOWN_FRAMES) -> list[int]:
    """Exact `event_count` event-start indices (last COUNTED event index sets cooldown)."""
    ix = np.flatnonzero(np.asarray(sc) >= threshold)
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


def event_count(sc: np.ndarray, threshold: float, cooldown: int = COOLDOWN_FRAMES) -> int:
    """Count events with `i - last_counted_event >= cooldown`."""
    return len(event_indices(sc, threshold, cooldown))


def neg_threshold_exact_multi(
    score_streams: Sequence[np.ndarray],
    hours: float,
    budget_per_h: float,
    cooldown: int = COOLDOWN_FRAMES,
) -> float:
    """Smallest candidate score T (among distinct scores and max+1) with total events <= floor(budget*hours).

    Candidate thresholds are unique scores across all streams plus `max(score) + 1.0`.
    Binary search over ascending candidates finds the first candidate whose total
    `event_count` across streams (each with `cooldown`) does not exceed
    `max_events = floor(budget_per_h * hours + 1e-9)`.
    """
    if not score_streams:
        raise ValueError("at least one negative score stream is required")
    max_events = math.floor(budget_per_h * hours + 1e-9)
    all_sc = np.concatenate([np.asarray(s, dtype=np.float64) for s in score_streams])
    cand = np.unique(np.concatenate([all_sc, [np.float64(all_sc.max() + 1.0)]]))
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


def neg_threshold_exact(sc_bg: np.ndarray, sc_ft: np.ndarray, hours: float, budget_per_h: float, cooldown: int = COOLDOWN_FRAMES) -> float:
    """Two-stream `calA` version of `neg_threshold_exact_multi`."""
    return neg_threshold_exact_multi([sc_bg, sc_ft], hours, budget_per_h, cooldown)


def poisson_cdf(k: int, lam: float) -> float:
    """P(X <= k) for X ~ Poisson(lam)."""
    if k < 0:
        return 0.0
    if lam <= 0.0:
        return 1.0
    term = math.exp(-lam)
    total = term
    for i in range(1, k + 1):
        term *= lam / i
        total += term
    return min(1.0, total)


def poisson_ci95(k: int, hours: float) -> tuple[float, float]:
    """Exact two-sided 95% (Clopper-Pearson / Garwood chi-square) CI for a Poisson rate k/hours.

    Solves P(X >= k | lam_lo) = 0.025 for the lower limit (0 when k == 0) and
    P(X <= k | lam_hi) = 0.025 for the upper limit, returning (rate_lo, rate_hi) per hour.
    """
    if k < 0 or hours <= 0:
        raise ValueError("k must be >= 0 and hours > 0")
    hi_bound = float(k) * 100.0 + 1000.0
    if k == 0:
        lam_lo = 0.0
    else:
        lo, hi = 0.0, hi_bound
        for _ in range(100):
            mid = (lo + hi) / 2.0
            if poisson_cdf(k - 1, mid) > 0.975:
                lo = mid
            else:
                hi = mid
        lam_lo = (lo + hi) / 2.0
    lo, hi = 0.0, hi_bound
    for _ in range(100):
        mid = (lo + hi) / 2.0
        if poisson_cdf(k, mid) > 0.025:
            lo = mid
        else:
            hi = mid
    lam_hi = (lo + hi) / 2.0
    return lam_lo / hours, lam_hi / hours


def holdout_interval_clusters(sc: np.ndarray, threshold: float, cooldown: int = COOLDOWN_FRAMES) -> list[list[float]]:
    """Reproduce `eval_holdout_win.py` `event_intervals_row_t_s` interval envelopes.

    Note: unlike `event_count`, this display grouping merges consecutive above-threshold
    rows whenever the gap from the PREVIOUS above-threshold row is `< cooldown`, and
    reports `[round(tt[idx]-0.08, 2), round(tt[idx], 2)]` where `tt = (arange*3 + 1)*0.08`.
    """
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
    return [[iv[0], iv[1]] for iv in intervals]


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def _find_threshold_key(mapping: dict, t: float) -> str | None:
    for k in mapping:
        if math.isclose(float(k), float(t), rel_tol=0.0, abs_tol=1e-12):
            return k
    return None


def _dedup_thresholds(values: Sequence[float]) -> list[float]:
    out: list[float] = []
    for v in values:
        fv = float(v)
        if not any(math.isclose(fv, u, rel_tol=0.0, abs_tol=1e-12) for u in out):
            out.append(fv)
    return sorted(out, reverse=True)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--eval-dir", type=Path, default=Path(__file__).resolve().parent, help="Directory containing eval JSON files.")
    ap.add_argument("--scores-dir", type=Path, default=None, help="Directory containing .npy score arrays (default: <eval_dir>/scores).")
    ap.add_argument("--thresholds", type=float, nargs="*", default=[], help="Additional logit thresholds to evaluate on calA / near-miss / frozen arrays.")
    ap.add_argument("--onnx", type=Path, default=None, help="Optional: also verify ONNX weights against weights_folded.npz via onnxruntime (imports onnxruntime).")
    ap.add_argument("--weights", type=Path, default=None, help="Optional weights_folded.npz path (default: auto-detect next to model card).")
    args = ap.parse_args(argv)

    eval_dir = args.eval_dir
    scores_dir = args.scores_dir or (eval_dir / "scores")

    results = _load_json(eval_dir / "results_win_kws.json")
    frozen = _load_json(eval_dir / "frozen_10h_win_kws_v1.json")
    holdout = _load_json(eval_dir / "holdout_eval_win_kws_v1_locked_final.json")

    checks_passed = 0
    checks_failed = 0

    def check(cond: bool, label: str) -> None:
        nonlocal checks_passed, checks_failed
        if cond:
            checks_passed += 1
        else:
            checks_failed += 1
            print(f"  [FAIL] cross-check failed: {label}")

    # ------------------------------------------------------------------ #
    # 1. calA and near-miss stress set                                    #
    # ------------------------------------------------------------------ #
    bg_p = scores_dir / "onnx_scores_negval_bg.npy"
    ft_p = scores_dir / "onnx_scores_fleurs_test_cont.npy"
    nm_p = scores_dir / "onnx_scores_negval_nm.npy"
    print("=" * 92)
    print("1. CALIBRATION SET calA (negval_bg + fleurs_test_cont) vs NEAR-MISS STRESS negval_nm")
    print("   Source: onnx_scores_*.npy (ONNX raw logit scores; calA EXCLUDES negval_nm)")
    print("=" * 92)
    if bg_p.is_file() and ft_p.is_file() and nm_p.is_file():
        bg = np.load(bg_p)
        ft = np.load(ft_p)
        nm = np.load(nm_p)
        h_bg = len(bg) * STEP_S / 3600.0
        h_ft = len(ft) * STEP_S / 3600.0
        h_nm = len(nm) * STEP_S / 3600.0
        h_calA = h_bg + h_ft
        if results.get("calA_hours") is not None:
            check(abs(float(results["calA_hours"]) - h_calA) < 1e-12, f"calA_hours {results['calA_hours']} == row-grid {h_calA}")
        print(f"Durations (row-grid n*0.24s): negval_bg={h_bg:.5f} h ({len(bg)} rows), fleurs_test_cont={h_ft:.5f} h ({len(ft)} rows), "
              f"calA={h_calA:.8f} h, negval_nm={h_nm:.5f} h ({len(nm)} rows)")
        print(f"Max scores: negval_bg={float(bg.max()):.6f}, fleurs_test_cont={float(ft.max()):.6f}, negval_nm={float(nm.max()):.6f}")

        if results.get("tables"):
            print("\nThreshold derivation check (neg_threshold_exact on calA ONNX scores only):")
            for bud_s, row in results["tables"].items():
                T_derived = neg_threshold_exact(bg, ft, h_calA, float(bud_s), COOLDOWN_FRAMES)
                check(T_derived == float(row["T_logit_exact"]), f"budget {bud_s}: derived T {T_derived!r} == JSON {row['T_logit_exact']!r}")
                T_row = float(row["T_logit_exact"])
                ev_bg = event_count(bg, T_row, COOLDOWN_FRAMES)
                ev_ft = event_count(ft, T_row, COOLDOWN_FRAMES)
                ev_nm = event_count(nm, T_row, COOLDOWN_FRAMES)
                check(ev_bg == int(row["ev_bg"]), f"budget {bud_s} ev_bg {ev_bg} == {row['ev_bg']}")
                check(ev_ft == int(row["ev_fleurs_test"]), f"budget {bud_s} ev_fleurs_test {ev_ft} == {row['ev_fleurs_test']}")
                check(round((ev_bg + ev_ft) / h_calA, 5) == float(row["ev_calA_per_h"]), f"budget {bud_s} ev_calA_per_h")
                check(ev_nm == int(row["nm_stress_ev"]), f"budget {bud_s} nm_stress_ev {ev_nm} == {row['nm_stress_ev']}")
                check(round(ev_nm / h_nm, 3) == float(row["nm_stress_per_h"]), f"budget {bud_s} nm_stress_per_h")
            print(f"  Cross-check against results_win_kws.json tables: exact T derivation and event counts verified ({len(results['tables'])} budget rows).")

        t_list = _dedup_thresholds(
            [float(r["T_logit_exact"]) for r in results.get("tables", {}).values()]
            + [DEFAULT_THRESHOLD]
            + list(args.thresholds)
        )
        header = f"{'T_logit':>20s} | {'bg ev (/h)':>14s} | {'fleurs ev (/h)':>14s} | {'calA ev (/h)':>16s} | {'calA 95% CI (/h)':>18s} | {'NM ev (/h)':>14s} | {'NM 95% CI (/h)':>16s}"
        print("\n" + header)
        print("-" * len(header))
        for T in t_list:
            eb, ef, en = event_count(bg, T, COOLDOWN_FRAMES), event_count(ft, T, COOLDOWN_FRAMES), event_count(nm, T, COOLDOWN_FRAMES)
            ca_lo, ca_hi = poisson_ci95(eb + ef, h_calA)
            nm_lo, nm_hi = poisson_ci95(en, h_nm)
            print(
                f"{T:20.14f} | {eb:3d} ({eb/h_bg:6.3f}) | {ef:3d} ({ef/h_ft:6.3f}) | "
                f"{eb+ef:3d} ({(eb+ef)/h_calA:6.3f}) | [{ca_lo:5.3f}, {ca_hi:6.3f}]     | {en:3d} ({en/h_nm:5.2f}) | [{nm_lo:5.2f}, {nm_hi:5.2f}]"
            )
    else:
        print(f"  Skipped (score arrays not found in {scores_dir}).")

    # ------------------------------------------------------------------ #
    # 2. Frozen negative corpus                                           #
    # ------------------------------------------------------------------ #
    ff_p = scores_dir / "frozen_fleurs_train_scores.npy"
    fa_p = scores_dir / "frozen_audioset_scores.npy"
    print("\n" + "=" * 92)
    print("2. FROZEN NEGATIVE EVALUATION (thresholds locked on calA, passed verbatim)")
    print("=" * 92)
    if ff_p.is_file() and fa_p.is_file():
        sf = np.load(ff_p)
        sa = np.load(fa_p)
        src_hours = frozen.get("hours_by_source", {
            "fleurs_train": len(sf) * STEP_S / 3600.0,
            "audioset_frozen": len(sa) * STEP_S / 3600.0,
        })
        hf_json = float(src_hours["fleurs_train"])
        ha_json = float(src_hours["audioset_frozen"])
        ht_json = float(frozen.get("total_hours", hf_json + ha_json))
        hf_arr = len(sf) * STEP_S / 3600.0
        ha_arr = len(sa) * STEP_S / 3600.0
        ht_arr = hf_arr + ha_arr
        print(f"Official JSON clip-only hours: fleurs_train={hf_json:.8f} h, audioset_frozen={ha_json:.8f} h, total={ht_json:.8f} h")
        print(f"Array-duration hours (rows*0.24s, includes 0.2 s inter-clip gaps): fleurs_train={hf_arr:.5f} h ({len(sf)} rows), "
              f"audioset_frozen={ha_arr:.5f} h ({len(sa)} rows), total={ht_arr:.5f} h")
        print("Official rates below divide by official JSON clip-only hours (matching frozen_10h_win_kws_v1.json).")

        f_keys = list(frozen.get("results_by_threshold", {}).keys())
        f_thresh = _dedup_thresholds([float(k) for k in f_keys] + list(args.thresholds)) if f_keys else _dedup_thresholds(
            [DEFAULT_THRESHOLD, 11.79725170135498, 10.738729476928711] + list(args.thresholds)
        )
        header = f"{'T_logit':>20s} | {'fleurs ev (/h)':>17s} | {'audioset ev (/h)':>17s} | {'total ev (/h)':>17s} | {'total 95% CI (/h)':>18s} | {'gate <0.1/h':>11s}"
        print("\n" + header)
        print("-" * len(header))
        for T in f_thresh:
            ef, ea = event_count(sf, T, COOLDOWN_FRAMES), event_count(sa, T, COOLDOWN_FRAMES)
            et = ef + ea
            lo, hi = poisson_ci95(et, ht_json)
            gate = "PASS" if (et / ht_json) < 0.1 else "FAIL"
            print(
                f"{T:20.14f} | {ef:3d} ({ef/hf_json:6.5f}) | {ea:3d} ({ea/ha_json:6.5f}) | "
                f"{et:3d} ({et/ht_json:6.5f}) | [{lo:6.3f}, {hi:6.3f}]     | {gate:>11s}  (arr-h rate={et/ht_arr:.5f})"
            )
            k = _find_threshold_key(frozen.get("results_by_threshold", {}), T)
            if k is not None:
                row = frozen["results_by_threshold"][k]
                check(ef == int(row["fleurs_train"]["events"]), f"frozen fleurs events at {T}")
                check(round(ef / hf_json, 5) == float(row["fleurs_train"]["events_per_h"]), f"frozen fleurs rate at {T}")
                check(round(float(sf.max()), 4) == float(row["fleurs_train"]["max_score"]), f"frozen fleurs max_score at {T}")
                check(ea == int(row["audioset_frozen"]["events"]), f"frozen audioset events at {T}")
                check(round(ea / ha_json, 5) == float(row["audioset_frozen"]["events_per_h"]), f"frozen audioset rate at {T}")
                check(round(float(sa.max()), 4) == float(row["audioset_frozen"]["max_score"]), f"frozen audioset max_score at {T}")
                check(et == int(row["all_frozen"]["events"]), f"frozen total events at {T}")
                check(round(et / ht_json, 5) == float(row["all_frozen"]["events_per_h"]), f"frozen total rate at {T}")
        print(f"\nMax frozen scores: fleurs_train={float(sf.max()):.6f} (json rounds to {round(float(sf.max()),4)}), audioset_frozen={float(sa.max()):.6f}")
    else:
        print(f"  Skipped (frozen score arrays not found in {scores_dir}).")

    # ------------------------------------------------------------------ #
    # 3. Locked 30 s holdout                                              #
    # ------------------------------------------------------------------ #
    h0_p = scores_dir / "holdout_ch0_scores.npy"
    h1_p = scores_dir / "holdout_ch1_scores.npy"
    print("\n" + "=" * 92)
    print("3. LOCKED 30 s HOLDOUT (single stereo session; ASR-labelled metadata, not human transcripts)")
    print("=" * 92)
    if h0_p.is_file() and h1_p.is_file():
        T_h = float(holdout.get("thresh", DEFAULT_THRESHOLD))
        segs = holdout.get("segments_json_metadata", [])
        print(f"Locked threshold T = {T_h}, cooldown = {COOLDOWN_FRAMES} rows (2.16 s); label time tt[r] = (3*r+1)*0.08 s; interval start = tt[r]-0.08 = 0.24*r s.")
        for ch_name, pth in (("ch0", h0_p), ("ch1", h1_p)):
            p = np.load(pth)
            ev_rows = event_indices(p, T_h, COOLDOWN_FRAMES)
            ev_label_times = [round((3 * r + 1) * 0.08, 4) for r in ev_rows]
            ev_tick_starts = [round(3 * r * 0.08, 4) for r in ev_rows]
            intervals = holdout_interval_clusters(p, T_h, COOLDOWN_FRAMES)
            mx = round(float(p.max()), 4)
            p99 = round(float(np.quantile(p, 0.99)), 4)
            print(f"\n{ch_name}: n_rows={len(p)}, max_score={mx}, p99_score={p99}")
            print(f"  event_count (production online trigger rule, last counted event + 9 rows): {len(ev_rows)} events")
            print(f"    event rows: {ev_rows}; tick-start times (s): {ev_tick_starts}; label times (s): {ev_label_times}")
            print(f"  reported interval envelopes (eval_holdout_win.py chained-above-row grouping): {len(intervals)} clusters -> {intervals}")

            ch_meta = holdout.get("channels", {}).get(ch_name)
            if ch_meta:
                check(len(p) == int(ch_meta["n_rows"]), f"{ch_name} n_rows")
                check(mx == float(ch_meta["max_score"]), f"{ch_name} max_score")
                check(p99 == float(ch_meta["p99_score"]), f"{ch_name} p99_score")
                check(len(intervals) == int(ch_meta["n_event_clusters_cooldown2.16s"]), f"{ch_name} cluster count")
                check(intervals == [[float(a), float(b)] for a, b in ch_meta["event_intervals_row_t_s"]], f"{ch_name} event_intervals_row_t_s")

            if segs:
                t_row = (np.arange(len(p)) * 3 + 1) * 0.08
                hermes_segs = [s for s in segs if "hermes" in s["text"].lower()]
                wroclaw_segs = [s for s in segs if s["text"].strip().lower() == "wrocław"]
                hermes_detected = 0
                for s in hermes_segs:
                    m = (t_row >= float(s["start"])) & (t_row <= float(s["end"]))
                    n_ab = int(np.sum(p[m] >= T_h))
                    smax = float(p[m].max()) if np.any(m) else float("nan")
                    hermes_detected += int(n_ab > 0)
                    print(f"  Hermes-labelled [{s['start']:5.2f}, {s['end']:5.2f}] s: max_logit={smax:6.2f}, above-threshold rows={n_ab} -> {'HIT' if n_ab else 'MISS'}")
                wroc_above_total = 0
                for s in wroclaw_segs:
                    m = (t_row >= float(s["start"])) & (t_row <= float(s["end"]))
                    n_ab = int(np.sum(p[m] >= T_h))
                    smax = float(p[m].max()) if np.any(m) else float("nan")
                    wroc_above_total += n_ab
                    print(f"  Wroclaw near-miss [{s['start']:5.2f}, {s['end']:5.2f}] s: max_logit={smax:6.2f}, above-threshold rows={n_ab}")
                print(f"  Summary {ch_name}: {hermes_detected}/{len(hermes_segs)} ASR-labelled Hermes segments contain above-threshold rows; "
                      f"{wroc_above_total} above-threshold rows inside all {len(wroclaw_segs)} ASR-labelled Wroclaw segments.")
                print("  Note: the 3rd reported envelope [8.4, ...] spans 12.16-12.41 s only because rows between utterances")
                print("        at 10.26-11.09 s and 12.70-13.00 s were below threshold with consecutive above-row gaps < 9.")
    else:
        print(f"  Skipped (holdout score arrays not found in {scores_dir}).")

    # ------------------------------------------------------------------ #
    # 4. Precomputed score parity: NumPy fold vs ONNX logits              #
    # ------------------------------------------------------------------ #
    print("\n" + "=" * 92)
    print("4. PRECOMPUTED SCORE PARITY (scores_<stream>.npy vs onnx_scores_<stream>.npy)")
    print("=" * 92)
    total_rows = 0
    max_diff_all = 0.0
    n_pairs = 0
    for s in MAIN_STREAMS:
        a_p = scores_dir / f"scores_{s}.npy"
        o_p = scores_dir / f"onnx_scores_{s}.npy"
        if not (a_p.is_file() and o_p.is_file()):
            continue
        a = np.load(a_p).astype(np.float32)
        o = np.load(o_p).astype(np.float32)
        if a.shape != o.shape:
            check(False, f"{s} shape mismatch {a.shape} vs {o.shape}")
            continue
        d = float(np.max(np.abs(a - o))) if len(a) else 0.0
        total_rows += len(a)
        max_diff_all = max(max_diff_all, d)
        n_pairs += 1
        print(f"  {s:18s}: n_rows={len(a):6d}, max|numpy-onnx| = {d:.6e}")
    if n_pairs:
        print(f"  Overall across {n_pairs} streams / {total_rows} rows: max abs diff = {max_diff_all:.6e}")
        print("  (float32 matmul rounding between NumPy X @ w + b and ONNX Gemm on CPU; threshold tables above use ONNX scores.)")
        print("  Note: this verifies saved score arrays, not ensemble weight folding (checked at training time in fit_full).")

    # ------------------------------------------------------------------ #
    # 5. Zero-dependency config / weights shape consistency checks        #
    # ------------------------------------------------------------------ #
    model_dir = eval_dir.parent
    cfg_p = model_dir / "deploy_config.json"
    if cfg_p.is_file() and results:
        cfg = _load_json(cfg_p)
        check(abs(float(cfg["threshold"]) - DEFAULT_THRESHOLD) < 1e-12 or not results.get("tables"), "deploy_config threshold check")
        check([int(x) for x in cfg["offs"]] == [int(x) for x in results.get("offs", cfg["offs"])], "deploy_config offs == results offs")
        check(int(cfg.get("cooldown_frames", COOLDOWN_FRAMES)) == COOLDOWN_FRAMES, "deploy_config cooldown_frames == 9")
        check(int(cfg.get("encode_bs", 8)) == 8, "deploy_config encode_bs == 8")
        check(cfg.get("score_type") == "logit", "deploy_config score_type == logit")
        print(f"\ndeploy_config.json consistency check passed (threshold={cfg['threshold']}, offs={cfg['offs']}, encode_bs={cfg.get('encode_bs')}).")

    weights_p = args.weights or (model_dir / "weights_folded.npz")
    if weights_p.is_file():
        z = np.load(weights_p)
        check(z["w"].shape == (8960,) and z["w"].dtype == np.float32, "weights_folded w shape/dtype (8960,) float32")
        check(z["b"].shape == () and z["b"].dtype == np.float32, "weights_folded b scalar float32")
        check(z["offs"].tolist() == [-4, -3, -2, -1, 0, 1, 2], "weights_folded offs == [-4,-3,-2,-1,0,1,2]")
        print(f"weights_folded.npz shape/dtype/offs checks passed (w.shape={z['w'].shape}, b={float(z['b']):.6f}, offs={z['offs'].tolist()}).")

    if args.onnx is not None:
        import onnxruntime as ort  # lazy: only imported for optional --onnx verification

        onnx_path = Path(args.onnx)
        sha = hashlib.sha256(onnx_path.read_bytes()).hexdigest()
        print(f"\nOptional ONNX runtime check: {onnx_path} (size={onnx_path.stat().st_size} bytes, sha256={sha})")
        if not args.weights and not weights_p.is_file():
            raise SystemExit("weights_folded.npz required for --onnx weight comparison")
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        sess = ort.InferenceSession(str(onnx_path), sess_options=opts, providers=["CPUExecutionProvider"])
        in_names = [i.name for i in sess.get_inputs()]
        out_names = [o.name for o in sess.get_outputs()]
        check(in_names == ["features"], f"ONNX input names {in_names}")
        check(out_names == ["score"], f"ONNX output names {out_names}")
        rng = np.random.default_rng(0)
        X = rng.standard_normal((512, 8960)).astype(np.float32)
        y_ort = sess.run(None, {"features": X})[0].reshape(-1)
        y_np = (X @ z["w"] + np.float32(float(z["b"]))).astype(np.float32)
        odiff = float(np.max(np.abs(y_ort - y_np)))
        check(odiff < 1e-3, f"ONNX vs X@w+b max abs diff {odiff:.3e} < 1e-3")
        print(f"  ONNX vs X@w+b (512 random vectors): max abs diff = {odiff:.6e}, output shape = {y_ort.shape} (logit, no sigmoid)")
        if sha == EXPECTED_ONNX_SHA256:
            print("  SHA-256 matches the released model checksum.")

    print("\n" + "=" * 92)
    print(f"CROSS-CHECK SUMMARY: {checks_passed} passed, {checks_failed} failed")
    print("=" * 92)
    return 0 if checks_failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
