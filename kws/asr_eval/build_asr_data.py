#!/usr/bin/env python3
"""Build offline Polish ASR benchmark sets (FLEURS test speech, Wilga commands, noise).

Groups created in `--output-dir` (plus `manifest.json`):
  - `fleurs_clean`: up to 160 distinct-speaker Polish FLEURS `test` utterances (4–12 s), CC BY 4.0
    (`google/fleurs` `pl_pl`; used strictly as ASR ground truth here, never for KWS threshold tuning).
  - `fleurs_far`: same utterances convolved with a synthetic room impulse response plus
    pink noise at 12 dB SNR (simulated far-field microphone conditions).
  - `cmd_clean`: 40 Polish smart-home/command sentences synthesized with Wilga TTS in 4 voices
    (160 clips). Wilga TTS (`lion-ai/wilga`) is CC BY-NC 4.0 — benchmark audio generated here
    is for non-commercial ASR evaluation only and is written to your local `--output-dir`
    (nothing is redistributed by this repository).
  - `cmd_far`: same command clips with synthetic RIR + pink noise at 10 dB SNR.
  - `noise`: 20 non-speech clips (pink noise, 50 Hz hum + fan-like noise, white noise, quiet
    clicks/near-silence) with reference `""` to measure ASR hallucination rate.

`COMMANDS` contains functional Polish TTS prompt strings (with Polish diacritics). Personal
names, place names, and private device/appliance inventories from the original private list
were removed so the public benchmark uses only generic everyday command vocabulary.

Example:
  python kws/asr_eval/build_asr_data.py \
      --fleurs-tsv downloads/fleurs/test.tsv --fleurs-dir data/fleurs/test \
      --output-dir asr_eval_data
"""

from __future__ import annotations

import argparse
import csv
import json
import math
from pathlib import Path
import random
import sys
import wave

import numpy as np

VOICES = ("dorota", "tomasz", "zosia", "kuba")

# 40 generic Polish commands / questions (functional TTS strings). No personal names,
# places, or private appliance identifiers.
COMMANDS = [
    ("swiatlo_kuchnia", "włącz światło w kuchni"),
    ("lampka_salon", "włącz lampkę w salonie"),
    ("wylacz_sypialnia", "wyłącz światło w sypialni"),
    ("jasnosc_40", "ustaw jasność lampki na czterdzieści procent"),
    ("jasnosc_75", "przyciemnij światło w salonie do siedemdziesięciu pięciu procent"),
    ("lazienka_swiatlo", "włącz górne światło w łazience"),
    ("korytarz_wylacz", "zgaś światło na korytarzu"),
    ("lampka_biurko", "włącz lampkę biurkową"),
    ("swiatlo_sprawdz", "sprawdź czy światło w pokoju jest włączone"),
    ("temp_lazienka", "jaka jest temperatura w łazience"),
    ("temp_salon", "ile stopni jest teraz w salonie"),
    ("temp_zewnatrz", "jaka jest temperatura na zewnątrz"),
    ("pogoda_dzis", "jaka będzie dzisiaj pogoda"),
    ("timer_5min", "ustaw minutnik na pięć minut"),
    ("przypomnij_1530", "przypomnij mi o piętnastej trzydzieści"),
    ("alarm_godzina", "na którą godzinę jest ustawiony budzik"),
    ("drzwi_nie_otwieraj", "nie otwieraj drzwi wejściowych"),
    ("okno_status", "czy okno w sypialni jest otwarte"),
    ("ogrzewanie_status", "czy ogrzewanie jest włączone"),
    ("ruter_wylacz_zabron", "nie wyłączaj zasilania routera"),
    ("muzyka_ciszej", "ścisz muzykę w salonie o połowę"),
    ("radio_wlacz", "włącz radio w kuchni"),
    ("muzyka_stop", "zatrzymaj odtwarzanie muzyki"),
    ("kalendarz_jutro", "co mam zaplanowane na jutro"),
    ("energia_zuzycie", "ile energii zużyliśmy dzisiaj"),
    ("wilgosc_kuchnia", "jaka jest wilgotność w kuchni"),
    ("swiatla_wszystkie", "wyłącz wszystkie światła na dole"),
    ("muzyka_glosniej", "pogłośnij muzykę w salonie"),
    ("scena_wieczor", "włącz scenę wieczór w sypialni"),
    ("hermes_wlacz_swiatlo", "Hermes włącz światło w salonie"),
    ("hermes_temperatura", "Hermes jaka jest temperatura w pokoju"),
    ("hermes_timer", "Hermes ustaw timer na dwie minuty i trzydzieści sekund"),
    ("hermes_stop", "Hermes stop"),
    ("swiatlo_12", "ustaw jasność na dwanaście procent w salonie"),
    ("hermesie_godzina", "Hermesie powiedz ile jest godzina"),
    ("rolety_polowa", "zamknij rolety w salonie do połowy"),
    ("pomoc_pogotowie", "podaj numer do pogotowia ratunkowego"),
    ("przelicz_500", "ile to jest pięćset plus dwieście trzydzieści siedem"),
    ("hermetycznosc_okna", "sprawdź hermetyczność okna"),
    ("herbata_termos", "termos na herbatę jest na stole"),
]

