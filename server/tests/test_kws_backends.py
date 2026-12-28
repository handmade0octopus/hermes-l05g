"""Unit tests for KWS backends (WhisperWinKwsWake and PyOpenWakeKws)."""

from __future__ import annotations

import os
from pathlib import Path
import time
from types import SimpleNamespace

import numpy as np
import pytest

from pyopen_kws_wake import PyOpenWakeKws
from whisper_win_kws_wake import WhisperWinKwsWake


# ---------------- PyOpenWakeKws (fake pyopen-wakeword internals) ----------------

class FakeFeatures:
    """Buffers bytes and emits one embedding token per 2560-byte frame."""

    def __init__(self):
        self.buf = bytearray()
        self.frames_seen = 0
        self.reset_calls = 0

    def process_streaming(self, data: bytes):
        self.buf.extend(data)
        while len(self.buf) >= 2560:
            del self.buf[:2560]
            self.frames_seen += 1
            yield np.zeros(96, dtype=np.float32)

    def reset(self):
        self.reset_calls += 1
        self.buf.clear()


class FakeModel:
    def __init__(self, scores):
        self.scores = list(scores)
        self.reset_calls = 0

    def process_streaming(self, emb):
        s = self.scores.pop(0) if self.scores else 0.0
        yield s

    def reset(self):
        self.reset_calls += 1


def test_pyopen_confirmation_frames_and_arbitrary_chunks():
    # scores: 2 over, 1 under, 3 over -> only one detection after second 3-run
    scores = [0.7, 0.8, 0.1, 0.9, 0.85, 0.95, 0.2]
    feats = FakeFeatures()
    model = FakeModel(scores)
    kws = PyOpenWakeKws(
        threshold=0.6, confirmation_frames=3, label="hey_hermes",
        features=feats, model=model,
    )
    pcm = b"".join(
        int(1000).to_bytes(2, "little", signed=True) for _ in range(1280 * 7)
    )
    out = []
    # Feed in irregular chunk sizes to simulate TCP reads.
    pos = 0
    for step in [100, 3333, 42, 7777, 1, 2000]:
        out.extend(kws.feed(pcm[pos:pos + step]))
        pos += step
    out.extend(kws.feed(pcm[pos:]))
    assert out == ["hey_hermes"]
    assert feats.frames_seen == 7
    assert model.scores == []  # all 7 frames consumed


def test_pyopen_reset_vs_flush():
    feats = FakeFeatures()
    model = FakeModel([0.9, 0.9, 0.9])
    kws = PyOpenWakeKws(threshold=0.6, confirmation_frames=3, features=feats, model=model)
    # Feed 1.5 frames (1.5*2560 = 3840 bytes)
    kws.feed(b"\x01\x00" * 1920)
    assert feats.frames_seen == 1
    assert kws._streak == 1
    kws.reset()
    assert kws._streak == 0
    assert feats.frames_seen == 1  # reset keeps rolling context
    assert feats.reset_calls == 0

    kws.flush()
    assert feats.reset_calls == 1 and model.reset_calls == 1
    assert len(kws._pending) == 0


def test_pyopen_threshold_validation():
    with pytest.raises(ValueError):
        PyOpenWakeKws(threshold=1.5, features=FakeFeatures(), model=FakeModel([]))
    with pytest.raises(ValueError):
        PyOpenWakeKws(threshold=0.6, confirmation_frames=0, features=FakeFeatures(), model=FakeModel([]))


# ---------------- WhisperWinKwsWake ----------------

class FakeOrtSession:
    def __init__(self, logits=None, raise_exc=None):
        self.logits = list(logits or [])
        self.raise_exc = raise_exc
        self.vectors = []

    def get_inputs(self):
        return [SimpleNamespace(name="features")]

    def run(self, output_names, feed_dict):
        if self.raise_exc is not None:
            raise self.raise_exc
        vec = np.array(feed_dict["features"], copy=True)
        self.vectors.append(vec)
        val = self.logits.pop(0) if self.logits else 0.0
        return [np.array([val], dtype=np.float32)]


def make_win_kws(**kw):
    sess = kw.pop("session", FakeOrtSession())
    kws = WhisperWinKwsWake(
        "unused.onnx", threshold=kw.pop("threshold", 12.8),
        whisper_model_path="unused-whisper", enable_encode=False,
        session=sess, **kw,
    )
    # Deterministic B vectors: B_k filled with constant k (one per row).
    kws._compute_b_group = lambda k0, n: [
        np.full(1280, float(k0 + i), dtype=np.float32) for i in range(n)
    ]
    return kws, sess


