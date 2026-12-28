#!/usr/bin/env python3
"""Verify streaming `WhisperWinKwsWake.feed()` == offline `B` window features + ONNX.

Checks two properties on an arbitrary 16 kHz mono PCM16 WAV file (>= 10 s recommended):
  1. Chunking invariance: feeding random irregular PCM byte lengths (with optional
     `reset()` cooldown-only calls) produces the exact same sequence of ONNX input
     vectors as feeding fixed 80 ms ticks. Aligned `encode_bs=8` groups should match
     with max abs diff `0.0` on CUDA int8.
  2. Online vs offline feature parity: online-encoded rows strictly inside complete
     window coverage (no end-of-file zero padding, `B` indices computed in full aligned
     groups of `encode_bs`) match offline `win_stream_eval_lib.encode_b_matrix` +
     `window_features_np` with max abs diff `0.0` (asserted `< --tolerance`, default 1e-4).

Run AFTER `encode`/`fit` and BEFORE frozen/holdout evaluation.
Requires `faster_whisper`, `onnxruntime`, `numpy` (no `torch` needed).
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
import time
import wave

import numpy as np

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from win_stream_eval_lib import encode_b_matrix, window_features_np  # noqa: E402


class RecordingSess:
    """Wrap an onnxruntime session to record every input feature matrix."""

    def __init__(self, real_sess):
        self.real = real_sess
        self.rows: list[np.ndarray] = []

    def get_inputs(self):
        return self.real.get_inputs()

    def run(self, out_names, feed):
        for v in feed.values():
            self.rows.append(np.array(v, dtype=np.float32, copy=True))
        return self.real.run(out_names, feed)


def read_wav_raw_16k(path: Path) -> tuple[bytes, np.ndarray]:
    with wave.open(str(path), "rb") as wf:
        if wf.getnchannels() != 1 or wf.getframerate() != 16000 or wf.getsampwidth() != 2:
            raise SystemExit(f"Expected 16 kHz mono 16-bit PCM WAV, got {wf.getnchannels()}ch {wf.getframerate()}Hz {wf.getsampwidth()*8}bit: {path}")
        raw = wf.readframes(wf.getnframes())
    pcm_i16 = np.frombuffer(raw, dtype="<i2")
    audio_f32 = (pcm_i16.astype(np.float32) / 32768.0).copy()
    return raw, audio_f32


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--onnx", type=Path, required=True, help="Path to raw-logit ONNX model")
    ap.add_argument("--wav", type=Path, required=True, help="Test 16 kHz mono PCM16 WAV (use non-holdout test audio)")
    ap.add_argument("--threshold", type=float, default=1e9, help="Threshold passed to detector (irrelevant for feature parity; default: 1e9 so no cooldown resets fire)")
    ap.add_argument("--whisper-model", default="mobiuslabsgmbh/faster-whisper-large-v3-turbo", help="HF repo id or local path (default: %(default)s)")
    ap.add_argument("--offs", type=int, nargs="+", default=[-4, -3, -2, -1, 0, 1, 2], help="Temporal offsets (default: %(default)s)")
    ap.add_argument("--encode-bs", type=int, default=8, help="Online encode_bs (default: 8 — must be 8 for production parity)")
    ap.add_argument("--server-dir", type=Path, default=Path(__file__).resolve().parents[1] / "server", help="Directory containing server whisper_win_kws_wake.py")
    ap.add_argument("--device", default="cuda")
    ap.add_argument("--compute-type", default="int8")
    ap.add_argument("--seed", type=int, default=12345)
    ap.add_argument("--no-reset-test", action="store_true", help="Skip occasional reset() calls during random-chunk pass")
    ap.add_argument("--tolerance", type=float, default=1e-4, help="Max allowed abs diff (expected 0.0 on CUDA int8 aligned groups; default: 1e-4)")
    args = ap.parse_args(argv)

    if not (args.server_dir / "whisper_win_kws_wake.py").is_file():
        raise SystemExit(f"Server streaming module not found: {args.server_dir / 'whisper_win_kws_wake.py'} (pass --server-dir)")
    sys.path.insert(0, str(args.server_dir.resolve()))
    from whisper_win_kws_wake import WhisperWinKwsWake

    pcm_all, audio_f32 = read_wav_raw_16k(args.wav)
    offs_t = tuple(int(x) for x in args.offs)

    t0 = time.time()
    det = WhisperWinKwsWake(
        args.onnx, threshold=args.threshold, whisper_model_path=args.whisper_model,
        device=args.device, compute_type=args.compute_type, offs=offs_t,
        encode_bs=args.encode_bs, async_feed=False,
    )
    rec = RecordingSess(det.sess)
    det.sess = rec  # type: ignore[assignment]

    rng = np.random.default_rng(args.seed)
    pos = 0
    hits_all = []
    while pos < len(pcm_all):
        n = int(rng.integers(256, 6400)) & ~1
        chunk = pcm_all[pos:pos + n]
        if not chunk:
            break
        pos += len(chunk)
        hits_all.extend(det.feed(chunk))
        if not args.no_reset_test and det._next_r == 50:
            det.reset()

    # Second instance fed fixed 80 ms ticks (2560 bytes).
    det2 = WhisperWinKwsWake(
        args.onnx, threshold=args.threshold, whisper_model_path=args.whisper_model,
        device=args.device, compute_type=args.compute_type, offs=offs_t,
        encode_bs=args.encode_bs, async_feed=False,
    )
    rec2 = RecordingSess(det2.sess)
    det2.sess = rec2  # type: ignore[assignment]
    pos = 0
    while pos < len(pcm_all):
        chunk = pcm_all[pos:pos + 2560]
        if not chunk:
            break
        pos += len(chunk)
        det2.feed(chunk)

    X_online = np.concatenate(rec.rows, axis=0) if rec.rows else np.zeros((0, len(offs_t) * 1280), dtype=np.float32)
    X_fixed = np.concatenate(rec2.rows, axis=0) if rec2.rows else np.zeros_like(X_online)

    diff_chunk = float(np.max(np.abs(X_online - X_fixed))) if X_online.shape == X_fixed.shape and X_online.size else (0.0 if X_online.shape == X_fixed.shape else -1.0)
    wall = time.time() - t0
    print(
        f"Chunk parity: rows irregular={len(X_online)} fixed80ms={len(X_fixed)}, max input diff={diff_chunk:.3e}, "
        f"wall={wall:.1f}s for {len(pcm_all)/32000.0:.1f}s audio, events(high T)={len(hits_all)}",
        flush=True,
    )

    # Offline reference using shared B matrices encoded in bs=encode_bs groups on the same audio.
    from faster_whisper.transcribe import get_ctranslate2_storage

    B_off = encode_b_matrix(audio_f32, det._model, det._fe, get_ctranslate2_storage, bs=args.encode_bs, workers=4)
    X_off = window_features_np(B_off, np.array(offs_t, dtype=int))

    n_samples = len(audio_f32)
    # Largest B index k whose window end (3*k + 4)*1280 is fully inside audio:
    max_k_full = (n_samples // 1280 - 4) // 3 if n_samples // 1280 >= 4 else -1
    max_r_full = max_k_full - max(offs_t)
    n_cmp = max(0, min(max_r_full + 1, len(X_off), len(X_online)))
    if n_cmp > 0:
        d_off = float(np.max(np.abs(X_online[:n_cmp] - X_off[:n_cmp])))
    else:
        d_off = float("nan")
    print(f"Online vs offline feature parity on first {n_cmp} fully covered rows: max abs diff = {d_off:.3e}", flush=True)

    ok1 = X_online.shape == X_fixed.shape and diff_chunk >= 0.0 and diff_chunk < args.tolerance
    ok2 = n_cmp > 0 and d_off == d_off and d_off < args.tolerance
    if not (ok1 and ok2):
        print(f"STREAMING PARITY FAILED (ok_chunk={ok1}, ok_offline={ok2})", file=sys.stderr)
        return 1
    print("STREAMING PARITY PASSED (complete aligned groups match; expected diff 0.0 on CUDA int8 encode_bs=8)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
