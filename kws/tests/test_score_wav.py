"""Tests for score_wav.py pure geometry, batching, cooldown, WAV validation, and CLI isolation."""

from __future__ import annotations

import subprocess
import sys
import wave
from pathlib import Path

import numpy as np
import pytest

import score_wav
import win_stream_eval_lib

KWS_DIR = Path(__file__).resolve().parents[1]


class FakeInput:
    name = "features"


class FakeLinearSession:
    """Deterministic fake ONNX session implementing X @ w + b (no onnxruntime needed)."""

    def __init__(self, w: np.ndarray, b: float, return_col_vector: bool = True):
        self.w = w
        self.b = b
        self.return_col_vector = return_col_vector
        self.seen_shapes: list[tuple] = []

    def get_inputs(self):
        return [FakeInput()]

    def run(self, out_names, feed):
        X = feed["features"]
        self.seen_shapes.append(X.shape)
        y = (X.astype(np.float32) @ self.w + np.float32(self.b)).astype(np.float32)
        if self.return_col_vector:
            y = y.reshape(-1, 1)
        return [y]


def make_wav(path: Path, samples: np.ndarray, rate: int = 16000, channels: int = 1, width: int = 2) -> Path:
    pcm = np.asarray(samples)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(width)
        wf.setframerate(rate)
        wf.writeframes(pcm.astype("<i2").tobytes())
    return path


def test_window_bounds_exact_samples():
    w0, w1 = score_wav.compute_window_bounds(0)
    assert (w0, w1) == (-21 * 1280, 4 * 1280) == (-26880, 5120)
    w0_1, w1_1 = score_wav.compute_window_bounds(1)
    assert (w0_1, w1_1) == ((3 - 21) * 1280, (3 + 4) * 1280)
    for r in (0, 1, 2, 7, 8, 123):
        a, b = score_wav.compute_window_bounds(r)
        assert b - a == 32000
        assert a == (3 * r - 21) * 1280
        assert b == (3 * r + 4) * 1280
    with pytest.raises(ValueError):
        score_wav.compute_window_bounds(-1)


def test_extract_window_zero_padding_and_interior():
    rng = np.random.default_rng(7)
    audio = rng.standard_normal(50000).astype(np.float32)

    seg0 = score_wav.extract_window(audio, 0)
    w0, w1 = score_wav.compute_window_bounds(0)
    assert len(seg0) == 32000 and seg0.dtype == np.float32
    assert np.all(seg0[: -w0] == 0.0)
    np.testing.assert_array_equal(seg0[-w0:], audio[:w1])

    for r in range(0, 30):
        a, b = score_wav.compute_window_bounds(r)
        if a >= 0 and b <= len(audio):
            seg = score_wav.extract_window(audio, r)
            np.testing.assert_array_equal(seg, audio[a:b])
            break
    else:
        pytest.fail("No interior row found in test audio")

    # Tail zero padding: last row extends past end of audio
    r_last = score_wav.n_rows_for(len(audio)) - 1
    a, b = score_wav.compute_window_bounds(r_last)
    assert b > len(audio)
    seg_last = score_wav.extract_window(audio, r_last)
    overlap = len(audio) - max(0, a)
    if a < 0:
        assert np.all(seg_last[: -a] == 0.0)
    assert np.all(seg_last[max(0, a) - a + overlap:] == 0.0)
    np.testing.assert_array_equal(seg_last[max(0, a) - a:max(0, a) - a + overlap], audio[max(0, a):])


def test_row_counts_consistent_across_modules():
    assert score_wav.n_ticks_for(0) == 0
    assert score_wav.n_rows_for(0) == 0
    assert score_wav.n_rows_for(1) == 1
    assert score_wav.n_rows_for(1280) == 1
    assert score_wav.n_rows_for(1281) == 1
    assert score_wav.n_rows_for(3840) == 1
    assert score_wav.n_rows_for(3841) == 2
    rng = np.random.default_rng(11)
    for n in rng.integers(0, 2000000, size=300):
        assert score_wav.n_rows_for(int(n)) == win_stream_eval_lib.n_rows_for_audio(int(n))