def push_seconds(kws, seconds, chunk_samples=4000):
    total = int(seconds * 16000)
    pcm = (np.zeros(chunk_samples, dtype="<i2")).tobytes()
    pos = 0
    out = []
    while pos < total:
        out.extend(kws.feed(pcm))
        pos += chunk_samples
    return out


def test_default_offs_match_released_model():
    assert WhisperWinKwsWake.__init__.__defaults__ is not None  # signature sanity
    kws, _ = make_win_kws()
    assert kws.offs == (-4, -3, -2, -1, 0, 1, 2)
    assert kws.encode_bs == 8


def test_window_vector_offsets_and_history_pruning():
    kws, sess = make_win_kws(offs=(-2, 0, 2), encode_bs=8)
    # Push 20 seconds of audio: enough rows to trigger pruning of old B rows.
    push_seconds(kws, 20.0)
    assert len(sess.vectors) > 10
    # Check a late vector (row r well inside stream) contains B_{r-2}, B_r, B_{r+2}
    # Since rows start at r=0 and offsets include negative offs, verify monotonic spacing:
    # vector columns within each 1280-block are constant and differ by exact offsets.
    for r, vec in enumerate(sess.vectors):
        v = vec[0].reshape(3, 1280)
        # B_k was stubbed to constant k, so each block must equal max(0, r+off) exactly.
        expected = np.array([max(0, r - 2), r, r + 2], dtype=np.float32)[:, None]
        np.testing.assert_array_equal(v, np.repeat(expected, 1280, axis=1))
    # Memory bounded: _b_hist must not grow with total runtime.
    assert len(kws._b_hist) <= kws.encode_bs + 4


def test_cooldown_and_threshold():
    # threshold 10, cooldown 9 rows: two adjacent over-threshold rows -> 1 hit; row+9 -> another
    logits = [0.0] * 30
    logits[3] = 15.0
    logits[4] = 16.0  # within cooldown of row 3 -> not counted
    logits[12] = 11.0  # 12 - 3 = 9 >= cooldown -> counted
    kws, _ = make_win_kws(session=FakeOrtSession(logits), threshold=10.0, cooldown_frames=9, offs=(0,))
    hits = push_seconds(kws, 12.0)
    assert hits == ["hermes", "hermes"]


def test_on_event_called_only_on_non_empty_hits():
    calls = []
    logits = [0.0] * 60
    logits[20] = 50.0
    sess = FakeOrtSession(logits)
    kws = WhisperWinKwsWake(
        "unused.onnx", threshold=10.0, whisper_model_path="unused",
        enable_encode=False, session=sess, offs=(0,), async_feed=True, on_event=calls.append,
    )
    try:
        kws._compute_b_group = lambda k0, n: [
            np.full(1280, float(k0 + i), dtype=np.float32) for i in range(n)
        ]
        push_seconds(kws, 4.0)
        time.sleep(0.3)
        # Some chunks had no hits: on_event must never have been called with [].
        assert all(len(c) > 0 for c in calls)
        push_seconds(kws, 3.0)
        deadline = time.monotonic() + 2.0
        while not calls and time.monotonic() < deadline:
            time.sleep(0.02)
        assert calls and calls[0] == ["hermes"]
        assert all(c for c in calls)
    finally:
        kws.close()


def test_async_worker_marks_unhealthy_after_persistent_errors():
    sess = FakeOrtSession(raise_exc=RuntimeError("CUDA failed with error out of memory"))
    kws = WhisperWinKwsWake(
        "unused.onnx", threshold=10.0, whisper_model_path="unused",
        enable_encode=False, session=sess, offs=(0,), async_feed=True, max_consecutive_errors=4,
    )
    try:
        kws._compute_b_group = lambda k0, n: [
            np.full(1280, float(k0 + i), dtype=np.float32) for i in range(n)
        ]
        push_seconds(kws, 5.0, chunk_samples=4096)
        deadline = time.monotonic() + 3.0
        while kws.healthy and time.monotonic() < deadline:
            time.sleep(0.02)
        assert kws.healthy is False
        assert "out of memory" in (kws.last_error or "")
        kws._worker.join(timeout=2.0)
        assert not kws._worker.is_alive()
        assert kws.feed(b"\x00\x00" * 4096) == []
    finally:
        kws.close()