assert len(COMMANDS) == 40, f"Expected 40 benchmark commands, got {len(COMMANDS)}"


def to_16k_f32(samples: np.ndarray, rate: int) -> np.ndarray:
    samples = np.asarray(samples, dtype=np.float32)
    if rate == 16000:
        return samples
    g = math.gcd(rate, 16000)
    up, down = 16000 // g, rate // g
    try:
        from scipy.signal import resample_poly

        out = resample_poly(samples, up, down).astype(np.float32)
    except ImportError:
        n_out = int(round(len(samples) * up / down))
        xp = np.linspace(0.0, 1.0, len(samples))
        xo = np.linspace(0.0, 1.0, n_out)
        out = np.interp(xo, xp, samples).astype(np.float32)
    return np.clip(out, -1.0, 1.0)


def write_wav_i16(path: Path, pcm_i16: np.ndarray) -> None:
    pcm = np.asarray(pcm_i16, dtype="<i2")
    dur = len(pcm) / 16000.0
    if not 0.2 <= dur <= 30.0:
        raise ValueError(f"Unexpected duration {dur:.2f}s for {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm.tobytes())


def read_wav_float_16k(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        if w.getframerate() != 16000 or w.getnchannels() != 1 or w.getsampwidth() != 2:
            raise ValueError(f"Expected 16 kHz mono PCM16 WAV: {path}")
        data = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
    return data.astype(np.float32) / 32768.0


def make_rir(rng: np.random.Generator, rt60: float = 0.38, sr: int = 16000) -> np.ndarray:
    n = int(rt60 * 1.2 * sr)
    t = np.arange(n) / sr
    noise = rng.standard_normal(n)
    spec = np.fft.rfft(noise)
    freqs = np.fft.rfftfreq(n, 1.0 / sr)
    spec *= np.exp(-6.91 * t[-1] * 0.35 * freqs / 1000.0 * 0.05)
    h = np.fft.irfft(spec, n)
    h *= np.exp(-6.91 * t / rt60)
    direct = int(0.011 * sr)
    if direct < n:
        h[:direct] *= 0.15
        h[direct] += 1.0
    h /= np.sqrt(np.sum(h * h) + 1e-12)
    return h.astype(np.float32)


def pink_noise(rng: np.random.Generator, n: int) -> np.ndarray:
    x = rng.standard_normal(n)
    X = np.fft.rfft(x)
    f = np.fft.rfftfreq(n, 1.0 / 16000.0)
    f[0] = f[1]
    X /= np.sqrt(f)
    y = np.fft.irfft(X, n)
    y /= np.std(y) + 1e-9
    return y.astype(np.float32)


def far_field(x: np.ndarray, rng: np.random.Generator, snr_db: float) -> np.ndarray:
    """Convolve 16 kHz float32 audio with synthetic RIR and add pink noise at `snr_db`."""
    pad = int(0.25 * 16000)
    xp = np.concatenate([np.zeros(pad, dtype=np.float32), x, np.zeros(pad, dtype=np.float32)])
    h = make_rir(rng)
    n_conv = len(xp) + len(h) - 1
    n_fft = 1 << (n_conv - 1).bit_length()
    y_full = np.fft.irfft(np.fft.rfft(xp, n=n_fft) * np.fft.rfft(h, n=n_fft), n=n_fft)[:n_conv]
    y = y_full[pad: pad + len(x) + int(0.3 * 16000)]
    noise = pink_noise(rng, len(y))
    sig_rms = np.sqrt(np.mean(y * y)) + 1e-8
    noise_rms = np.sqrt(np.mean(noise * noise)) + 1e-8
    noise *= sig_rms / noise_rms * (10.0 ** (-snr_db / 20.0))
    out = y + noise
    peak = float(np.max(np.abs(out))) + 1e-9
    if peak > 0.92:
        out *= 0.92 / peak
    return (np.clip(out, -1.0, 1.0) * 32767.0).astype("<i2")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--output-dir", type=Path, default=Path("asr_eval_data"), help="Output directory for benchmark wavs and manifest.json (default: ./asr_eval_data)")
    ap.add_argument("--fleurs-tsv", type=Path, required=True, help="FLEURS pl_pl test.tsv path")
    ap.add_argument("--fleurs-dir", type=Path, required=True, help="Directory containing extracted FLEURS test wavs")
    ap.add_argument("--fleurs-count", type=int, default=160, help="Target distinct FLEURS speakers (default: 160)")
    ap.add_argument("--seed", type=int, default=20261227, help="RNG seed (default: 20261227)")
    args = ap.parse_args(argv)

    out = args.output_dir.resolve()
    for sub in ("fleurs_clean", "fleurs_far", "cmd_clean", "cmd_far", "noise"):
        (out / sub).mkdir(parents=True, exist_ok=True)

    if not args.fleurs_tsv.is_file():
        ap.error(f"--fleurs-tsv not found: {args.fleurs_tsv}")
    if not args.fleurs_dir.is_dir():
        ap.error(f"--fleurs-dir directory not found: {args.fleurs_dir}")

    rng = np.random.default_rng(args.seed)
    manifest: dict[str, list] = {"fleurs_clean": [], "fleurs_far": [], "cmd_clean": [], "cmd_far": [], "noise": []}

    # 1) FLEURS test: distinct speakers, 4-12 s duration, deterministic shuffle.
    with args.fleurs_tsv.open(encoding="utf-8") as f:
        rows = list(csv.reader(f, delimiter="\t"))
    candidates = []
    seen_spk = set()
    random.Random(4242).shuffle(rows)
    for r in rows:
        if len(r) < 7:
            continue
        spk, fname, raw_text, norm_text, _, samples, gender = r[:7]
        dur = int(samples) / 16000.0
        if spk in seen_spk or not (4.0 <= dur <= 12.0):
            continue
        wav_path = args.fleurs_dir / Path(fname).name
        if not wav_path.is_file():
            continue
        seen_spk.add(spk)
        candidates.append((spk, Path(fname).name, norm_text.strip(), dur, gender))
        if len(candidates) >= args.fleurs_count:
            break
    print(f"Selected {len(candidates)} distinct-speaker FLEURS test utterances", flush=True)

    for i, (spk, fname, ref, dur, gender) in enumerate(candidates):
        src = args.fleurs_dir / fname
        dst = out / "fleurs_clean" / f"fl_{i:03d}.wav"
        x = read_wav_float_16k(src)
        write_wav_i16(dst, (np.clip(x, -1.0, 1.0) * 32767.0).astype("<i2"))
        manifest["fleurs_clean"].append({"id": f"fl_{i:03d}", "wav": str(dst), "ref": ref, "dur": round(dur, 2), "gender": gender, "speaker": spk})
        ff = far_field(x, rng, snr_db=12.0)
        fdst = out / "fleurs_far" / f"fl_{i:03d}.wav"
        write_wav_i16(fdst, ff)
        manifest["fleurs_far"].append({"id": f"fl_{i:03d}", "wav": str(fdst), "ref": ref, "dur": round(len(ff) / 16000.0, 2), "gender": gender, "speaker": spk})

    # 2) Wilga smart-home commands x 4 voices (lazy import wilga).
    import wilga

    tts = wilga.load("pl")
    for ci, (slug, text) in enumerate(COMMANDS):
        for vi, voice in enumerate(VOICES):
            srand = random.Random(90000 + ci * 131 + vi * 17)
            samples = np.asarray(
                tts.speak(
                    text,
                    voice=voice,
                    speed=srand.uniform(0.88, 1.12),
                    pitch_shift=srand.uniform(-0.06, 0.06),
                    pitch_range=srand.uniform(0.9, 1.1),
                ),
                dtype=np.float32,
            )
            x16f = to_16k_f32(samples, int(getattr(wilga, "SAMPLE_RATE", 24000)))
            cid = f"cmd{ci:02d}_{slug}_{voice}"
            dst = out / "cmd_clean" / f"{cid}.wav"
            write_wav_i16(dst, (np.clip(x16f, -1.0, 1.0) * 32767.0).astype("<i2"))
            item = {"id": cid, "wav": str(dst), "ref": text, "voice": voice, "slug": slug, "dur": round(len(x16f) / 16000.0, 2)}
            manifest["cmd_clean"].append(item)

            ff = far_field(x16f, rng, snr_db=10.0)
            fdst = out / "cmd_far" / f"{cid}.wav"
            write_wav_i16(fdst, ff)
            fitem = dict(item, wav=str(fdst), dur=round(len(ff) / 16000.0, 2))
            manifest["cmd_far"].append(fitem)
        print(f"Command {ci + 1}/{len(COMMANDS)} synthesized ({slug})", flush=True)

    # 3) Non-speech noise / silence clips for hallucination rate (ref = "").
    for i in range(20):
        n = int(rng.uniform(2.5, 5.0) * 16000)
        if i < 6:
            y = pink_noise(rng, n) * 0.06
        elif i < 12:
            t = np.arange(n) / 16000.0
            y = (pink_noise(rng, n) * 0.05 + 0.03 * np.sin(2 * np.pi * 50 * t)).astype(np.float32)
        elif i < 16:
            y = (rng.standard_normal(n) * 0.015).astype(np.float32)
        else:
            y = np.zeros(n, dtype=np.float32)
            for _ in range(3):
                pos = int(rng.integers(0, n - 200))
                y[pos: pos + 100] = rng.uniform(-0.04, 0.04, 100)
        dst = out / "noise" / f"noise_{i:02d}.wav"
        write_wav_i16(dst, (np.clip(y, -1.0, 1.0) * 32767.0).astype("<i2"))
        manifest["noise"].append({"id": f"noise_{i:02d}", "wav": str(dst), "ref": "", "dur": round(n / 16000.0, 2)})

    mpath = out / "manifest.json"
    mpath.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: len(v) for k, v in manifest.items()}))
    print(f"Benchmark manifest written to {mpath}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
