"""Tests for whisper_win_kws pure label, event, threshold, fold, and person_tables functions."""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pytest

import whisper_win_kws as wk


def test_ctx_pos_included_in_labels_and_protection():
    pls = [
        {"kind": "wilga_pos", "start_s": 1.0, "end_s": 1.8, "act_a": 1.05, "act_b": 1.65},
        {"kind": "real_pos", "start_s": 3.0, "end_s": 3.8, "act_a": 3.1, "act_b": 3.7},
        {"kind": "ctx_pos", "start_s": 5.0, "end_s": 6.2, "act_a": 5.1, "act_b": 6.1},
        {"kind": "nm_neg", "start_s": 7.0, "end_s": 7.5, "act_a": 7.05, "act_b": 7.45},
        {"kind": "fleurs_neg", "start_s": 8.0, "end_s": 9.0, "act_a": 8.05, "act_b": 8.95},
    ]
    n80 = 150
    lab, guard = wk.make_labels_80(pls, n80)
    prot = wk.prot_mask_80(pls, n80)
    t = (np.arange(n80) + 1) * 0.08

    # ctx_pos must be positive AND protected
    a_ctx = max(5.1, 6.1 - 0.65)
    b_ctx = 6.1 + 0.12
    pos_ctx = (t >= a_ctx) & (t <= b_ctx)
    assert pos_ctx.any()
    assert np.all(lab[pos_ctx] == 1), "ctx_pos rows must be labeled positive"
    prot_ctx = (t >= 5.0 - 0.3) & (t <= 6.2 + 0.6)
    assert np.all(prot[prot_ctx]), "ctx_pos rows must be protected"

    # nm_neg and fleurs_neg must not be positive or protected
    for p in pls:
        if p["kind"] not in wk.POS_KINDS:
            inside = (t >= p["start_s"]) & (t <= p["end_s"])
            assert np.all(lab[inside] == 0)
            assert not np.any(prot[inside])

    # Guard rows are never positive
    assert not np.any((guard) & (lab == 1))


def test_event_count_and_unprotected_events_indices():
    sc = np.array([0.0, 20.0, 0.0, 20.0, 0.0, 20.0, 0.0], dtype=np.float32)
    # Above-threshold rows: 1, 3, 5. With cooldown 2: 1 fires (last=1), 3-1=2 >= 2 fires (last=3), 5-3=2 fires -> 3
    assert wk.event_count(sc, 10.0, cooldown=2) == 3
    # With cooldown 3: 1 fires, 3-1=1 <3 skip, 5-1=4 >=3 fires -> 2 (non-chain last event!)
    assert wk.event_count(sc, 10.0, cooldown=3) == 2

    # Protect row 1 only: remaining above-threshold rows at original indices 3 and 5
    prot = np.zeros(7, dtype=bool)
    prot[1] = True
    # unprotected_events: ok = (~prot) & (sc >= T), ix = flatnonzero(ok) -> original indices 3 and 5
    assert wk.unprotected_events(sc, prot, 10.0, cooldown=3) == 1  # 5 - 3 = 2 < 3 -> one event
    assert wk.unprotected_events(sc, prot, 10.0, cooldown=2) == 2  # 5 - 3 = 2 >= 2 -> two events


