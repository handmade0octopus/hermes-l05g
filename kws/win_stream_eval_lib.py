#!/usr/bin/env python3
"""Shared streaming feature encoding and ONNX scoring helpers for WhisperWinKws.

Requires only `numpy` at import time (`faster_whisper` is imported lazily inside
`decode_mono16k`, and `onnxruntime` sessions are passed in by the caller).

Feature geometry (must match `whisper_win_kws.py` and server `whisper_win_kws_wake.py`):
  - 16 kHz mono float32 audio (`int16 / 32768.0`), 80 ms ticks = 1280 samples;
  - row step = 3 ticks = 0.24 s;
  - row `s` uses tick `j = 3*s` and 2.0 s window `[(j - 21)*1280, (j + 4)*1280)` with
    zero-padding outside the provided audio array;
  - log-mel via `model.feature_extractor(seg, padding=0)` -> `(128, 200)`;
  - CTranslate2 encoder output `(batch, 100, 1280)` -> `B_s = mean(out[84:88], axis=0)`.

Batch parity note:
  Complete groups of `bs=8` starting at multiples of 8 match production `encode_bs=8`
  bit-for-bit on CUDA int8. Like the original offline encoder, `encode_b_matrix`
  runs a final partial group with its actual row count (`len(chunk_s) < bs`).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import numpy as np

SR = 16000
SAMPLES_PER_TICK = 1280
STEP_TICKS = 3
WIN_SAMPLES = 25 * SAMPLES_PER_TICK  # 32000 samples = 2.0 s
FEAT_TICK_OFF = 21
FEAT_F0, FEAT_F1 = 4 * FEAT_TICK_OFF, 4 * (FEAT_TICK_OFF + 1)  # 84, 88
DIM = 1280
STEP_S = STEP_TICKS * SAMPLES_PER_TICK / SR  # 0.24 s


def n_rows_for_audio(n_samples: int) -> int:
    """Number of probe rows for an audio length in samples (80 ms ticks, 3-tick step)."""
    n_ticks = (n_samples + SAMPLES_PER_TICK - 1) // SAMPLES_PER_TICK
    return (n_ticks + STEP_TICKS - 1) // STEP_TICKS


def compute_b_matrix(
    audio_f32: np.ndarray,
    model,
    fe,
    ct2_storage,
    bs: int = 8,
    workers: int = 4,
) -> np.ndarray:
    """Encode 2.0 s sliding windows into `(n_rows, 1280)` float32 `B` vectors."""
    audio_f32 = np.asarray(audio_f32, dtype=np.float32)
    n_rows = n_rows_for_audio(len(audio_f32))
    B = np.empty((n_rows, DIM), dtype=np.float32)
    if n_rows == 0:
        return B

    def seg_mel(s: int) -> np.ndarray:
        tick_j = STEP_TICKS * s
        w0 = (tick_j - FEAT_TICK_OFF) * SAMPLES_PER_TICK
        seg = np.zeros(WIN_SAMPLES, dtype=np.float32)
        a0, a1 = max(0, w0), min(len(audio_f32), w0 + WIN_SAMPLES)
        if a1 > a0:
            seg[a0 - w0:a1 - w0] = audio_f32[a0:a1]
        return fe(seg, padding=0)

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for p0 in range(0, n_rows, bs):
            chunk_s = list(range(p0, min(n_rows, p0 + bs)))
            mels = list(pool.map(seg_mel, chunk_s))
            mel_batch = np.stack(mels, axis=0).astype(np.float32)
            enc = np.asarray(model.model.encode(ct2_storage(mel_batch), to_cpu=True))
            B[p0:p0 + len(chunk_s)] = enc[:, FEAT_F0:FEAT_F1, :].mean(axis=1)
    return B


# Backwards-friendly alias matching the original helper name.
encode_b_matrix = compute_b_matrix


def window_features_np(B: np.ndarray, offs: np.ndarray) -> np.ndarray:
    """Stack `B` vectors at clipped offsets `offs` into `(len(B), len(offs)*dim)` rows."""
    B = np.asarray(B, dtype=np.float32)
    offs = np.asarray(offs, dtype=np.int64)
    if len(B) == 0:
        return np.zeros((0, offs.size * B.shape[1]), dtype=np.float32)
    jgrid = np.clip(np.arange(len(B))[:, None] + offs[None, :], 0, len(B) - 1)
    return B[jgrid].reshape(len(B), -1).astype(np.float32, copy=False)


def onnx_score(sess, X: np.ndarray, bs: int = 1024) -> np.ndarray:
    """Run an ONNX session over feature rows and return `(n,)` float32 outputs."""
    X = np.asarray(X, dtype=np.float32)
    if len(X) == 0:
        return np.empty(0, dtype=np.float32)
    name = sess.get_inputs()[0].name
    out = np.empty(len(X), dtype=np.float32)
    for i in range(0, len(X), bs):
        out[i:i + bs] = sess.run(None, {name: X[i:i + bs].astype(np.float32)})[0].reshape(-1)
    return out


def event_count(sc: np.ndarray, T: float, cooldown: int = 9) -> int:
    """Count events where `sc >= T` with `i - last_counted_event >= cooldown` (in rows)."""
    ix = np.flatnonzero(np.asarray(sc) >= T)
    if len(ix) == 0:
        return 0
    k = 1
    last = int(ix[0])
    for i in ix[1:]:
        i = int(i)
        if i - last >= cooldown:
            k += 1
            last = i
    return k


def decode_mono16k(path: str) -> np.ndarray:
    """Decode an audio file to 16 kHz mono float32.

    WAV PCM files (`.wav` with uncompressed integer PCM) are read directly with the
    standard library `wave` module and numpy (so WAV decoding never depends on PyAV
    and 16 kHz mono S16 files convert exactly as `int16 / 32768.0` with no resampling).
    Non-WAV or non-PCM files fall back to `faster_whisper.audio.decode_audio` (PyAV).

    Compatibility note: on `faster-whisper==1.2.1` with PyAV `19.1.0`, `faster_whisper`'s
    `decode_audio` fails internally because PyAV 19 removed `metadata_errors` from
    `av.open()`. Reading WAVs via `wave` avoids that completely. For non-WAV inputs on an
    affected PyAV version, pre-convert to WAV with `ffmpeg` (recommended for exact sample
    counts) or install a PyAV version compatible with your `faster-whisper`.
    """
    import wave

    try:
        with wave.open(str(path), "rb") as wf:
            channels = wf.getnchannels()
            sr = wf.getframerate()
            width = wf.getsampwidth()
            comptype = wf.getcomptype()
            raw = wf.readframes(wf.getnframes())
        if comptype == "NONE" and width in (1, 2, 4):
            if width == 2:
                arr = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
            elif width == 4:
                arr = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0
            else:  # 8-bit unsigned PCM
                arr = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
            if channels > 1:
                arr = arr.reshape(-1, channels).mean(axis=1)
            arr = np.ascontiguousarray(arr, dtype=np.float32)
            if sr == SR or len(arr) == 0:
                return arr
            try:
                from scipy.signal import resample_poly
                import math

                g = math.gcd(int(sr), SR)
                return resample_poly(arr, SR // g, int(sr) // g).astype(np.float32)
            except ImportError:
                n_out = int(round(len(arr) * SR / sr))
                xp = np.linspace(0.0, 1.0, len(arr))
                xo = np.linspace(0.0, 1.0, max(1, n_out))
                return np.interp(xo, xp, arr).astype(np.float32)
    except wave.Error:
        pass

    from faster_whisper.audio import decode_audio

    return np.asarray(decode_audio(path, sampling_rate=SR), dtype=np.float32)