def test_stack_offsets_clipping_and_cross_module_parity():
    B = np.arange(5 * 4, dtype=np.float32).reshape(5, 4)
    offs = [-4, -3, -2, -1, 0, 1, 2]
    X = score_wav.stack_offsets(B, offs)
    assert X.shape == (5, 28)
    # Row 0: clipped indices [0, 0, 0, 0, 0, 1, 2]
    np.testing.assert_array_equal(X[0].reshape(7, 4)[:, 0], np.array([0, 0, 0, 0, 0, 1, 2]) * 4.0)
    # Row 4: clipped indices [0, 1, 2, 3, 4, 4, 4]
    np.testing.assert_array_equal(X[4].reshape(7, 4)[:, 0], np.array([0, 1, 2, 3, 4, 4, 4]) * 4.0)

    import whisper_win_kws

    np.testing.assert_array_equal(X, whisper_win_kws.window_features(B, np.array(offs)))
    np.testing.assert_array_equal(X, win_stream_eval_lib.window_features_np(B, np.array(offs)))

    empty = score_wav.stack_offsets(np.zeros((0, 1280), dtype=np.float32), offs)
    assert empty.shape == (0, 7 * 1280) and empty.dtype == np.float32


def test_iter_aligned_batches_shapes_and_tail_repetition():
    for bs in (1, 4, 8):
        for n_rows in (0, 1, 3, 7, 8, 9, 15, 16, 17, 65):
            batches = list(score_wav.iter_aligned_batches(n_rows, bs))
            if n_rows == 0:
                assert batches == []
                continue
            total_real = 0
            for indices, n_real in batches:
                assert len(indices) == bs
                assert 1 <= n_real <= bs
                expected_real = list(range(n_real)) if total_real == 0 else list(range(total_real, total_real + n_real))
                assert indices[:n_real] == expected_real
                if n_real < bs:
                    assert indices[n_real:] == [n_rows - 1] * (bs - n_real)
                total_real += n_real
            assert total_real == n_rows
    with pytest.raises(ValueError):
        list(score_wav.iter_aligned_batches(5, 0))


def test_score_audio_batched_parity_with_fake_models():
    rng = np.random.default_rng(123)
    # ~17.3 s audio -> 72 rows (9 complete groups of 8, no tail) and also test tail explicitly below
    for n_samples in (0, 5000, 16000 * 10 + 12345, 16000 * 17 + 777):
        audio = rng.standard_normal(n_samples).astype(np.float32) * 0.2
        seen_batch_sizes: list[int] = []
        encode_calls: list[np.ndarray] = []

        def mel_fn(seg: np.ndarray) -> np.ndarray:
            # Deterministic log-mel stand-in depending only on window content (shape (4,)).
            return np.array([seg.mean(), seg.std(), seg[10000], seg[20000]], dtype=np.float32)

        def encode_mel_fn(mels: np.ndarray) -> np.ndarray:
            b = mels.shape[0]
            seen_batch_sizes.append(b)
            # Simulate batch-sensitive GEMM via a constant shift that depends on batch size b.
            base = mels.mean(axis=1, keepdims=True)  # (b, 1)
            out = np.tile(base, (1, dim)).astype(np.float32)  # (b, 1280)
            out += np.float32(0.1 * b)
            encode_calls.append(mels.copy())
            return out

        dim = 1280
        offs = [-4, -3, -2, -1, 0, 1, 2]
        dim = 1280
        w = rng.standard_normal(len(offs) * dim).astype(np.float32) * 0.01
        sess = FakeLinearSession(w, -1.5, return_col_vector=True)

        scores, summary = score_wav.score_audio(
            audio, mel_fn, encode_mel_fn, sess,
            threshold=10.0, offs=offs, encode_bs=8, cooldown=9, dim=dim,
        )
        n_rows = score_wav.n_rows_for(n_samples)
        assert len(scores) == n_rows
        assert summary["n_rows"] == n_rows
        # Every encoder batch had exact batch shape 8 (including final tail padded to 8)
        assert set(seen_batch_sizes).issubset({8})

        # Reference B computed via explicit per-8-group loop of real rows (no tail rows in real reference)
        B_ref = np.zeros((n_rows, dim), dtype=np.float32)
        for start in range(0, n_rows, 8):
            end = min(start + 8, n_rows)
            # Re-encode real windows at batch size 8 by padding and discarding (same operation)
            rows_idx = list(range(start, end))
            if len(rows_idx) < 8:
                rows_idx += [end - 1] * (8 - len(rows_idx))
            mels_batch = np.stack([mel_fn(score_wav.extract_window(audio, i)) for i in rows_idx], axis=0)
            bvecs = encode_mel_fn(mels_batch)
            B_ref[start:end] = bvecs[: end - start]
        X_ref = score_wav.stack_offsets(B_ref, offs)
        expected_scores = (X_ref @ w + np.float32(-1.5)).astype(np.float32)
        np.testing.assert_allclose(scores, expected_scores, rtol=1e-5, atol=1e-5)
        assert isinstance(summary["n_events"], int)
        assert summary["n_events"] == len(summary["events"])
        for ev in summary["events"]:
            assert ev["score"] >= 10.0