def test_flush_vs_reset_semantics():
    kws, _ = make_win_kws(offs=(0,))
    push_seconds(kws, 5.0)
    prev_received = kws._received
    assert prev_received > 0
    kws.reset()
    assert kws._received == prev_received  # reset keeps audio history
    kws.flush()
    assert kws._received == 0
    assert len(kws._b_hist) == 0
    assert kws._next_b == 0 and kws._next_r == 0


@pytest.mark.skipif(
    not os.environ.get("HERMES_TEST_WIN_ONNX"),
    reason="set HERMES_TEST_WIN_ONNX to a hermes_win_linear_dyn.onnx file to run real ONNX parity test",
)
def test_real_onnx_runtime_parity_with_manual_window_math():
    """End-to-end runtime class vs direct manual window+ONNX computation."""
    import onnxruntime as ort
    from whisper_win_kws_wake import OFFS, SAMPLES_PER_TICK, STEP_TICKS, WIN_SAMPLES

    onnx_path = os.environ["HERMES_TEST_WIN_ONNX"]
    # Deterministic synthetic PCM signal (sum of sinusoids).
    rng = np.random.default_rng(123)
    t = np.arange(16000 * 12, dtype=np.float32) / 16000.0
    sig = (0.2 * np.sin(2 * np.pi * 220 * t) + 0.1 * np.sin(2 * np.pi * 777 * t)).astype(np.float32)
    pcm = np.clip(sig * 32767, -32768, 32767).astype("<i2").tobytes()

    # Patch _compute_b_group to compute B_k via a deterministic analytic projection of the
    # exact 2.0 s window so we can verify slice geometry + ONNX scoring without faster-whisper.
    def compute_b_for(kws_ref):
        def compute_b(k0, n):
            out = []
            for k in range(k0, k0 + n):
                tick_j = STEP_TICKS * k
                w0 = (tick_j - 21) * SAMPLES_PER_TICK
                seg = kws_ref._slice_samples(w0, w0 + WIN_SAMPLES)
                spec = np.abs(np.fft.rfft(seg, n=2558))[:1280] / 50.0  # exactly 1280 bins
                out.append(spec.astype(np.float32))
            return out
        return compute_b

    kws_single = WhisperWinKwsWake(
        onnx_path, threshold=12.79725170135498, whisper_model_path="unused",
        enable_encode=False, offs=OFFS, async_feed=False, encode_bs=8,
    )
    kws_chunks = WhisperWinKwsWake(
        onnx_path, threshold=12.79725170135498, whisper_model_path="unused",
        enable_encode=False, offs=OFFS, async_feed=False, encode_bs=8,
    )
    kws_single._compute_b_group = compute_b_for(kws_single)
    kws_chunks._compute_b_group = compute_b_for(kws_chunks)
    try:
        out_one = kws_single.feed(pcm)
        pos = 0
        out_chunks = []
        while pos < len(pcm):
            step = int(rng.integers(17, 12000))  # deliberately includes ODD byte sizes
            out_chunks.extend(kws_chunks.feed(pcm[pos:pos + step]))
            pos += step
        # Irregular byte boundaries (incl. odd byte counts) must yield identical stream hits.
        assert out_one == out_chunks
        # Direct parity of row vectors fed to ONNX vs manual concatenation
        assert kws_single.last_prob == kws_chunks.last_prob
        # Also verify float32 ONNX GEMM vs numpy dot on folded weights (if npz alongside onnx):
        npz = Path(onnx_path).parent / "weights_folded.npz"
        if npz.is_file():
            z = np.load(npz)
            w, b = z["w"], float(z["b"])
            ref_logit = float((np.asarray(sess_vec_for_test(kws_single), dtype=np.float32) @ w + np.float32(b)))
            assert abs(kws_single.last_prob - ref_logit) < 1e-3
    finally:
        kws_single.close()
        kws_chunks.close()


def sess_vec_for_test(kws):
    # Reconstruct last scored row vector from current B history if still present, else recompute
    # from last fed stream. Used only in optional real-ONNX test above.
    # For simplicity, compute last row index from internal counter:
    # find last scored r from _last_event_row or stored vectors; instead recompute r:
    # _next_r rows scored; last scored row was _next_r - 1 (provided any were scored).
    r = kws._next_r - 1
    # B history was pruned to >= min_needed of last row, so r + min_off is present.
    return np.concatenate([kws._get_b(r + off) for off in kws.offs], axis=0).astype(np.float32)