def test_neg_threshold_exact_optimality_and_budget_zero():
    rng = np.random.default_rng(42)
    sc_bg = rng.normal(loc=0.0, scale=2.0, size=20000).astype(np.float32)
    sc_ft = rng.normal(loc=1.0, scale=2.0, size=25000).astype(np.float32)
    # Add deterministic extreme spike shared region to test discrete boundary behavior
    sc_bg[500] = 15.0
    hours = (len(sc_bg) + len(sc_ft)) * wk.STEP_S / 3600.0

    for bud in (0.0, 0.1, 0.33, 0.5, 1.0, 2.0):
        T = wk.neg_threshold_exact(sc_bg, sc_ft, hours, bud)
        max_ev = math.floor(bud * hours + 1e-9)
        ev = wk.event_count(sc_bg, T, wk.COOLDOWN_FRAMES) + wk.event_count(sc_ft, T, wk.COOLDOWN_FRAMES)
        assert ev <= max_ev, f"budget {bud}: events {ev} > max_events {max_ev}"

        cand = np.unique(np.concatenate([sc_bg, sc_ft, [np.float64(max(sc_bg.max(), sc_ft.max()) + 1.0)]]))
        idx = int(np.searchsorted(cand, T))
        assert idx < len(cand) and float(cand[idx]) == T
        if idx > 0:
            prev_T = float(cand[idx - 1])
            prev_ev = wk.event_count(sc_bg, prev_T, wk.COOLDOWN_FRAMES) + wk.event_count(sc_ft, prev_T, wk.COOLDOWN_FRAMES)
            assert prev_ev > max_ev, f"budget {bud}: predecessor threshold also satisfies budget ({prev_ev} <= {max_ev})"

    T0 = wk.neg_threshold_exact(sc_bg, sc_ft, hours, 0.0)
    expected_t0 = float(max(sc_bg.max(), sc_ft.max())) + 1.0
    assert T0 == expected_t0, (T0, expected_t0)

    # Multi-stream equivalence to two-stream function
    T_multi = wk.neg_threshold_exact_multi([sc_bg, sc_ft], hours, 0.5, cooldown=wk.COOLDOWN_FRAMES)
    assert T_multi == wk.neg_threshold_exact(sc_bg, sc_ft, hours, 0.5)


class FakeTensor:
    """Minimal tensor wrapper supporting detach().cpu().numpy() for fold_ensemble tests."""

    def __init__(self, arr: np.ndarray):
        self.arr = np.asarray(arr)

    def detach(self):
        return self

    def cpu(self):
        return self

    def numpy(self) -> np.ndarray:
        return self.arr


class FakeModel:
    def __init__(self, w_row: np.ndarray, b_val: float, mu: np.ndarray, sd: np.ndarray):
        self.net = [type("Lin", (), {"weight": FakeTensor(w_row[None, :]), "bias": FakeTensor(np.array([b_val]))})()]
        self.mu = FakeTensor(mu)
        self.sd = FakeTensor(sd)


def test_fold_ensemble_exact_logit_mean_on_raw_features():
    rng = np.random.default_rng(9)
    dim = 8960
    models = []
    for _ in range(3):
        w_n = rng.standard_normal(dim).astype(np.float32) * 0.05
        b_n = float(rng.normal(0, 2))
        mu = rng.normal(loc=3.0, scale=2.0, size=dim).astype(np.float32)  # non-zero mean exposes raw-vs-normalized bug
        sd = rng.uniform(0.5, 3.0, size=dim).astype(np.float32)
        models.append(FakeModel(w_n, b_n, mu, sd))

    X = rng.normal(size=(200, dim)).astype(np.float32)
    ref_logits = np.zeros(len(X), dtype=np.float64)
    for m in models:
        w_n = m.net[0].weight.numpy()[0].astype(np.float64)
        b_n = float(m.net[0].bias.numpy()[0])
        mu = m.mu.numpy().astype(np.float64)
        sd = m.sd.numpy().astype(np.float64)
        # Correct normalized forward on raw X:
        ref_logits += (((X.astype(np.float64) - mu) / sd) @ w_n + b_n) / len(models)

    w_fold, b_fold = wk.fold_ensemble(models)
    assert w_fold.shape == (dim,) and w_fold.dtype == np.float32 and isinstance(b_fold, float)
    out = wk.score_folded(X, w_fold, b_fold)
    assert out.dtype == np.float32
    max_diff = float(np.max(np.abs(out.astype(np.float64) - ref_logits)))
    assert max_diff < 1e-3, f"Fold parity failed: {max_diff}"

    # Sanity: comparing against UNNORMALIZED w_n.x + b_n is wildly wrong (what the old bug did)
    wrong_ref = np.zeros(len(X), dtype=np.float64)
    for m in models:
        w_n = m.net[0].weight.numpy()[0].astype(np.float64)
        b_n = float(m.net[0].bias.numpy()[0])
        wrong_ref += ((X.astype(np.float64) @ w_n) + b_n) / len(models)
    assert float(np.max(np.abs(wrong_ref - ref_logits))) > 1.0


