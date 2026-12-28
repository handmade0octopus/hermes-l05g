"""Tests for holdout.py SHA-256 locking and build_streams.py pure synthesis functions."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

import build_streams as bs
import holdout
from generate_wilga_clips import NEAR_MISS_PHRASES
import whisper_win_kws as wk


def test_holdout_lock_verify_and_copy_guards(tmp_path: Path):
    data_dir = tmp_path / "data"
    locks_dir = tmp_path / "locks"
    data_dir.mkdir()
    locks_dir.mkdir()

    raw = data_dir / "rec.wav"
    raw.write_bytes(b"raw-holdout-recording-bytes")
    deriv = data_dir / "rec-ch0.wav"
    deriv.write_bytes(b"channel-0-bytes")
    unrelated = data_dir / "unrelated.wav"
    unrelated.write_bytes(b"unrelated training clip bytes")

    lock_path = locks_dir / "lock.json"
    lock = holdout.create_lock([raw, deriv], lock_path, source=raw)
    loaded = holdout.load_lock(lock_path)
    holdout.verify_lock(loaded, lock_path=lock_path)

    # Persisted JSON must not contain in-memory helper keys
    import json

    on_disk = json.loads(lock_path.read_text(encoding="utf-8"))
    assert "_base_dir" not in on_disk
    assert on_disk["schema_version"] == 1

    # Locked paths forbidden
    with pytest.raises(ValueError):
        holdout.assert_allowed(raw, loaded, lock_path=lock_path)
    with pytest.raises(ValueError):
        holdout.assert_allowed(deriv, loaded, lock_path=lock_path)

    # New derivative sharing source_stem + "-" prefix in source dir forbidden even if not in lock list
    new_deriv = data_dir / "rec-new-segment.wav"
    with pytest.raises(ValueError):
        holdout.assert_allowed(new_deriv, loaded, lock_path=lock_path)

    # Byte-identical copy in another directory forbidden via SHA-256
    copy_dir = tmp_path / "elsewhere"
    copy_dir.mkdir()
    byte_copy = copy_dir / "innocent_name.wav"
    byte_copy.write_bytes(raw.read_bytes())
    with pytest.raises(ValueError, match="Byte-identical"):
        holdout.assert_allowed(byte_copy, loaded, lock_path=lock_path)

    # Unrelated file allowed
    holdout.assert_allowed(unrelated, loaded, lock_path=lock_path)

    # Tampering detected by verify_lock
    raw.write_bytes(b"TAMPERED CONTENT")
    with pytest.raises(ValueError, match="changed"):
        holdout.verify_lock(loaded, lock_path=lock_path)
    raw.write_bytes(b"raw-holdout-recording-bytes")
    holdout.verify_lock(loaded, lock_path=lock_path)

    # CLI return codes
    assert holdout.main(["verify", "--lock-file", str(lock_path)]) == 0
    assert holdout.main(["check", "--lock-file", str(lock_path), "--path", str(raw)]) == 1
    assert holdout.main(["check", "--lock-file", str(lock_path), "--path", str(unrelated)]) == 0

    new_lock = locks_dir / "lock2.json"
    assert holdout.main([
        "create-lock", "--lock-file", str(new_lock),
        "--paths", str(unrelated), "--source", str(unrelated),
    ]) == 0
    assert holdout.main(["verify", "--lock-file", str(new_lock)]) == 0


def test_atomic_json_writes_valid_json(tmp_path: Path):
    import json as _json

    p = tmp_path / "sub" / "x.json"
    holdout.atomic_json(p, {"a": 1, "b": [1.0, 2.5]})
    assert _json.loads(p.read_text(encoding="utf-8")) == {"a": 1, "b": [1.0, 2.5]}


def test_near_miss_split_76_and_13_phrases():
    train_ph, hold_ph = bs.split_near_miss_phrases(NEAR_MISS_PHRASES)
    assert len(NEAR_MISS_PHRASES) == 89
    assert len(train_ph) == 76
    assert len(hold_ph) == 13
    assert not (train_ph & hold_ph)
    assert train_ph | hold_ph == set(NEAR_MISS_PHRASES)


def _toy_audio_pool(rng: np.random.Generator, n: int, lo_s: float = 0.4, hi_s: float = 0.9) -> list[np.ndarray]:
    out = []
    for _ in range(n):
        dur = float(rng.uniform(lo_s, hi_s))
        t = np.arange(int(dur * 16000)) / 16000.0
        freq = float(rng.uniform(180, 900))
        y = (0.3 * np.sin(2 * np.pi * freq * t) + 0.1 * rng.standard_normal(len(t))).astype(np.float32)
        out.append(y)
    return out


def test_synthesize_d2_streams_deterministic_and_label_compatible():
    rng = np.random.default_rng(7)
    pools = {
        "wilga_pos": _toy_audio_pool(rng, 8, 0.35, 0.6),
        "ctx_pos": _toy_audio_pool(rng, 8, 0.5, 1.0),
        "real_pos": _toy_audio_pool(rng, 4, 0.4, 0.8),
        "nm_neg": _toy_audio_pool(rng, 8, 0.3, 0.7),
        "wilga_neg": _toy_audio_pool(rng, 8, 0.3, 0.7),
        "fleurs_neg": _toy_audio_pool(rng, 6, 0.8, 1.5),
        "train_bg": _toy_audio_pool(rng, 6, 2.0, 3.0),
    }
    # Tiny smooth impulse response for RIR branch coverage
    rir = np.zeros(3200, dtype=np.float32)
    rir[0] = 1.0
    rir[100] = 0.3
    rir /= np.sqrt(np.sum(rir * rir))
    keys = [f"d2_train_{i:03d}" for i in range(3)]

    streams1, pl1 = bs.synthesize_d2_streams(pools, keys, stream_duration_s=24, seed=20261228, rir_audio=[rir])
    streams2, pl2 = bs.synthesize_d2_streams(pools, keys, stream_duration_s=24, seed=20261228, rir_audio=[rir])
    assert streams1.keys() == set(keys)
    for k in keys:
        assert streams1[k].shape == (24 * 16000,) and streams1[k].dtype == np.float32
        assert float(np.max(np.abs(streams1[k]))) <= 0.951
        np.testing.assert_array_equal(streams1[k], streams2[k])
        assert pl1[k] == pl2[k]
        assert len(pl1[k]) > 0
        kinds = {p["kind"] for p in pl1[k]}
        assert kinds.issubset({"wilga_pos", "ctx_pos", "real_pos", "nm_neg", "wilga_neg", "fleurs_neg"})

        # Labels from whisper_win_kws must work directly on these placements and produce positives
        nsamp = len(streams1[k])
        n80 = wk.n_ticks_for(nsamp)
        lab80, guard80 = wk.make_labels_80(pl1[k], n80)
        assert lab80.max() in (0, 1)
        assert int(lab80.sum()) > 0, f"Stream {k} produced no positive labels"

    all_kinds = {p["kind"] for pls in pl1.values() for p in pls}
    assert "ctx_pos" in all_kinds, f"Expected ctx_pos placements in test run, got kinds {all_kinds}"

    # Different seed gives different streams
    streams3, _ = bs.synthesize_d2_streams(pools, keys, stream_duration_s=24, seed=999, rir_audio=[rir])
    assert not np.array_equal(streams1[keys[0]], streams3[keys[0]])

    # Empty required pool raises clear ValueError
    bad_pools = dict(pools, ctx_pos=[])
    with pytest.raises(ValueError, match="ctx_pos"):
        bs.synthesize_d2_streams(bad_pools, keys, stream_duration_s=24)


def test_synthesize_legacy_and_cal_neg_streams():
    rng = np.random.default_rng(123)
    wp = _toy_audio_pool(rng, 6, 0.3, 0.6)
    rp = _toy_audio_pool(rng, 4, 0.4, 0.8)
    nm = _toy_audio_pool(rng, 6, 0.3, 0.7)
    fl = _toy_audio_pool(rng, 6, 0.8, 1.4)
    bg = _toy_audio_pool(rng, 8, 2.0, 4.0)

    legacy, placements = bs.synthesize_legacy_streams(wp, rp, nm, fl, bg, n_streams=2, stream_duration_s=20, seed=20261227)
    assert set(legacy.keys()) == {"train_00", "train_01"}
    for k in legacy:
        assert legacy[k].shape == (20 * 16000,)
        assert set(p["kind"] for p in placements[k]).issubset({"wilga_pos", "real_pos", "nm_neg", "fleurs_neg"})
        lab, _ = wk.make_labels_80(placements[k], wk.n_ticks_for(len(legacy[k])))
        assert isinstance(lab, np.ndarray)

    neg, meta = bs.synthesize_cal_negatives(bg, nm, neg_duration_s=30.0, seed=20261227)
    assert set(neg.keys()) == {"negval_bg", "negval_nm"}
    assert neg["negval_bg"].shape == (30 * 16000,)
    assert neg["negval_nm"].shape == (30 * 16000,)
    assert meta["nm_hold_count"] > 0


def test_synthesize_wilga_val_stream(tmp_path: Path):
    rng = np.random.default_rng(5)
    files = []
    for i in range(12):
        y = _toy_audio_pool(rng, 1, 0.3, 0.5)[0]
        p = tmp_path / f"wilga_val_{i:03d}.wav"
        bs.write_wav_i16(p, y)
        files.append(p)
    bg_clips = _toy_audio_pool(rng, 4, 3.0, 4.0)

    audio, placements = bs.synthesize_wilga_val_stream(files, bg_clips, count=10, seed=20261227)
    assert audio.dtype == np.float32 and len(audio) > 0
    assert np.all(np.isfinite(audio))
    assert float(np.max(np.abs(audio))) <= 0.98 + 1e-6
    assert len(placements) == 10
    for i, p in enumerate(placements):
        assert p["end_s"] > p["start_s"]
        assert "clip_gain" in p and "bg_level" in p
        if i > 0:
            assert p["start_s"] > placements[i - 1]["end_s"]

    # Too few files for requested count raises clear ValueError
    with pytest.raises(ValueError, match="Need at least"):
        bs.synthesize_wilga_val_stream(files[:3], bg_clips, count=10)
