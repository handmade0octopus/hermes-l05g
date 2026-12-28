#!/usr/bin/env python3
"""Build leakage-guarded KWS training, calibration, and evaluation streams on user-supplied pools.

Software stages for users training on their own real and synthetic speech clips:
  - `d2` streams (`d2_train_XXX`): mixed training streams built from positive speech,
    context speech, near-miss and other negative clips over ambient beds; default
    counts allow disjoint fit and internal-validation (`iv_keys`) stream slices.
  - `legacy` streams (`train_XX`): simpler training streams from positive and negative
    clips over quiet background beds. `cal_neg` stage separately builds `negval_bg`
    (background negative calibration bed for `calA`) and `negval_nm` (held-out
    phrase-type near-miss stress negative stream, NEVER part of `calA`).
  - `cal_fleurs` stage: `fleurs_test_cont.wav` (FLEURS test continuous negative speech
    for `calA`, Hermes-like transcripts filtered out via TSV).
  - `wilga_val` stage: `wilga_val_stream.wav` (1,000 held-out Wilga utterances placed
    over ambient bed) and `wilga_val_placements.json`.
  - `real_eval` stage: converts user-supplied real evaluation session WAVs and copies
    their human-reviewed utterance metadata JSONs for `s2_user`, `speaker_b`, `speaker_c`.

Splits and leakage rules enforced:
  - Real training clips must never appear in `--val-real-manifest` paths and never
    match locked holdout files or byte-identical copies (`--lock-file`).
  - Near-miss phrases are split by PHRASE at 85% train / 15% held-out (default split
    seed 20261227 -> 76 train phrases / 13 held-out phrases out of 89); `negval_nm`
    uses ONLY held-out phrase types and is NEVER used to choose thresholds.
  - AudioSet background clips are partitioned into disjoint slices: first 120 for
    `wilga_val` bed, next 130 for training beds, remainder for `negval_bg`. Any stems
    in `--exclude-stems-file` (e.g., frozen AudioSet IDs) are excluded everywhere.

All outputs go under `--work-dir` (default `./kws_work`) into `streams/` and `manifests/`.
Use `--stages` to build only the stages for which you supply pools. Never calls `chmod`.
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import random
import re
import sys
from typing import Sequence
import wave

import numpy as np

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from generate_wilga_clips import NEAR_MISS_PHRASES  # noqa: E402 (pure constant import; wilga imported only in main of that script)

SR = 16000
STEP_S = 0.08
SUSPECT = re.compile(r"herm|ermes|ermez|termes|hermas|hermesz", re.IGNORECASE)
VALID_STAGES = ("d2", "legacy", "cal_neg", "cal_fleurs", "wilga_val", "real_eval")


# --------------------------------------------------------------------------- #
# Audio I/O helpers (stdlib wave + numpy; scipy resample_poly used if available) #
# --------------------------------------------------------------------------- #

def resample_to_16k(y: np.ndarray, src_sr: int) -> np.ndarray:
    y = np.asarray(y, dtype=np.float32)
    if src_sr == SR or len(y) == 0:
        return y
    try:
        from scipy.signal import resample_poly

        g = int(math.gcd(int(src_sr), SR))
        return resample_poly(y, SR // g, int(src_sr) // g).astype(np.float32)
    except ImportError:
        n_out = int(round(len(y) * SR / src_sr))
        xp = np.linspace(0.0, 1.0, len(y))
        xo = np.linspace(0.0, 1.0, n_out)
        return np.interp(xo, xp, y).astype(np.float32)


def read_mono_16k(path: str | Path) -> np.ndarray:
    """Read mono (or downmixed) audio to 16 kHz float32. Uses soundfile if present, else stdlib wave."""
    path = str(path)
    try:
        import soundfile as sf

        y, sr = sf.read(path, dtype="float32")
        if y.ndim > 1:
            y = y.mean(axis=1)
        return resample_to_16k(y, sr).astype(np.float32)
    except ImportError:
        with wave.open(path, "rb") as w:
            channels = w.getnchannels()
            sr = w.getframerate()
            width = w.getsampwidth()
            raw = w.readframes(w.getnframes())
        if width == 2:
            arr = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
        elif width == 4:
            arr = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0
        else:
            raise ValueError(f"Unsupported WAV sample width {width} for {path} (install soundfile for broader format support)")
        if channels > 1:
            arr = arr.reshape(-1, channels).mean(axis=1)
        return resample_to_16k(arr, sr).astype(np.float32)


def write_wav_i16(path: Path, y: np.ndarray) -> None:
    """Write 16 kHz mono PCM16 WAV atomically via temp file (never calls chmod)."""
    import os
    import tempfile

    y = np.asarray(y, dtype=np.float32)
    pcm = np.clip(np.rint(np.clip(y, -1.0, 1.0) * 32767.0), -32768, 32767).astype("<i2")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".wav", dir=str(path.parent))
    os.close(fd)
    try:
        with wave.open(tmp, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(SR)
            w.writeframes(pcm.tobytes())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def active_bounds(y: np.ndarray, sr: int = SR) -> tuple[float, float]:
    """Active audio bounds based on 80 ms frame RMS > 0.2 * peak RMS, padded by 0.08 s."""
    n = len(y) // 1280
    if n == 0:
        return 0.0, len(y) / sr
    rms = np.sqrt(np.mean(y[: n * 1280].reshape(n, 1280) ** 2, axis=1))
    act = np.flatnonzero(rms > 0.2 * (rms.max() + 1e-12))
    if len(act) == 0:
        return 0.0, len(y) / sr
    a = max(0.0, act[0] * 0.08 - 0.08)
    b = min(len(y) / sr, (act[-1] + 1) * 0.08 + 0.08)
    return a, b


# --------------------------------------------------------------------------- #
# Pure-numpy DSP helpers (use scipy when installed, FFT fallback otherwise)       #
# --------------------------------------------------------------------------- #

def _fft_convolve(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    n = len(a) + len(b) - 1
    n_fft = 1 << (n - 1).bit_length()
    fa = np.fft.rfft(a, n=n_fft)
    fb = np.fft.rfft(b, n=n_fft)
    return np.fft.irfft(fa * fb, n=n_fft)[:n].astype(np.float32)


def _convolve_full(a: np.ndarray, b: np.ndarray, mode: str = "full") -> np.ndarray:
    try:
        from scipy.signal import fftconvolve

        return fftconvolve(a, b, mode=mode).astype(np.float32)
    except ImportError:
        full = _fft_convolve(a, b)
        if mode == "full":
            return full
        return full[: len(a)].astype(np.float32)


def _filter_lowpass(y: np.ndarray, cutoff_hz: float, fs: int = SR) -> np.ndarray:
    try:
        from scipy.signal import butter, sosfilt

        sos = butter(2, min(cutoff_hz, fs / 2 - 10), btype="low", fs=fs, output="sos")
        return sosfilt(sos, y).astype(np.float32)
    except ImportError:
        # Zero-phase Butterworth magnitude lowpass in frequency domain (pure numpy).
        n_fft = 1 << (len(y) - 1).bit_length()
        spec = np.fft.rfft(y, n=n_fft)
        freqs = np.fft.rfftfreq(n_fft, 1.0 / fs)
        h = 1.0 / np.sqrt(1.0 + (freqs / max(cutoff_hz, 1.0)) ** 4)
        return np.fft.irfft(spec * h, n=n_fft)[: len(y)].astype(np.float32)


def _filter_highpass(y: np.ndarray, cutoff_hz: float = 100.0, fs: int = SR) -> np.ndarray:
    try:
        from scipy.signal import butter, sosfilt

        sos = butter(2, cutoff_hz, btype="high", fs=fs, output="sos")
        return sosfilt(sos, y).astype(np.float32)
    except ImportError:
        n_fft = 1 << (len(y) - 1).bit_length()
        spec = np.fft.rfft(y, n=n_fft)
        freqs = np.fft.rfftfreq(n_fft, 1.0 / fs)
        h = (freqs / cutoff_hz) ** 2 / np.sqrt(1.0 + (freqs / cutoff_hz) ** 4)
        h[0] = 0.0
        return np.fft.irfft(spec * h, n=n_fft)[: len(y)].astype(np.float32)


# --------------------------------------------------------------------------- #
# Pure stream synthesis functions (testable without any dataset on disk)         #
# --------------------------------------------------------------------------- #

def split_near_miss_phrases(phrases: Sequence[str], hold_fraction: float = 0.15, split_seed: int = 20261227) -> tuple[set[str], set[str]]:
    """Deterministic phrase-level train/held-out split (never splits by clip!)."""
    uniq = sorted(set(phrases))
    if not uniq:
        raise ValueError("Near-miss phrase list is empty")
    rng = np.random.default_rng(split_seed)
    perm = rng.permutation(len(uniq))
    n_hold = max(1, int(round(hold_fraction * len(uniq))))
    if n_hold >= len(uniq):
        n_hold = max(1, len(uniq) - 1)
    hold = {uniq[i] for i in perm[:n_hold]}
    train = {uniq[i] for i in perm[n_hold:]}
    assert not (train & hold)
    return train, hold


def _prep_rir_pool(rir_dir: Path | None) -> list[np.ndarray]:
    if rir_dir is None:
        return []
    files = sorted(rir_dir.glob("*.wav"))
    rirs = []
    for p in files[:: max(1, len(files) // 80)] if files else []:
        h = read_mono_16k(p)[: int(0.7 * SR)]
        if len(h) > 0:
            rirs.append((h / (np.sqrt(np.sum(h * h)) + 1e-8)).astype(np.float32))
    return rirs


def synthesize_d2_streams(
    pools: dict[str, list[np.ndarray]],
    keys: list[str],
    stream_duration_s: int = 160,
    seed: int = 20261228,
    rir_audio: list[np.ndarray] | None = None,
) -> tuple[dict[str, np.ndarray], dict[str, list[dict]]]:
    """Generate `d2_train_*` rich streams in memory.

    Requires non-empty pools for `wilga_pos`, `ctx_pos`, `real_pos`, `nm_neg`,
    `wilga_neg`, `fleurs_neg`, `train_bg`. Follows the original `d2` stream RNG algorithm
    and seed sequence (default seed 20261228); byte-identical reproduction of the
    historical training streams additionally requires byte-identical input pools and
    the same filter implementation (scipy `butter`/`sosfilt`).
    """
    for req in ("wilga_pos", "ctx_pos", "real_pos", "nm_neg", "wilga_neg", "fleurs_neg", "train_bg"):
        if not pools.get(req):
            raise ValueError(f"d2 pool {req!r} is empty; supply source clips for it")
    rir_audio = rir_audio or []
    rng = np.random.default_rng(seed)

    speech_bed_clips = [y / (float(np.sqrt(np.mean(y * y))) + 1e-8) for y in pools["fleurs_neg"]]
    bg_noise_clips = [y / (float(np.sqrt(np.mean(y * y))) + 1e-8) for y in pools["train_bg"]]

    def make_bed(n_samples: int) -> np.ndarray:
        bed = np.zeros(n_samples, dtype=np.float32)
        cur = 0
        while cur < n_samples:
            seg = min(n_samples - cur, int(rng.uniform(8.0, 22.0) * SR))
            mode = str(rng.choice(["speech", "bg_noise", "mixed_quiet", "silence"], p=[0.38, 0.22, 0.28, 0.12]))
            if mode in ("speech", "mixed_quiet"):
                lvl = float(np.exp(rng.uniform(math.log(0.004), math.log(0.035)))) if mode == "speech" else float(rng.uniform(0.001, 0.006))
                s = np.zeros(seg, dtype=np.float32)
                c = 0
                while c < seg:
                    cl = speech_bed_clips[int(rng.integers(0, len(speech_bed_clips)))]
                    take = min(seg - c, len(cl))
                    s[c:c + take] = cl[:take]
                    c += take
                bed[cur:cur + seg] += s[:seg] * lvl
                if mode == "mixed_quiet" and rng.random() < 0.6:
                    nb = bg_noise_clips[int(rng.integers(0, len(bg_noise_clips)))]
                    if len(nb) < seg:
                        nb = np.tile(nb, math.ceil(seg / max(1, len(nb))))
                    bed[cur:cur + seg] += nb[:seg] * float(rng.uniform(0.001, 0.008))
            elif mode == "bg_noise":
                nb = bg_noise_clips[int(rng.integers(0, len(bg_noise_clips)))]
                if len(nb) < seg:
                    nb = np.tile(nb, math.ceil(seg / max(1, len(nb))))
                lvl = float(np.exp(rng.uniform(math.log(0.003), math.log(0.025))))
                bed[cur:cur + seg] += nb[:seg] * lvl
            cur += seg
        return _filter_highpass(bed, 100.0).astype(np.float32)

    def augment(y: np.ndarray, is_real: bool) -> np.ndarray:
        out = y.copy()
        rate_f = float(rng.uniform(0.87, 1.13)) if is_real else float(rng.uniform(0.90, 1.12))
        n_new = max(800, int(round(len(out) / rate_f)))
        idx = np.linspace(0, len(out) - 1, n_new)
        out = np.interp(idx, np.arange(len(out)), out).astype(np.float32)
        if rng.random() < 0.55:
            lp = float(rng.uniform(3800, 7600))
            out = _filter_lowpass(out, lp).astype(np.float32)
        if rir_audio and rng.random() < (0.75 if is_real else 0.5):
            h = rir_audio[int(rng.integers(0, len(rir_audio)))]
            conv = _convolve_full(out, h, mode="full")[: len(out) + 1200].astype(np.float32)
            r0 = float(np.sqrt(np.mean(out * out))) + 1e-8
            r1 = float(np.sqrt(np.mean(conv * conv))) + 1e-8
            out = conv * (r0 / r1)
        if rng.random() < 0.45:
            target_rms = float(np.exp(rng.uniform(math.log(0.015), math.log(0.12))))
            rms = float(np.sqrt(np.mean(out * out))) + 1e-8
            out = out * (target_rms / rms)
        else:
            out = out * float(rng.uniform(0.5, 1.9))
        if rng.random() < 0.4:
            nb = bg_noise_clips[int(rng.integers(0, len(bg_noise_clips)))]
            if len(nb) < len(out):
                nb = np.tile(nb, math.ceil(len(out) / len(nb)))
            nb = nb[: len(out)]
            clip_rms = float(np.sqrt(np.mean(out * out))) + 1e-8
            snr_db = float(rng.uniform(12, 35))
            out = out + nb * (clip_rms / (10 ** (snr_db / 20.0)))
        return out

    kinds_choice = ["wilga_pos", "ctx_pos", "real_pos", "nm_neg", "wilga_neg", "fleurs_neg", "bed_only"]
    kinds_prob = [0.25, 0.08, 0.10, 0.17, 0.12, 0.10, 0.18]

    streams_out: dict[str, np.ndarray] = {}
    placements_all: dict[str, list[dict]] = {}
    for key in keys:
        n_samp = stream_duration_s * SR
        audio = make_bed(n_samp)
        pls: list[dict] = []
        t = 0.8 + float(rng.uniform(0, 1.0))
        while t < stream_duration_s - 3.0:
            kind = str(rng.choice(kinds_choice, p=kinds_prob))
            if kind == "bed_only":
                t += float(rng.uniform(0.8, 2.5))
                continue
            if kind == "wilga_pos":
                y = pools["wilga_pos"][int(rng.integers(0, len(pools["wilga_pos"])))].copy()
                y = augment(y, is_real=False) * float(rng.uniform(0.7, 1.4))
            elif kind == "ctx_pos":
                y = pools["ctx_pos"][int(rng.integers(0, len(pools["ctx_pos"])))].copy()
                y = augment(y, is_real=False) * float(rng.uniform(0.7, 1.3))
            elif kind == "real_pos":
                y = pools["real_pos"][int(rng.integers(0, len(pools["real_pos"])))].copy()
                y = augment(y, is_real=True)
            elif kind == "nm_neg":
                y = pools["nm_neg"][int(rng.integers(0, len(pools["nm_neg"])))].copy() * float(rng.uniform(0.6, 1.4))
            elif kind == "wilga_neg":
                y = pools["wilga_neg"][int(rng.integers(0, len(pools["wilga_neg"])))].copy() * float(rng.uniform(0.6, 1.4))
            else:
                y = pools["fleurs_neg"][int(rng.integers(0, len(pools["fleurs_neg"])))].copy() * float(rng.uniform(0.6, 1.3))
            s0 = int(t * SR)
            if s0 >= n_samp:
                break
            n_take = min(len(y), n_samp - s0)
            if kind in ("nm_neg", "wilga_neg", "fleurs_neg") and rng.random() < 0.6:
                rms = float(np.sqrt(np.mean(y[:n_take] ** 2))) + 1e-8
                y = y * min(4.0, 0.045 / rms)
            audio[s0:s0 + n_take] += y[:n_take]
            dur = n_take / SR
            aa, bb = active_bounds(y[:n_take])
            pls.append({
                "kind": kind,
                "start_s": round(t, 4),
                "end_s": round(t + dur, 4),
                "act_a": round(t + aa, 4),
                "act_b": round(t + bb, 4),
            })
            t += dur + float(rng.uniform(0.5, 2.8))
        peak = float(np.max(np.abs(audio)))
        if peak > 0.95:
            audio = audio * (0.95 / peak)
        streams_out[key] = audio.astype(np.float32)
        placements_all[key] = pls
    return streams_out, placements_all


def _background_bed(rng: np.random.Generator, duration_s: int, bg_list: list[np.ndarray], levels=(0.0, 0.002, 0.006, 0.012)) -> np.ndarray:
    n = int(duration_s * SR)
    bed = np.zeros(n, dtype=np.float32)
    cur = 0
    while cur < n:
        seg_len = min(n - cur, int(rng.uniform(5.0, 15.0) * SR))
        lv = float(levels[int(rng.integers(0, len(levels)))])
        if lv > 0 and bg_list:
            src = bg_list[int(rng.integers(0, len(bg_list)))]
            st = int(rng.integers(0, max(1, len(src) - seg_len - 1600)))
            s = src[st: st + seg_len]
            if len(s) < seg_len:
                s = np.tile(s, math.ceil(seg_len / max(1, len(s))))[:seg_len]
            rms = float(np.sqrt(np.mean(s * s))) + 1e-8
            bed[cur: cur + seg_len] = s * (lv / rms)
        cur += seg_len
    return bed


def synthesize_legacy_streams(
    wilga_pos_audio: list[np.ndarray],
    real_pos_audio: list[np.ndarray],
    nm_train_audio: list[np.ndarray],
    fleurs_audio: list[np.ndarray],
    train_bg_audio: list[np.ndarray],
    n_streams: int = 16,
    stream_duration_s: int = 160,
    seed: int = 20261227,
    rir_audio: list[np.ndarray] | None = None,
) -> tuple[dict[str, np.ndarray], dict[str, list[dict]]]:
    """Legacy `train_00..` streams (RIR prob 0.5, real gain U(0.6,1.5)) matching `teacher_streams` recipe."""
    for name, lst in (("wilga_pos_audio", wilga_pos_audio), ("real_pos_audio", real_pos_audio),
                      ("nm_train_audio", nm_train_audio), ("fleurs_audio", fleurs_audio), ("train_bg_audio", train_bg_audio)):
        if not lst:
            raise ValueError(f"Legacy stream pool {name} is empty")
    rir_audio = rir_audio or []
    rng = np.random.default_rng(seed)

    def augment_real(y: np.ndarray) -> np.ndarray:
        out = y * float(rng.uniform(0.6, 1.5))
        if rng.random() < 0.5 and rir_audio:
            h = rir_audio[int(rng.integers(0, len(rir_audio)))]
            conv = _convolve_full(out, h, mode="full")[: len(out) + 800].astype(np.float32)
            r0 = float(np.sqrt(np.mean(out * out))) + 1e-8
            r1 = float(np.sqrt(np.mean(conv * conv))) + 1e-8
            out = conv * (r0 / r1)
        return out

    train_streams: dict[str, np.ndarray] = {}
    train_placements: dict[str, list[dict]] = {}
    for si in range(n_streams):
        key = f"train_{si:02d}"
        audio = _background_bed(rng, stream_duration_s, train_bg_audio)
        placements = []
        t = 1.5
        while t < stream_duration_s - 4.0:
            r = rng.random()
            if r < 0.50:
                y = wilga_pos_audio[int(rng.integers(0, len(wilga_pos_audio)))] * float(rng.uniform(0.6, 1.4))
                kind = "wilga_pos"
            elif r < 0.68:
                y = augment_real(real_pos_audio[int(rng.integers(0, len(real_pos_audio)))])
                kind = "real_pos"
            elif r < 0.88:
                y = nm_train_audio[int(rng.integers(0, len(nm_train_audio)))] * float(rng.uniform(0.7, 1.2))
                kind = "nm_neg"
            else:
                y = fleurs_audio[int(rng.integers(0, len(fleurs_audio)))]
                kind = "fleurs_neg"
            dur = len(y) / SR
            if t + dur + 1.2 > stream_duration_s:
                break
            s0, s1 = t, t + dur
            i0, i1 = int(s0 * SR), int(s1 * SR)
            audio[i0:i1] += y[: i1 - i0]
            a_rel, b_rel = active_bounds(y)
            placements.append({
                "kind": kind,
                "start_s": round(s0, 4),
                "end_s": round(s1, 4),
                "act_a": round(s0 + a_rel, 4),
                "act_b": round(s0 + b_rel, 4),
            })
            t = s1 + float(rng.uniform(0.6, 2.2))
        train_streams[key] = np.clip(audio, -0.95, 0.95)
        train_placements[key] = placements
    return train_streams, train_placements


def synthesize_cal_negatives(
    negval_bg_audio: list[np.ndarray],
    nm_hold_audio: list[np.ndarray],
    neg_duration_s: float = 3600.0,
    seed: int = 20261227,
) -> tuple[dict[str, np.ndarray], dict]:
    """Build `negval_bg` (calibration background bed) and `negval_nm` (near-miss stress, NOT in calA)."""
    if not negval_bg_audio:
        raise ValueError("negval_bg AudioSet background pool is empty")
    if not nm_hold_audio:
        raise ValueError("Held-out near-miss audio pool (nm_hold_audio) is empty")
    rng = np.random.default_rng(seed)
    neg_bg = _background_bed(rng, int(neg_duration_s), negval_bg_audio)
    nm_stream = _background_bed(rng, int(neg_duration_s), negval_bg_audio).copy()
    nm_pl = []
    t = 2.0
    t_max = neg_duration_s - 10.0
    while t < t_max:
        y = nm_hold_audio[int(rng.integers(0, len(nm_hold_audio)))] * float(rng.uniform(0.6, 1.3))
        dur = len(y) / SR
        i0, i1 = int(t * SR), min(len(nm_stream), int((t + dur) * SR))
        if i0 >= len(nm_stream):
            break
        nm_stream[i0:i1] += y[: i1 - i0]
        nm_pl.append((round(t, 4), round(t + dur, 4)))
        t += dur + float(rng.uniform(2.5, 5.5))
    neg_streams = {
        "negval_bg": np.clip(neg_bg, -0.95, 0.95).astype(np.float32),
        "negval_nm": np.clip(nm_stream, -0.95, 0.95).astype(np.float32),
    }
    meta = {"nm_hold_count": len(nm_pl), "cal_neg_seed": seed}
    return neg_streams, meta


def synthesize_wilga_val_stream(
    wilga_val_files: list[Path],
    bg_clips: list[np.ndarray],
    count: int = 1000,
    seed: int = 20261227,
) -> tuple[np.ndarray, list[dict]]:
    """Place `count` held-out Wilga utterances at random offsets over ambient bed."""
    if len(wilga_val_files) < count:
        raise ValueError(f"Need at least {count} Wilga validation clips in {wilga_val_files[:1]} dir, found {len(wilga_val_files)} (lower --wilga-val-count or generate more)")
    if not bg_clips:
        raise ValueError("Need AudioSet background clips for wilga_val background bed")
    rng = np.random.default_rng(seed)
    chosen = rng.choice(len(wilga_val_files), size=count, replace=False)

    stream_f32 = np.zeros(int(SR * (count * 6 + 60)), dtype=np.float32)  # generous max buffer, trimmed below
    cursor_s = 2.0
    placements = []
    bg_scale_choices = [0.0, 0.2, 0.5, 1.0]
    for idx in chosen:
        clip = read_mono_16k(wilga_val_files[int(idx)])
        clip_gain = float(rng.uniform(0.7, 1.4))
        clip = clip * clip_gain
        dur_s = len(clip) / SR
        gap_s = float(rng.uniform(1.0, 3.2))
        gap_len = int(gap_s * SR)
        g0 = int(cursor_s * SR)
        bg_mult = bg_scale_choices[int(rng.integers(0, len(bg_scale_choices)))]
        bg_level = float(rng.uniform(0.002, 0.015)) * bg_mult
        if bg_level > 0:
            bg = bg_clips[int(rng.integers(0, len(bg_clips)))]
            bstart = int(rng.integers(0, max(1, len(bg) - gap_len - 1600)))
            need = gap_len + len(clip) + SR
            seg = bg[bstart:bstart + need].copy()
            if len(seg) < need:
                seg = np.tile(seg, math.ceil(need / max(1, len(seg))))[:need]
            rms = float(np.sqrt(np.mean(seg ** 2))) + 1e-8
            seg = seg * (bg_level / rms)
            g_end = min(len(stream_f32), g0 + need)
            stream_f32[g0:g_end] += seg[: g_end - g0]
        s0 = g0 + gap_len
        if s0 >= len(stream_f32):
            break
        s1 = min(len(stream_f32), s0 + len(clip))
        stream_f32[s0:s1] += clip[: s1 - s0]
        placements.append({
            "file": wilga_val_files[int(idx)].name,
            "start_s": round(s0 / SR, 4),
            "end_s": round((s0 + len(clip)) / SR, 4),
            "clip_gain": round(clip_gain, 4),
            "bg_level": round(bg_level, 5),
        })
        cursor_s = (s1 / SR) + float(rng.uniform(0.2, 1.2))

    total_s = int(math.ceil(cursor_s + 2.0))
    audio = np.clip(stream_f32[: total_s * SR], -0.98, 0.98)
    return audio.astype(np.float32), placements


# --------------------------------------------------------------------------- #
# Disk pool loading and CLI stages                                               #
# --------------------------------------------------------------------------- #

def _load_audio_list(paths: Sequence[Path], cap: int | None = None, min_samples: int = 1) -> list[np.ndarray]:
    sel = list(paths)
    if cap and len(sel) > cap:
        sel = sel[:: max(1, len(sel) // cap)][:cap]
    out = []
    for p in sel:
        y = read_mono_16k(p)
        if len(y) > min_samples:
            out.append(y)
    return out


def _load_path_manifest(path: Path) -> list[str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = data.get("files", data.get("paths", []))
    out = []
    for item in data:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict) and ("path" in item or "file" in item):
            out.append(str(item.get("path") or item.get("file")))
        else:
            raise ValueError(f"Unrecognized entry in manifest {path}: {item!r}")
    return out


def _resolve_paths(paths: Sequence[str], base_dir: Path | None = None) -> list[Path]:
    out = []
    for s in paths:
        p = Path(s)
        if not p.is_absolute() and base_dir is not None:
            p = base_dir / p
        out.append(p.resolve())
    return out


def _require_files(paths: list[Path], what: str) -> None:
    missing = [str(p) for p in paths if not p.is_file()]
    if missing or not paths:
        raise SystemExit(f"{what}: {len(missing) if missing else 'no'} files missing/not found. Examples: {missing[:3] or paths[:3]}")


def _load_near_miss_entries(manifest_path: Path, nm_dir: Path | None) -> dict[str, list[Path]]:
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        entries = data.get("negatives") or data.get("files") or []
    else:
        entries = data
    base = nm_dir if nm_dir is not None else manifest_path.parent
    by_phrase: dict[str, list[Path]] = {}
    for e in entries:
        phrase = str(e["phrase"])
        f = Path(str(e.get("file") or e.get("path")))
        full = f if f.is_absolute() else (base / f)
        by_phrase.setdefault(phrase, []).append(full.resolve())
    return by_phrase


def _read_fleurs_tsv_clean_filenames(tsv_path: Path) -> list[str]:
    import csv

    keep: list[str] = []
    with tsv_path.open(encoding="utf-8") as f:
        for row in csv.reader(f, delimiter="\t"):
            if len(row) < 4:
                continue
            fname, text, norm = row[1], row[2], row[3]
            if SUSPECT.search((text + " " + norm).casefold()):
                continue
            keep.append(fname)
    return sorted(keep)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--work-dir", type=Path, default=Path("kws_work"), help="Output workspace (streams/ and manifests/ under this dir)")
    ap.add_argument("--stages", default=",".join(VALID_STAGES), help=f"Comma-separated stages to run from: {', '.join(VALID_STAGES)} (default: all)")
    ap.add_argument("--lock-file", type=Path, default=None, help="Holdout lock JSON verified before running; all pool/inputs asserted not in holdout")

    # Pool inputs
    ap.add_argument("--wilga-pos-dir", type=Path, help="Dir of Wilga isolated 'Hermes' train wavs (positive_train)")
    ap.add_argument("--ctx-pos-dir", type=Path, help="Dir of Wilga context-positive wavs (context_positive_train)")
    ap.add_argument("--wilga-neg-dir", type=Path, help="Dir of Wilga general negative wavs (kind negative)")
    ap.add_argument("--wilga-val-pos-dir", type=Path, help="Dir of held-out Wilga validation 'Hermes' wavs (for wilga_val stage)")
    ap.add_argument("--real-train-manifest", type=Path, help="JSON list of verified real positive training clip paths")
    ap.add_argument("--val-real-manifest", type=Path, help="Optional JSON list of held-out validation real clip paths asserted disjoint from training real clips")
    ap.add_argument("--near-miss-manifest", type=Path, help="manifest.json of near-miss clips with phrase labels (from generate_wilga_clips.py --kind near_miss_negative)")
    ap.add_argument("--near-miss-dir", type=Path, default=None, help="Directory containing near-miss wav files referenced by manifest (default: manifest's directory)")
    ap.add_argument("--fleurs-dev-dir", type=Path, help="Dir of prepared FLEURS dev negative wavs")
    ap.add_argument("--fleurs-test-dir", type=Path, help="Dir of prepared FLEURS test negative wavs (for cal_fleurs)")
    ap.add_argument("--fleurs-test-tsv", type=Path, default=None, help="FLEURS test.tsv used to screen Hermes-like transcripts for fleurs_test_cont (recommended/required for cal_fleurs)")
    ap.add_argument("--audioset-bg-dir", type=Path, help="Dir of AudioSet ambient/background clips for background beds")
    ap.add_argument("--rir-dir", type=Path, default=None, help="Dir of 16 kHz room impulse response wavs (optional; RIR aug skipped if omitted)")
    ap.add_argument("--exclude-stems-file", type=Path, default=None, help="Text (one stem per line) or JSON list of AudioSet video IDs/stems forbidden from all pools (e.g., frozen eval IDs)")

    # Stage controls and seeds (defaults match the released run)
    ap.add_argument("--n-d2-streams", type=int, default=64, help="Total d2 streams to synthesize (default: 64 = 48 fit + 16 IV)")
    ap.add_argument("--d2-stream-duration", type=int, default=160, help="Duration in seconds of each d2 stream (default: 160)")
    ap.add_argument("--d2-seed", type=int, default=20261228, help="RNG seed for d2 streams (default: 20261228)")
    ap.add_argument("--n-legacy-streams", type=int, default=16, help="Number of legacy train_XX streams (default: 16)")
    ap.add_argument("--legacy-stream-duration", type=int, default=160, help="Duration of each legacy stream (default: 160)")
    ap.add_argument("--legacy-seed", type=int, default=20261227, help="RNG seed for legacy streams (default: 20261227)")
    ap.add_argument("--neg-duration-s", type=float, default=3600.0, help="Duration of negval_bg and negval_nm in seconds (default: 3600 = 1 h each)")
    ap.add_argument("--cal-neg-seed", type=int, default=20261227, help="RNG seed for negval_bg / negval_nm (default: 20261227)")
    ap.add_argument("--nm-hold-fraction", type=float, default=0.15, help="Fraction of near-miss phrase TYPES held out from training (default: 0.15)")
    ap.add_argument("--nm-split-seed", type=int, default=20261227, help="Phrase-level split RNG seed (default: 20261227 — gives 76/13 on the 89 NEAR_MISS_PHRASES)")
    ap.add_argument("--fleurs-cont-target-hours", type=float, default=2.1, help="Target duration of fleurs_test_cont.wav (default: 2.1 h)")
    ap.add_argument("--fleurs-cont-gap-s", type=float, default=0.2, help="Silence gap between concatenated FLEURS test clips (default: 0.2 s)")
    ap.add_argument("--fleurs-cont-seed", type=int, default=20261227, help="Shuffle seed for FLEURS test concatenation (default: 20261227)")
    ap.add_argument("--wilga-val-count", type=int, default=1000, help="Number of Wilga utterances placed in wilga_val_stream (default: 1000)")
    ap.add_argument("--wilga-val-seed", type=int, default=20261227, help="RNG seed for wilga_val_stream (default: 20261227)")

    # Real evaluation session streams
    ap.add_argument("--s2-wav", type=Path, default=None, help="Real-speech session WAV for stream key s2_user -> s2_user.wav")
    ap.add_argument("--s2-utterances-json", type=Path, default=None, help="JSON list of {name, start_s, end_s} for s2_user")
    ap.add_argument("--speaker-b-wav", type=Path, default=None, help="Session WAV for speaker_b stream -> speaker_b.wav")
    ap.add_argument("--speaker-b-utterances-json", type=Path, default=None)
    ap.add_argument("--speaker-b-val-stems", nargs="*", default=None, help="List of utterance 'name' values in speaker_b held-out for validation (excluded from train diagnostic)")
    ap.add_argument("--speaker-b-val-stems-json", type=Path, default=None, help="JSON list of speaker B held-out utterance names")
    ap.add_argument("--speaker-c-wav", type=Path, default=None, help="Session WAV for speaker_c stream -> speaker_c.wav")
    ap.add_argument("--speaker-c-utterances-json", type=Path, default=None)

    args = ap.parse_args(argv)
    stages = [s.strip() for s in args.stages.split(",") if s.strip()]
    unknown = [s for s in stages if s not in VALID_STAGES]
    if unknown:
        ap.error(f"Unknown stages: {unknown}; valid stages are {VALID_STAGES}")

    from holdout import assert_allowed, atomic_json, verify_optional_lock

    lock = verify_optional_lock(args.lock_file)

    def guard(p: Path | str) -> None:
        if lock is not None:
            assert_allowed(p, lock, lock_path=args.lock_file)

    wdir = args.work_dir.resolve()
    streams_dir = wdir / "streams"
    manifest_dir = wdir / "manifests"
    streams_dir.mkdir(parents=True, exist_ok=True)
    manifest_dir.mkdir(parents=True, exist_ok=True)

    # Load real train manifest and verify disjointness from held-out real clips & holdout.
    real_train_paths: list[Path] = []
    val_real_set: set[Path] = set()
    if any(s in stages for s in ("d2", "legacy")):
        if args.real_train_manifest is None:
            ap.error("Stages d2/legacy require --real-train-manifest")
        real_train_paths = _resolve_paths(_load_path_manifest(args.real_train_manifest), args.real_train_manifest.parent)
        _require_files(real_train_paths, "Real training clips")
        if args.val_real_manifest is not None:
            val_real_set = set(_resolve_paths(_load_path_manifest(args.val_real_manifest), args.val_real_manifest.parent))
            overlap = {str(p) for p in real_train_paths if p in val_real_set}
            if overlap:
                raise SystemExit(f"LEAKAGE: {len(overlap)} real training clips are in val_real_manifest (e.g. {sorted(overlap)[:3]})")
        for p in real_train_paths:
            guard(p)

    # Near-miss phrase-level split (shared across d2/legacy/cal_neg stages).
    nm_train_files: list[Path] = []
    nm_hold_files: list[Path] = []
    hold_phrases: set[str] = set()
    train_phrases: set[str] = set()
    need_nm = any(s in stages for s in ("d2", "legacy", "cal_neg"))
    if need_nm:
        if args.near_miss_manifest is None:
            ap.error("Stages d2/legacy/cal_neg require --near-miss-manifest")
        nm_by_phrase = _load_near_miss_entries(args.near_miss_manifest, args.near_miss_dir)
        phrases = sorted(nm_by_phrase.keys())
        # Verify expected 89 phrase list behavior is noted; allow custom manifests.
        train_phrases, hold_phrases = split_near_miss_phrases(phrases, args.nm_hold_fraction, args.nm_split_seed)
        nm_train_files = [p for ph in sorted(train_phrases) for p in nm_by_phrase[ph]]
        nm_hold_files = [p for ph in sorted(hold_phrases) for p in nm_by_phrase[ph]]
        _require_files(nm_train_files, "Near-miss train files")
        _require_files(nm_hold_files, "Near-miss held-out files")
        for p in nm_train_files + nm_hold_files:
            guard(p)
        print(f"Near-miss phrase split: {len(train_phrases)} train phrases, {len(hold_phrases)} held-out phrase types (out of {len(phrases)})")

    # AudioSet background pools partitioned deterministically (disjoint slices).
    train_bg_files: list[Path] = []
    negval_bg_files: list[Path] = []
    val_bed_bg_files: list[Path] = []
    if any(s in stages for s in ("d2", "legacy", "cal_neg", "wilga_val")):
        if args.audioset_bg_dir is None:
            ap.error("Selected stages require --audioset-bg-dir")
        bg_all = sorted(p.resolve() for p in args.audioset_bg_dir.iterdir() if p.is_file() and p.suffix.lower() in (".wav", ".flac", ".ogg", ".mp3"))
        excluded_stems: set[str] = set()
        if args.exclude_stems_file is not None:
            raw = args.exclude_stems_file.read_text(encoding="utf-8")
            if args.exclude_stems_file.suffix.lower() == ".json":
                excluded_stems = {str(x) for x in json.loads(raw)}
            else:
                excluded_stems = {ln.strip() for ln in raw.splitlines() if ln.strip() and not ln.strip().startswith("#")}
        bg_pool = [p for p in bg_all if p.stem not in excluded_stems]
        if excluded_stems:
            assert not ({p.stem for p in bg_pool} & excluded_stems)
        val_bed_bg_files = bg_pool[:120]
        remaining_bg = bg_pool[120:]
        train_bg_files = remaining_bg[:130]
        negval_bg_files = remaining_bg[130:]
        print(f"AudioSet background partition: val_bed={len(val_bed_bg_files)}, train_bg={len(train_bg_files)}, negval_bg={len(negval_bg_files)} (excluded stems: {len(excluded_stems)})")
        for p in train_bg_files + negval_bg_files:
            guard(p)

    rir_audio = _prep_rir_pool(args.rir_dir)
    if any(s in stages for s in ("d2", "legacy")) and not rir_audio:
        print("NOTE: no --rir-dir (or no wavs in it) provided; RIR convolution augmentation will be skipped.", flush=True)

    stream_meta_update: dict = {
        "train_real_count": len(real_train_paths),
        "hold_phrases": sorted(hold_phrases),
        "train_nm_phrase_count": len(train_phrases),
        "hold_nm_phrase_count": len(hold_phrases),
    }

    if "d2" in stages:
        for name, p in (("--wilga-pos-dir", args.wilga_pos_dir), ("--ctx-pos-dir", args.ctx_pos_dir),
                        ("--wilga-neg-dir", args.wilga_neg_dir), ("--fleurs-dev-dir", args.fleurs_dev_dir)):
            if p is None:
                ap.error(f"Stage d2 requires {name}")
        wilga_pos_files = sorted(args.wilga_pos_dir.glob("*.wav"))
        ctx_pos_files = sorted(args.ctx_pos_dir.glob("*.wav"))
        # Exclude bare 'her' and 'mes' from wilga_neg by manifest/file-index convention or filename if present:
        wilga_neg_all = sorted(args.wilga_neg_dir.glob("*.wav"))
        # Exclude bare 'her' and 'mes' clips from wilga_neg. Prefer exact transcript from
        # manifest.json when present; otherwise fall back to filename numeric index modulo
        # BASE_NEGATIVE_PHRASES length (matches generate_wilga_clips.py default naming).
        from generate_wilga_clips import BASE_NEGATIVE_PHRASES

        wilga_neg_manifest_p = args.wilga_neg_dir / "manifest.json"
        bare_files: set[str] = set()
        if wilga_neg_manifest_p.is_file():
            wm = json.loads(wilga_neg_manifest_p.read_text(encoding="utf-8"))
            for entry in (wm.get("files") or []):
                if str(entry.get("text", "")) in ("her", "mes"):
                    bare_files.add(str(entry.get("file")))
        if bare_files:
            wilga_neg_paths = [p for p in wilga_neg_all if p.name not in bare_files]
        else:
            bare_indices = {i for i, ph in enumerate(BASE_NEGATIVE_PHRASES) if ph in ("her", "mes")}
            wilga_neg_paths = []
            for p in wilga_neg_all:
                m = re.search(r"_(\d{6})", p.name)
                if m and (int(m.group(1)) % len(BASE_NEGATIVE_PHRASES)) not in bare_indices:
                    wilga_neg_paths.append(p)
            if not wilga_neg_paths:
                # Fallback if user named files without numeric index: use all files as-is.
                wilga_neg_paths = wilga_neg_all

        fleurs_dev_paths = sorted(args.fleurs_dev_dir.glob("*.wav"))
        pools = {
            "wilga_pos": _load_audio_list(wilga_pos_files, None, 800),
            "ctx_pos": _load_audio_list(ctx_pos_files, None, 800),
            "real_pos": _load_audio_list(real_train_paths, None, 800),
            "wilga_neg": _load_audio_list(wilga_neg_paths, 2600, 800),
            "nm_neg": _load_audio_list(nm_train_files, 2600, 800),
            "fleurs_neg": _load_audio_list(fleurs_dev_paths, None, 800),
            "train_bg": _load_audio_list(train_bg_files, None, 800),
        }
        print("Loaded d2 pools:", {k: len(v) for k, v in pools.items()}, flush=True)
        keys = [f"d2_train_{i:03d}" for i in range(args.n_d2_streams)]
        streams, placements = synthesize_d2_streams(pools, keys, args.d2_stream_duration, args.d2_seed, rir_audio)
        for k, audio in streams.items():
            out_wav = streams_dir / f"{k}.wav"
            guard(out_wav)
            write_wav_i16(out_wav, audio)
        atomic_json(manifest_dir / "d2_placements.json", placements)
        print(f"Wrote {len(streams)} d2 streams and d2_placements.json to {wdir}", flush=True)

    if "legacy" in stages:
        if args.wilga_pos_dir is None or args.fleurs_dev_dir is None:
            ap.error("Stage legacy requires --wilga-pos-dir and --fleurs-dev-dir")
        wilga_pos_files = sorted(args.wilga_pos_dir.glob("*.wav"))
        fleurs_dev_paths = sorted(args.fleurs_dev_dir.glob("*.wav"))
        wilga_pos_audio = _load_audio_list(wilga_pos_files, cap=2500)
        real_pos_audio = _load_audio_list(real_train_paths)
        nm_train_audio = _load_audio_list(nm_train_files, cap=2500)
        fleurs_audio = _load_audio_list(fleurs_dev_paths)
        train_bg_audio = _load_audio_list(train_bg_files)
        streams, placements = synthesize_legacy_streams(
            wilga_pos_audio, real_pos_audio, nm_train_audio, fleurs_audio, train_bg_audio,
            n_streams=args.n_legacy_streams, stream_duration_s=args.legacy_stream_duration,
            seed=args.legacy_seed, rir_audio=rir_audio,
        )
        for k, audio in streams.items():
            out_wav = streams_dir / f"{k}.wav"
            guard(out_wav)
            write_wav_i16(out_wav, audio)
        # Merge with existing train_placements.json if re-running a subset
        tp_path = manifest_dir / "train_placements.json"
        merged_tp = json.loads(tp_path.read_text(encoding="utf-8")) if tp_path.is_file() else {}
        merged_tp.update(placements)
        atomic_json(tp_path, merged_tp)
        print(f"Wrote {len(streams)} legacy train streams and train_placements.json to {wdir}", flush=True)

    if "cal_neg" in stages:
        neg_bg_audio = _load_audio_list(negval_bg_files)
        nm_hold_audio = _load_audio_list(nm_hold_files)
        neg_streams, neg_meta = synthesize_cal_negatives(neg_bg_audio, nm_hold_audio, args.neg_duration_s, args.cal_neg_seed)
        for k, audio in neg_streams.items():
            out_wav = streams_dir / f"{k}.wav"
            guard(out_wav)
            write_wav_i16(out_wav, audio)
        stream_meta_update.update(neg_meta)
        print(f"Wrote negval_bg.wav and negval_nm.wav ({args.neg_duration_s}s each) to {streams_dir}", flush=True)

    if "cal_fleurs" in stages:
        if args.fleurs_test_dir is None or args.fleurs_test_tsv is None:
            ap.error("Stage cal_fleurs requires --fleurs-test-dir and --fleurs-test-tsv (for transcript screening)")
        clean_names = _read_fleurs_tsv_clean_filenames(args.fleurs_test_tsv)
        files = [args.fleurs_test_dir / n for n in clean_names if (args.fleurs_test_dir / n).is_file()]
        if not files:
            raise SystemExit(f"No FLEURS test wavs found in {args.fleurs_test_dir} matching screened TSV")
        rng = np.random.default_rng(args.fleurs_cont_seed)
        order = rng.permutation(len(files))
        target_samples = int(args.fleurs_cont_target_hours * 3600.0 * SR)
        gap = np.zeros(int(args.fleurs_cont_gap_s * SR), dtype=np.float32)
        pieces: list[np.ndarray] = []
        cur_samples = 0
        for idx in order:
            a = read_mono_16k(files[int(idx)])
            pieces.append(a)
            pieces.append(gap)
            cur_samples += len(a) + len(gap)
            if cur_samples >= target_samples:
                break
        cont = np.concatenate(pieces) if pieces else np.zeros(0, dtype=np.float32)
        out_wav = streams_dir / "fleurs_test_cont.wav"
        guard(out_wav)
        write_wav_i16(out_wav, np.clip(cont, -0.98, 0.98))
        print(f"Wrote fleurs_test_cont.wav: {len(cont) / SR / 3600.0:.5f} h of audio (target {args.fleurs_cont_target_hours} h)", flush=True)

    if "wilga_val" in stages:
        if args.wilga_val_pos_dir is None:
            ap.error("Stage wilga_val requires --wilga-val-pos-dir")
        wilga_wavs = sorted(args.wilga_val_pos_dir.glob("*.wav"))
        bg_clips = []
        for p in val_bed_bg_files:
            y = read_mono_16k(p)
            if len(y) > SR:
                bg_clips.append(y)
        audio, placements = synthesize_wilga_val_stream(wilga_wavs, bg_clips, count=args.wilga_val_count, seed=args.wilga_val_seed)
        out_wav = streams_dir / "wilga_val_stream.wav"
        guard(out_wav)
        write_wav_i16(out_wav, audio)
        atomic_json(manifest_dir / "wilga_val_placements.json", placements)
        print(f"Wrote wilga_val_stream.wav ({len(audio) / SR:.1f}s, {len(placements)} placements) and wilga_val_placements.json", flush=True)

    if "real_eval" in stages:
        pairs = [
            ("s2_user", args.s2_wav, args.s2_utterances_json),
            ("speaker_b", args.speaker_b_wav, args.speaker_b_utterances_json),
            ("speaker_c", args.speaker_c_wav, args.speaker_c_utterances_json),
        ]
        wrote_any = False
        for stream_key, wav_in, ut_in in pairs:
            if wav_in is None:
                continue
            if not wav_in.is_file():
                ap.error(f"{stream_key} input WAV not found: {wav_in}")
            guard(wav_in)
            audio = read_mono_16k(wav_in)
            out_wav = streams_dir / f"{stream_key}.wav"
            guard(out_wav)
            write_wav_i16(out_wav, np.clip(audio, -0.99, 0.99))
            if ut_in is not None:
                if not ut_in.is_file():
                    ap.error(f"Utterances JSON not found: {ut_in}")
                items = json.loads(ut_in.read_text(encoding="utf-8"))
                for u in items:
                    for field in ("name", "start_s", "end_s"):
                        if field not in u:
                            raise SystemExit(f"Utterance item in {ut_in} missing key {field!r}: {u}")
                    if float(u["start_s"]) >= float(u["end_s"]):
                        raise SystemExit(f"Invalid start_s >= end_s in {ut_in}: {u}")
                ut_name = {"s2_user": "s2_utterances.json", "speaker_b": "speaker_b_utterances.json", "speaker_c": "speaker_c_utterances.json"}[stream_key]
                atomic_json(manifest_dir / ut_name, items)
            print(f"Wrote {out_wav.name} ({len(audio) / SR:.2f}s)", flush=True)
            wrote_any = True
        if not wrote_any:
            ap.error("Stage real_eval selected but no --s2-wav / --speaker-b-wav / --speaker-c-wav provided")
        sb_stems: list[str] = list(args.speaker_b_val_stems or [])
        if args.speaker_b_val_stems_json is not None:
            sb_stems.extend(str(x) for x in json.loads(args.speaker_b_val_stems_json.read_text(encoding="utf-8")))
        if sb_stems or args.speaker_b_wav is not None:
            atomic_json(manifest_dir / "speaker_b_val_stems.json", sorted(set(sb_stems)))

    meta_path = manifest_dir / "stream_meta.json"
    prev_meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
    prev_meta.update(stream_meta_update)
    atomic_json(meta_path, prev_meta)
    print("BUILD STREAMS DONE", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