def test_person_tables_manifests_and_keys(tmp_path: Path):
    man = tmp_path / "manifests"
    man.mkdir()

    # Build synthetic row scores with known label times t_row = (3*r+1)*0.08
    n_rows = 400
    sc = np.full(n_rows, -5.0, dtype=np.float32)
    T = 10.0

    def put_peak(end_s: float, value: float):
        t_row = (np.arange(n_rows) * 3 + 1) * 0.08
        idx = np.flatnonzero((t_row >= end_s - 0.75) & (t_row <= end_s + 0.35))
        sc[idx[len(idx) // 2]] = value

    s2_items = [{"name": "s1", "start_s": 0.5, "end_s": 1.2}, {"name": "s2", "start_s": 2.0, "end_s": 2.8}]
    (man / "s2_utterances.json").write_text(json.dumps(s2_items))
    put_peak(1.2, 30.0)  # s1 hit
    put_peak(2.8, 3.0)   # s2 miss

    sb_items = [
        {"name": "v1", "start_s": 4.0, "end_s": 4.5},
        {"name": "v2", "start_s": 5.0, "end_s": 5.5},
        {"name": "tr1", "start_s": 6.0, "end_s": 6.5},
    ]
    (man / "speaker_b_utterances.json").write_text(json.dumps(sb_items))
    (man / "speaker_b_val_stems.json").write_text(json.dumps(["v1", "v2"]))
    put_peak(4.5, 25.0)  # v1 hit -> speaker_b_val 1/2
    put_peak(5.5, -1.0)  # v2 miss
    put_peak(6.5, 40.0)  # tr1 hit -> speaker_b_train_diag 1/1

    sc_items = [{"name": "c1", "start_s": 7.0, "end_s": 7.5}]
    (man / "speaker_c_utterances.json").write_text(json.dumps(sc_items))
    put_peak(7.5, 50.0)  # speaker_c_diag 1/1

    # wilga placements separated in time; background peaks in unprotected area
    sw_items = [{"start_s": 10.0, "end_s": 10.6}, {"start_s": 12.0, "end_s": 12.6}]
    (man / "wilga_val_placements.json").write_text(json.dumps(sw_items))
    sw_sc = np.full(2000, -5.0, dtype=np.float32)  # 480 s of row-grid time
    t_sw = (np.arange(len(sw_sc)) * 3 + 1) * 0.08
    for end_s in (10.6, 12.6):
        sw_sc[np.flatnonzero((t_sw >= end_s - 0.75) & (t_sw <= end_s + 0.35))] = 30.0
    # Above-threshold sw_sc rows are all inside protected [start-0.3, end+0.6] windows -> bg ev/h == 0.0
    # (check the 10.6 window ends before protected end 10.6+0.6=11.2: yes, max t_row = 10.95 < 11.2; start of first window min t_row >= 9.85 >= 9.7 -> all protected)

    sc_dict = {"s2_user": sc, "speaker_b": sc, "speaker_c": sc, "wilga_val_stream": sw_sc, "negval_nm": np.array([0.0, 20.0, 20.0], dtype=np.float32)}
    out = wk.person_tables(sc_dict, T, man)
    assert out["s2"] == "1/2"
    assert out["speaker_b_val"] == "1/2"
    assert out["speaker_b_train_diag"] == "1/1"
    assert out["speaker_c_diag"] == "1/1"
    assert out["wilga"] == "2/2"
    assert out["wilga_bg_ev_per_h"] == 0.0
    assert "wilga_bg_ev_per_h" in out
    assert out["nm_stress_ev"] == 1  # rows 1 and 2 contiguous above T -> 1 event with cooldown 9
    assert out["nm_stress_per_h"] == round(1 / (3 * wk.STEP_S / 3600.0), 3)

    # Empty/missing manifests skip optional groups gracefully without KeyError
    empty_man = tmp_path / "empty_man"
    empty_man.mkdir()
    out_empty = wk.person_tables({"negval_nm": np.zeros(100, dtype=np.float32)}, T, empty_man)
    assert out_empty == {"nm_stress_ev": 0, "nm_stress_per_h": 0.0}
