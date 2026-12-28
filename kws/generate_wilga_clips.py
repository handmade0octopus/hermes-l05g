#!/usr/bin/env python3
"""Generate Polish positive, context-positive, near-miss, and negative clips with Wilga TTS.

Uses Wilga TTS (`lion-ai/wilga`, version 0.3.0) as an external speech synthesizer for
generating clips. Wilga TTS itself is licensed CC BY-NC 4.0 (non-commercial use only)
— review Wilga's upstream license terms for how you use and share clips you generate
with it. This script is software for generating data; it does not impose a license
on model weights trained by its users.

Phrase lists here are functional Polish TTS prompts (allowed functional strings for
Polish wake-word training). Two phrases from an earlier internal list
were omitted from `BASE_NEGATIVE_PHRASES` in this public default list; you can pass
additional phrases with `--phrases-json`.

This script never uses enrollment or holdout audio as TTS input (Wilga synthesizes from text).

Examples:
  python kws/generate_wilga_clips.py --kind positive --split train --output-dir data/wilga/positive_train --count-per-voice 1000
  python kws/generate_wilga_clips.py --kind positive --split validation --output-dir data/wilga/positive_validation --count-per-voice 150
  python kws/generate_wilga_clips.py --kind context_positive --split train --output-dir data/wilga/context_positive_train --total-count 2800
  python kws/generate_wilga_clips.py --kind near_miss_negative --split train --output-dir data/wilga/near_miss_train --per-phrase 7
  python kws/generate_wilga_clips.py --kind negative --split train --output-dir data/wilga/negative_train --count-per-voice 400
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import random
import sys
from typing import Sequence
import wave

import numpy as np

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

WILGA_VOICES = ("dorota", "marta", "zosia", "nela", "tomasz", "kuba", "jerzy")

# General non-target Polish phrases (public default list).
BASE_NEGATIVE_PHRASES = (
    "her", "mes", "herbata", "herbatę", "herbaciarnia", "termos", "termometr",
    "terminal", "teraz", "teren", "hetera", "herbowy", "herbu", "herold",
    "halo", "hej", "hej tu", "chcesz", "słyszysz", "słucham", "tak",
    "nie", "dzień dobry", "dobry wieczór", "jaka jest godzina", "co robisz",
    "włącz światło", "wyłącz światło", "zatrzymaj", "kontynuuj", "dziękuję",
    "do zobaczenia", "proszę", "przepraszam", "możesz", "pomóż", "muzyka",
    "radio", "telewizja", "rozmowa", "dom", "kuchnia", "pogoda", "ulica",
    "wczoraj", "jutro", "dzisiaj", "rodzina", "praca",
    "to jest zwykłe zdanie", "dzisiaj jesteśmy w domu", "nie włączaj teraz",
    "opowiedz mi coś", "ile masz lat", "jaka będzie pogoda", "dobranoc",
)

# Multi-syllabic or phrase-level near misses (89 phrases). Deliberately EXCLUDES bare
# syllables "her" and "mes" alone (avoid training against the target word's own syllables).
NEAR_MISS_PHRASES = (
    "termos", "termosy", "termometr", "termometry", "terminal", "terminale", "termin", "termiczny",
    "herbu", "herb", "herbowy", "herbowa", "herbowe", "herbata", "herbatę", "herbatka", "herbaciarnia",
    "herold", "heroldy", "hetera", "hermetyczny", "hermetycznie", "hermetyzacja", "hermelin",
    "herkules", "herakles", "tomasz", "tomek", "tomka", "ferment", "fermentacja", "fermata",
    "premier", "premia", "krem", "kremowy", "herm", "termos na herbatę", "przynieś termos",
    "przynieś herbatę", "sprawdź hermetyczność", "powiedz heroldowi", "termos jest na stole",
    "herbata na stole", "zimny termos", "ciepły termos", "hermetyczne okno", "hermetyczne pudełko",
    "sprawdź termin", "jaki jest termin", "termin spotkania", "herbowy sztandar", "flaga z herbem",
    "herb miasta", "wyobrażasz sobie", "słyszałeś o tym", "słyszałem o tym", "co słychać u ciebie",
    "powiedz coś jeszcze", "słuchaj tego", "posłuchaj mnie", "nie słyszę cię", "jesteś tam",
    "obudź się", "wstań już", "dobry wieczór", "miłego dnia", "do usłyszenia", "zamknij okno",
    "otwórz okno", "włącz telewizor", "wyłącz telewizor", "zmień kanał", "głośniej trochę",
    "ciszej proszę", "pomniejsz głośność", "powiększ głośność", "zacznij od nowa", "zatrzymaj muzykę",
    "włącz muzykę", "przypomnij mi", "ustaw budzik", "jaka godzina", "ile jest godzina",
    "kim jesteś", "jak się nazywasz", "co potrafisz", "opowiedz historię", "powiedz anegdotę",
)

CONTEXT_POSITIVE_TEMPLATES = (
    "Hermes", "Hermes odpowiedz", "powiedz Hermes", "czy Hermes słyszy", "to jest Hermes",
    "słuchaj Hermes", "Hej Hermes", "Hermes proszę", "załaduj Hermes", "Hermes teraz",
)

SAMPLE_RATE = 16000


def to_16k_i16(samples: np.ndarray, rate: int) -> np.ndarray:
    """Polyphase Kaiser-windowed FIR resampling to 16 kHz in pure numpy.

    Input `samples` may be float32 in [-1, 1] (Wilga output) or int16. Returns int16 `<i2`.
    """
    s = np.asarray(samples, dtype=np.float64)
    if np.issubdtype(np.asarray(samples).dtype, np.integer):
        s = s / 32768.0
    if rate == SAMPLE_RATE:
        out_f = s
    else:
        g = int(math.gcd(int(rate), SAMPLE_RATE))
        up, down = SAMPLE_RATE // g, int(rate) // g
        cutoff = 0.8 / max(up, down)
        n_taps = 64 * max(up, down) + 1
        t = np.arange(n_taps, dtype=np.float64) - (n_taps - 1) / 2.0
        h = np.sinc(2.0 * cutoff * t) * np.kaiser(n_taps, 5.0)
        h = h * (up / np.sum(h))
        x_up = np.zeros(len(s) * up, dtype=np.float64)
        x_up[::up] = s
        y = np.convolve(x_up, h, mode="same")
        out_f = y[::down]
        n_out = int(round(len(s) * SAMPLE_RATE / rate))
        out_f = out_f[:n_out]
    pcm = np.clip(np.rint(out_f * 32767.0), -32768, 32767).astype("<i2")
    return pcm


def write_wav_i16(path: Path, pcm: np.ndarray) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(np.asarray(pcm, dtype="<i2").tobytes())


def _load_optional_phrases_override(path: Path | None) -> list[str] | None:
    if path is None:
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        return [str(x) for x in data]
    raise ValueError(f"Expected JSON list of phrases in {path}")


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Generate Polish KWS clips with Wilga TTS (CC BY-NC 4.0)")
    ap.add_argument("--kind", choices=("positive", "negative", "near_miss_negative", "context_positive"), required=True)
    ap.add_argument("--split", choices=("train", "validation"), default="train")
    ap.add_argument("--output-dir", type=Path, required=True, help="New/empty output directory for wavs and manifest.json")
    ap.add_argument("--count-per-voice", type=int, default=1000, help="Used by positive/negative kinds (default: 1000 -> 7000 clips across 7 voices)")
    ap.add_argument("--per-phrase", type=int, default=7, help="Used by near_miss_negative kind: repetitions per phrase per voice (default: 7)")
    ap.add_argument("--total-count", type=int, default=2800, help="Used by context_positive kind: total clip target cycled across templates/voices (default: 2800)")
    ap.add_argument("--seed", type=int, default=None, help="Seed (default: 20261226 for positive/negative, 20261227 for near_miss_negative/context_positive)")
    ap.add_argument("--phrases-json", type=Path, default=None, help="Optional JSON list overriding phrase pool for negative / near_miss_negative")
    ap.add_argument("--voices", nargs="+", default=list(WILGA_VOICES), help="Wilga voice IDs (default: 7 Polish Wilga voices)")
    ap.add_argument("--cuda", action="store_true", help="Use CUDAExecutionProvider for Wilga ONNX Runtime sessions (default: standard wilga.load('pl') CPU ONNX)")
    ap.add_argument("--lock-file", type=Path, default=None, help="Optional holdout lock JSON; output paths may not collide with locked files")
    args = ap.parse_args(argv)

    seed = args.seed if args.seed is not None else (20261226 if args.kind in ("positive", "negative") else 20261227)
    out_dir = args.output_dir.resolve()
    if out_dir.exists() and any(out_dir.iterdir()):
        raise SystemExit(f"Refusing to write into non-empty output directory: {out_dir} (choose a fresh directory)")
    out_dir.mkdir(parents=True, exist_ok=True)

    lock = None
    if args.lock_file:
        from holdout import assert_allowed, verify_optional_lock

        lock = verify_optional_lock(args.lock_file)

        def guard_path(p: Path) -> None:
            assert_allowed(p, lock, lock_path=args.lock_file)

    else:
        def guard_path(p: Path) -> None:
            return None

    import wilga

    if args.cuda:
        import onnxruntime as ort

        orig_session = ort.InferenceSession

        def cuda_session(path, options=None, providers=None, **kw):
            return orig_session(path, sess_options=options, providers=["CUDAExecutionProvider"], **kw)

        ort.InferenceSession = cuda_session  # type: ignore[assignment]

    print("Loading Wilga TTS model 'pl'...", flush=True)
    tts = wilga.load("pl")
    wilga_sr = int(getattr(wilga, "SAMPLE_RATE", 24000))
    rng = random.Random(seed)
    manifest_entries: list[dict] = []
    generated = 0

    def synth_clip(text: str, voice: str, speed: float, pitch_shift: float, pitch_range: float, vol: float, check_dur: bool) -> np.ndarray | None:
        s = np.asarray(
            tts.speak(text, voice=voice, speed=speed, pitch_shift=pitch_shift, pitch_range=pitch_range),
            dtype=np.float32,
        )
        if len(s) == 0 or float(np.max(np.abs(s))) < 1e-4:
            return None
        pcm = to_16k_i16(np.clip(s * vol, -1.0, 1.0), wilga_sr)
        dur = len(pcm) / SAMPLE_RATE
        if check_dur and not (0.22 <= dur <= 5.0):
            return None
        if not (0.15 <= dur <= 10.0):
            return None
        return pcm

    kind_prefix = {
        "positive": "pos",
        "negative": "neg",
        "near_miss_negative": "nmneg",
        "context_positive": "ctxpos",
    }[args.kind]
    expected_dir_label = f"{args.kind}_{args.split}"

    if args.kind in ("positive", "negative"):
        override = _load_optional_phrases_override(args.phrases_json)
        neg_pool = list(override) if override is not None else list(BASE_NEGATIVE_PHRASES)
        for voice_index, voice_name in enumerate(args.voices):
            for index in range(args.count_per_voice):
                sample_seed = seed + voice_index * 1000003 + index * 7919
                r = random.Random(sample_seed)
                text = "Hermes" if args.kind == "positive" else neg_pool[index % len(neg_pool)]
                speed = r.uniform(0.74, 1.32)
                pitch_shift = r.uniform(-0.17, 0.17)
                pitch_range = r.uniform(0.70, 1.30)
                volume = r.uniform(0.80, 1.0)
                pcm = synth_clip(text, voice_name, speed, pitch_shift, pitch_range, volume, check_dur=False)
                if pcm is None:
                    continue
                fname = f"{expected_dir_label}_{voice_name}_{index:06d}.wav"
                path = out_dir / fname
                guard_path(path)
                write_wav_i16(path, pcm)
                manifest_entries.append({
                    "file": fname,
                    "kind": kind_prefix,
                    "split": args.split,
                    "engine": "wilga",
                    "voice": voice_name,
                    "index": index,
                    "seed": sample_seed,
                    "text": text,
                    "speed": speed,
                    "pitch_shift": pitch_shift,
                    "pitch_range": pitch_range,
                    "volume": volume,
                    "seconds": len(pcm) / SAMPLE_RATE,
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                })
                generated += 1
            print(f"{expected_dir_label} voice {voice_name}: generated total={generated}", flush=True)
    elif args.kind == "near_miss_negative":
        phrases = _load_optional_phrases_override(args.phrases_json) or list(NEAR_MISS_PHRASES)
        per_phrase = args.per_phrase
        for v_idx, voice in enumerate(args.voices):
            for p_idx, phrase in enumerate(phrases):
                for rep in range(per_phrase):
                    speed = rng.uniform(0.72, 1.34)
                    pitch_shift = rng.uniform(-0.18, 0.18)
                    pitch_range = rng.uniform(0.72, 1.28)
                    vol = rng.uniform(0.80, 1.0)
                    pcm = synth_clip(phrase, voice, speed, pitch_shift, pitch_range, vol, check_dur=True)
                    if pcm is None:
                        continue
                    fname = f"wilga-{voice}_nmneg_{p_idx:03d}_{rep:02d}_{v_idx}.wav"
                    path = out_dir / fname
                    guard_path(path)
                    write_wav_i16(path, pcm)
                    manifest_entries.append({
                        "file": fname,
                        "phrase": phrase,
                        "voice": voice,
                        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    })
                    generated += 1
            print(f"near_miss_negative voice {voice} done, total={generated}", flush=True)
    else:  # context_positive
        total_target = args.total_count
        for i in range(total_target):
            voice = args.voices[i % len(args.voices)]
            tmpl = CONTEXT_POSITIVE_TEMPLATES[i % len(CONTEXT_POSITIVE_TEMPLATES)]
            speed = rng.uniform(0.74, 1.28)
            pitch_shift = rng.uniform(-0.16, 0.16)
            pitch_range = rng.uniform(0.75, 1.25)
            vol = rng.uniform(0.82, 1.0)
            pcm = synth_clip(tmpl, voice, speed, pitch_shift, pitch_range, vol, check_dur=True)
            if pcm is None:
                continue
            fname = f"wilga-{voice}_ctxpos_{i:05d}.wav"
            path = out_dir / fname
            guard_path(path)
            write_wav_i16(path, pcm)
            manifest_entries.append({
                "file": fname,
                "text": tmpl,
                "voice": voice,
                "is_isolated": tmpl == "Hermes",
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            })
            generated += 1
            if (i + 1) % 500 == 0 or (i + 1) == total_target:
                print(f"context positives {i + 1}/{total_target} generated={generated}", flush=True)

    manifest = {
        "schema_version": 1,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "generator": f"Wilga local Polish TTS (requested CUDA EP: {bool(args.cuda)})",
        "license_note": "External TTS generator lion-ai/wilga is licensed CC BY-NC 4.0 (non-commercial); review Wilga's upstream license terms for the generated audio.",
        "kind": args.kind,
        "split": args.split,
        "seed": seed,
        "voices": list(args.voices),
        "count": generated,
        "files": manifest_entries,
    }
    if args.kind == "near_miss_negative":
        manifest["negatives"] = manifest_entries
    elif args.kind == "context_positive":
        manifest["positives"] = manifest_entries

    from holdout import atomic_json

    atomic_json(out_dir / "manifest.json", manifest)
    print(f"Generated {generated} Wilga clips in {out_dir}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