def test_event_indices_count_times_cooldown_semantics():
    assert score_wav.event_indices(np.array([]), 5.0) == []
    assert score_wav.event_count(np.array([1.0, 2.0]), 5.0) == 0
    assert score_wav.event_times(np.array([1.0, 2.0]), 5.0) == []
    with pytest.raises(ValueError):
        score_wav.event_indices(np.array([10.0]), 5.0, cooldown=0)

    # Threshold equality >= and exact cooldown gap boundary:
    # rows 0, 8 (gap 8 < 9 -> suppressed), 9 (gap 9 >= 9 -> event), 18 (gap 9 -> event)
    sc = np.zeros(20, dtype=np.float32)
    for r in (0, 8, 9, 18):
        sc[r] = 12.5  # exact equality with threshold
    assert score_wav.event_indices(sc, 12.5, cooldown=9) == [0, 9, 18]
    assert score_wav.event_count(sc, 12.5, cooldown=9) == 3

    # Non-chain last-COUNTED event semantics: [0, 5, 10] with cooldown 9 -> [0, 10] (row 5 does NOT reset lockout)
    sc2 = np.zeros(12, dtype=np.float32)
    sc2[[0, 5, 10]] = 20.0
    assert score_wav.event_indices(sc2, 10.0, cooldown=9) == [0, 10]
    assert score_wav.event_times(sc2, 10.0, cooldown=9) == [0.08, 2.48]

    # cooldown=1 -> every above-threshold row is an event
    assert score_wav.event_indices(sc2, 10.0, cooldown=1) == [0, 5, 10]


def test_read_wav_strict_validation(tmp_path):
    rng = np.random.default_rng(0)
    pcm = rng.integers(-30000, 30000, size=16000, dtype=np.int32).astype("<i2")
    good = make_wav(tmp_path / "good.wav", pcm)
    audio = score_wav.read_wav_mono_16k(good)
    np.testing.assert_array_equal(audio, pcm.astype(np.float32) / 32768.0)

    stereo = make_wav(tmp_path / "stereo.wav", np.zeros(3200, dtype="<i2"), channels=2)
    wrong_rate = make_wav(tmp_path / "44k.wav", np.zeros(1600, dtype="<i2"), rate=44100)
    wrong_bits = make_wav(tmp_path / "8bit.wav", np.zeros(1600, dtype="<i2"), width=1)
    not_wav = tmp_path / "not_wav.wav"
    not_wav.write_bytes(b"this is not a riff wave file")

    for bad in (stereo, wrong_rate, wrong_bits, not_wav, tmp_path / "missing.wav"):
        with pytest.raises(ValueError) as exc_info:
            score_wav.read_wav_mono_16k(bad)
        assert "ffmpeg" in str(exc_info.value) or "not found" in str(exc_info.value)


def test_cli_rejects_bad_wav_before_heavy_imports(tmp_path):
    bad_wav = make_wav(tmp_path / "stereo.wav", np.zeros(3200, dtype="<i2"), channels=2)
    dummy_onnx = tmp_path / "dummy.onnx"
    dummy_onnx.write_bytes(b"not really onnx")

    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); import score_wav; "
        "rc = score_wav.main(['--wav', sys.argv[2], '--onnx', sys.argv[3]])"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-c", code, str(KWS_DIR), str(bad_wav), str(dummy_onnx)],
        capture_output=True, text=True,
    )
    assert proc.returncode == 2, proc.stderr
    assert "Expected 16 kHz mono" in proc.stderr
    assert "ffmpeg" in proc.stderr
    assert "ModuleNotFoundError" not in proc.stderr


def test_module_imports_do_not_import_heavy_deps():
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "import score_wav, whisper_win_kws, win_stream_eval_lib, holdout, build_streams, export_win_onnx, verify_model, calibrate_threshold; "
        "heavy = [m for m in ('torch', 'faster_whisper', 'onnxruntime') if m in sys.modules]; "
        "assert not heavy, f'Heavy modules imported on module import: {heavy}'"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-c", code, str(KWS_DIR)],
        capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr


def test_parse_offs_variants():
    assert score_wav.parse_offs(["-4", "-3", "0,1,2"]) == [-4, -3, 0, 1, 2]
    assert score_wav.parse_offs(["-4,-3,-2,-1,0,1,2"]) == [-4, -3, -2, -1, 0, 1, 2]
    with pytest.raises(ValueError):
        score_wav.parse_offs([""])
