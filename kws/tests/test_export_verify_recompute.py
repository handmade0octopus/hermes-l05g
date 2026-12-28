"""Tests for verify_model.py, export_win_onnx.py, and HF eval/recompute_metrics.py.

Tests run with numpy + pytest only (tests needing torch/onnxruntime/onnx skip cleanly
when those packages are absent and run for real when they are installed).
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

import verify_model

REPO_ROOT = Path(__file__).resolve().parents[2]
HF_EVAL_DIR = REPO_ROOT / "hf" / "hermes-wake-pl" / "eval"
KWS_DIR = Path(__file__).resolve().parents[1]


def _load_recompute_module():
    path = HF_EVAL_DIR / "recompute_metrics.py"
    assert path.is_file(), f"recompute_metrics.py not found at {path}"
    spec = importlib.util.spec_from_file_location("recompute_metrics_test", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def test_verify_model_file_checks_without_onnxruntime(tmp_path: Path):
    # Fake ONNX placeholder file (size/hash skipped) to exercise weights/npz/config checks
    (tmp_path / "hermes_win_linear_dyn.onnx").write_bytes(b"\x00" * 1024)
    rng = np.random.default_rng(0)
    np.savez(
        tmp_path / "weights_folded.npz",
        w=rng.standard_normal(8960).astype(np.float32),
        b=np.array(-4.136, dtype=np.float32),
        offs=np.array([-4, -3, -2, -1, 0, 1, 2]),
    )
    cfg = {
        "onnx": "hermes_win_linear_dyn.onnx",
        "threshold": 12.79725170135498,
        "offs": [-4, -3, -2, -1, 0, 1, 2],
        "whisper_model_path": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
        "score_type": "logit",
        "cooldown_frames": 9,
        "encode_bs": 8,
    }
    (tmp_path / "deploy_config.json").write_text(json.dumps(cfg, indent=2))

    rep = verify_model.verify_model_dir(tmp_path, check_sha256=False, expected_size=None, run_onnx_checks=False)
    assert rep["ok"] is True and rep["errors"] == []
    assert rep["checks"]["sha256"] == "skipped"
    assert rep["checks"]["deploy_config"] is True

    # Corrupt encode_bs -> fails consistency check with error listed
    cfg_bad = dict(cfg, encode_bs=1)
    (tmp_path / "deploy_config.json").write_text(json.dumps(cfg_bad))
    rep_bad = verify_model.verify_model_dir(tmp_path, check_sha256=False, expected_size=None, run_onnx_checks=False)
    assert rep_bad["ok"] is False
    assert any("encode_bs" in e for e in rep_bad["errors"])

    # Relative onnx resolution pointing elsewhere -> fails
    (tmp_path / "deploy_config.json").write_text(json.dumps(dict(cfg, onnx="other_dir/missing.onnx")))
    rep_bad2 = verify_model.verify_model_dir(tmp_path, check_sha256=False, expected_size=None, run_onnx_checks=False)
    assert rep_bad2["ok"] is False

    # Missing deploy_config.json -> graceful skip (matches /tmp-free model-only directory layout)
    (tmp_path / "deploy_config.json").unlink()
    rep_no_cfg = verify_model.verify_model_dir(tmp_path, check_sha256=False, expected_size=None, run_onnx_checks=False)
    assert rep_no_cfg["ok"] is True and rep_no_cfg["deploy_config_present"] is False


def test_poisson_ci_and_helpers_in_recompute_module():
    rm = _load_recompute_module()
    lo0, hi0 = rm.poisson_ci95(0, 3.1000666666666667)
    assert lo0 == 0.0 and abs(hi0 - 1.1899355242) < 1e-8
    lo2, hi2 = rm.poisson_ci95(2, 1.0)
    assert abs(lo2 - 0.2422092785) < 1e-8 and abs(hi2 - 7.2246876677) < 1e-8

    # event_count non-chain vs chained holdout clusters distinction on synthetic scores
    sc = np.zeros(120, dtype=np.float32)
    # rows 7,8; 17,18,19; 35,36,37; 44,45; 53,54,55 (pattern analogous to close holdout utterances)
    for r in (7, 8, 17, 18, 19, 35, 36, 37, 44, 45, 53, 54, 55):
        sc[r] = 20.0
    assert rm.event_count(sc, 12.797, cooldown=9) == 5
    intervals = rm.holdout_interval_clusters(sc, 12.797, cooldown=9)
    assert len(intervals) == 3


def test_recompute_metrics_on_synthetic_fixture_and_tamper_detection(tmp_path: Path):
    rm = _load_recompute_module()
    eval_dir = tmp_path / "eval"
    scores_dir = eval_dir / "scores"
    scores_dir.mkdir(parents=True)

    rng = np.random.default_rng(321)

    def rand_scores(n: int, offset: float = 0.0) -> np.ndarray:
        return (rng.normal(-3.0, 2.0, size=n) + offset).astype(np.float32)

    bg = rand_scores(1200)
    ft = rand_scores(1600)
    nm = rand_scores(1000)
    nm[50] = 30.0
    nm[200] = 25.0  # two events separated by >=9 rows
    # Inject some spikes in bg/ft so thresholds vary across budgets
    bg[100:110] = 18.0  # 1 event
    ft[200:203] = 22.0  # another cluster separated from bg by stream boundary

    arrays: dict[str, np.ndarray] = {
        "onnx_scores_negval_bg": bg,
        "onnx_scores_fleurs_test_cont": ft,
        "onnx_scores_negval_nm": nm,
    }
    for key in ("negval_bg", "fleurs_test_cont", "negval_nm"):
        arrays[f"scores_{key}"] = (arrays[f"onnx_scores_{key}"] + np.float32(1e-6)).astype(np.float32)
    for k in ("synthetic_val", "val_real_a", "speaker_b", "speaker_c"):
        o = rand_scores(200) + 5.0
        arrays[f"onnx_scores_{k}"] = o
        arrays[f"scores_{k}"] = (o + np.float32(1e-6)).astype(np.float32)

    ff = rand_scores(5000)
    fa = rand_scores(1000)
    ff[10] = 30.0
    ff[50] = 25.0
    arrays["frozen_fleurs_train_scores"] = ff
    arrays["frozen_audioset_scores"] = fa

    for k, arr in arrays.items():
        np.save(scores_dir / f"{k}.npy", arr)

    # Construct matching results JSON using exact module functions
    calA_hours = (len(bg) + len(ft)) * 0.24 / 3600.0
    tables = {}
    for bud in (0.0, 0.33, 1.0):
        T = rm.neg_threshold_exact(bg, ft, calA_hours, bud, cooldown=9)
        eb = rm.event_count(bg, T, 9)
        ef = rm.event_count(ft, T, 9)
        en = rm.event_count(nm, T, 9)
        tables[str(bud)] = {
            "T_logit_exact": T,
            "ev_bg": eb,
            "ev_fleurs_test": ef,
            "ev_calA_per_h": round((eb + ef) / calA_hours, 5),
            "nm_stress_ev": en,
            "nm_stress_per_h": round(en / (len(nm) * 0.24 / 3600.0), 3),
        }
    (eval_dir / "results_win_kws.json").write_text(json.dumps({
        "calA_hours": calA_hours,
        "offs": [-4, -3, -2, -1, 0, 1, 2],
        "tables": tables,
    }))

    # Frozen matching JSON
    hf, ha = 1.2, 0.3
    results_by_t = {}
    for T in (12.79725170135498, 11.79725170135498):
        ef = rm.event_count(ff, T, 9)
        ea = rm.event_count(fa, T, 9)
        results_by_t[str(T)] = {
            "fleurs_train": {"events": ef, "events_per_h": round(ef / hf, 5), "max_score": round(float(ff.max()), 4)},
            "audioset_frozen": {"events": ea, "events_per_h": round(ea / ha, 5), "max_score": round(float(fa.max()), 4)},
            "all_frozen": {"events": ef + ea, "events_per_h": round((ef + ea) / (hf + ha), 5)},
        }
    (eval_dir / "frozen_10h_win_kws_v1.json").write_text(json.dumps({
        "hours_by_source": {"fleurs_train": hf, "audioset_frozen": ha},
        "total_hours": hf + ha,
        "results_by_threshold": results_by_t,
    }))

    # Holdout matching JSON
    hch0 = np.full(125, -3.0, dtype=np.float32)
    hch0[7:9] = 25.0  # label times 1.76, 2.0 -> inside [1.55, 2.06]
    hch0[17:19] = 25.0  # label times 4.16, 4.40 -> inside [4.04, 4.60]
    np.save(scores_dir / "holdout_ch0_scores.npy", hch0)
    np.save(scores_dir / "holdout_ch1_scores.npy", hch0)
    channels_meta = {}
    for ch in ("ch0", "ch1"):
        p = np.load(scores_dir / f"holdout_{ch}_scores.npy")
        channels_meta[ch] = {
            "n_rows": len(p),
            "max_score": round(float(p.max()), 4),
            "p99_score": round(float(np.quantile(p, 0.99)), 4),
            "n_event_clusters_cooldown2.16s": len(rm.holdout_interval_clusters(p, 12.79725170135498, 9)),
            "event_intervals_row_t_s": rm.holdout_interval_clusters(p, 12.79725170135498, 9),
        }
    (eval_dir / "holdout_eval_win_kws_v1_locked_final.json").write_text(json.dumps({
        "thresh": 12.79725170135498,
        "channels": channels_meta,
        "segments_json_metadata": [
            {"start": 1.55, "end": 2.06, "text": "Hermes"},
            {"start": 0.0, "end": 1.3, "text": "Wrocław"},
        ],
    }))

    # Run without parent model files present (eval_dir.parent = tmp_path has no deploy_config.json / npz -> skips gracefully)
    assert rm.main(["--eval-dir", str(eval_dir), "--scores-dir", str(scores_dir)]) == 0

    # Tamper a cross-check JSON value -> must fail (return code 1)
    bad_frozen = json.loads((eval_dir / "frozen_10h_win_kws_v1.json").read_text())
    bad_frozen["results_by_threshold"]["12.79725170135498"]["all_frozen"]["events"] = 999
    (eval_dir / "frozen_10h_win_kws_v1.json").write_text(json.dumps(bad_frozen))
    assert rm.main(["--eval-dir", str(eval_dir), "--scores-dir", str(scores_dir)]) == 1


@pytest.mark.skipif(not (HF_EVAL_DIR / "scores").is_dir(), reason="Published HF eval/scores directory not present in this checkout")
def test_recompute_metrics_on_published_hf_eval_via_subprocess():
    proc = subprocess.run(
        [sys.executable, "-B", str(HF_EVAL_DIR / "recompute_metrics.py")],
        capture_output=True, text=True, cwd=str(REPO_ROOT),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "79 passed, 0 failed" in proc.stdout
    assert "Overall across 7 streams / 77356 rows: max abs diff = 2.670288e-05" in proc.stdout
    assert "12.79725170135498" in proc.stdout and "0.19727" in proc.stdout
    assert "Summary ch0: 5/5 ASR-labelled Hermes segments" in proc.stdout
    assert "Summary ch1: 5/5 ASR-labelled Hermes segments" in proc.stdout


def test_export_and_verify_real_onnx_when_torch_available(tmp_path: Path):
    torch = pytest.importorskip("torch", reason="torch not installed in this test venv")
    pytest.importorskip("onnxruntime", reason="onnxruntime not installed in this test venv")
    onnx_pkg = pytest.importorskip("onnx", reason="onnx not installed in this test venv")

    import export_win_onnx

    rng = np.random.default_rng(2026)
    w = rng.standard_normal(8960).astype(np.float32) * 0.05
    b = -4.1360073
    out_onnx = tmp_path / "hermes_win_linear_dyn.onnx"

    rep = export_win_onnx.export_linear_onnx(w, b, out_onnx, opset_version=17)
    assert rep["input_names"] == ["features"]
    assert rep["output_names"] == ["score"]
    assert rep["onnx_parity_max_abs"] < 1e-4

    mod = onnx_pkg.load(str(out_onnx))
    assert mod.ir_version == 8
    assert [(o.domain, o.version) for o in mod.opset_import] == [("", 17)]
    assert [i.name for i in mod.graph.input] == ["features"]
    assert [o.name for o in mod.graph.output] == ["score"]
    assert [n.op_type for n in mod.graph.node] == ["Gemm", "Constant", "Squeeze"]

    # Write weights npz and deploy_config.json, then run full verify_model_dir and CLI
    np.savez(tmp_path / "weights_folded.npz", w=w, b=np.array(b, dtype=np.float32), offs=np.array([-4, -3, -2, -1, 0, 1, 2]))
    (tmp_path / "deploy_config.json").write_text(json.dumps({
        "onnx": "hermes_win_linear_dyn.onnx",
        "threshold": 12.79725170135498,
        "offs": [-4, -3, -2, -1, 0, 1, 2],
        "whisper_model_path": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
        "score_type": "logit",
        "cooldown_frames": 9,
        "encode_bs": 8,
    }, indent=2))

    full_rep = verify_model.verify_model_dir(
        tmp_path, check_sha256=False, expected_size=None, run_onnx_checks=True,
    )
    assert full_rep["ok"] is True, full_rep["errors"]
    assert full_rep["onnx_runtime"]["weights_max_abs_diff"] < 1e-3
    assert full_rep["onnx_runtime"]["linearity_residual"] < 1e-3

    assert verify_model.main(["--model-dir", str(tmp_path), "--skip-sha256", "--skip-size"]) == 0
    assert export_win_onnx.main(["--weights", str(tmp_path / "weights_folded.npz"), "--verify-only", "--onnx", str(out_onnx)]) == 0


def test_real_fit_probe_and_fold_parity_when_torch_available():
    torch = pytest.importorskip("torch", reason="torch not installed in this test venv")

    import probe_lib
    import whisper_win_kws as wk

    rng = np.random.default_rng(77)
    n = 2500
    dim = 256  # smaller dim keeps CPU fit fast while exercising real fit_probe math
    X_neg = rng.normal(0.0, 1.0, size=(n, dim)).astype(np.float32)
    X_pos = rng.normal(0.8, 1.0, size=(600, dim)).astype(np.float32)
    X = np.concatenate([X_neg, X_pos], axis=0)
    y = np.concatenate([np.zeros(n, dtype=np.float32), np.ones(len(X_pos), dtype=np.float32)])

    models = [probe_lib.fit_probe(X, y, "linear", wd=0.01, lr=0.005, epochs=10, pw_mode="sqrt", seed=s, dev="cpu") for s in (0, 1, 2)]
    w, b = wk.fold_ensemble(models)
    chk = X[:512]
    ref = np.mean([probe_lib.score_features(m, chk, dev="cpu") for m in models], axis=0)
    folded = wk.score_folded(chk, w, b)
    fold_diff = float(np.max(np.abs(folded - ref)))
    assert fold_diff < 1e-3, f"Real fit_probe fold parity failed: {fold_diff}"
