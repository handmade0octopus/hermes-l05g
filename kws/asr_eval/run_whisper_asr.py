#!/usr/bin/env python3
"""Run faster-whisper offline on ASR benchmark sets and save transcripts + per-clip timing.

Presets:
  bridge          : language='pl', beam_size=1, vad_filter=False, condition_on_previous_text=False
                    (fast preset used for in-session sliding-window ASR).
  beam1_vad       : bridge + vad_filter=True, no_speech_threshold=0.6, hallucination_silence_threshold=1.5.
  improved        : beam_size=5, vad_filter=True, condition_on_previous_text=False, no_speech/hallucination thresholds.
  improved_prompt : improved + Polish home-assistant `initial_prompt`.

Default `initial_prompt` is a generic Polish assistant prompt (functional string) with no
private room lists or personal names; override it with `--prompt` or env `HERMES_SPEAKER_ASR_PROMPT`.

Example:
  python kws/asr_eval/run_whisper_asr.py --data-dir asr_eval_data --tag turbo_int8_improved_prompt \
      --model mobiuslabsgmbh/faster-whisper-large-v3-turbo --device cuda --compute int8 \
      --preset improved_prompt --out asr_eval_results/whisper_turbo_int8_improved_prompt.json
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import time

HA_PROMPT = "Hermes, domowy asystent. Światło, jasność w procentach, temperatura, minutnik, stoper, włącz światło, wyłącz światło."
DEFAULT_MODEL = "mobiuslabsgmbh/faster-whisper-large-v3-turbo"


def build_decode_kwargs(preset: str, language: str = "pl", prompt: str | None = None) -> dict:
    """Return faster-whisper `transcribe` keyword arguments for a named preset."""
    if preset == "bridge":
        kw = dict(beam_size=1, vad_filter=False, condition_on_previous_text=False)
    elif preset == "beam1_vad":
        kw = dict(beam_size=1, vad_filter=True, condition_on_previous_text=False,
                  no_speech_threshold=0.6, hallucination_silence_threshold=1.5)
    elif preset == "improved":
        kw = dict(beam_size=5, vad_filter=True, condition_on_previous_text=False,
                  no_speech_threshold=0.6, hallucination_silence_threshold=1.5)
    elif preset == "improved_prompt":
        kw = dict(beam_size=5, vad_filter=True, condition_on_previous_text=False,
                  no_speech_threshold=0.6, hallucination_silence_threshold=1.5)
        kw["initial_prompt"] = prompt if prompt is not None else HA_PROMPT
    else:
        raise ValueError(f"Unknown preset: {preset!r}")
    kw["language"] = language
    return kw


def read_wav_mono_16k_float32(path: str) -> np.ndarray:
    """Read 16 kHz mono 16-bit PCM WAV to float32 via stdlib `wave` (no PyAV dependency)."""
    import wave

    import numpy as np

    with wave.open(str(path), "rb") as wf:
        if wf.getnchannels() != 1 or wf.getframerate() != 16000 or wf.getsampwidth() != 2 or wf.getcomptype() != "NONE":
            raise ValueError(f"Expected 16 kHz mono 16-bit PCM WAV: {path}")
        pcm = np.frombuffer(wf.readframes(wf.getnframes()), dtype="<i2")
    return (pcm.astype(np.float32) / np.float32(32768.0)).copy()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Run faster-whisper on an ASR benchmark directory")
    ap.add_argument("--data-dir", type=Path, default=Path(os.environ.get("HERMES_ASR_EVAL_DATA_DIR", "asr_eval_data")), help="Benchmark dir with manifest.json (default: env HERMES_ASR_EVAL_DATA_DIR or ./asr_eval_data)")
    ap.add_argument("--tag", required=True, help="Run tag recorded in output JSON")
    ap.add_argument("--model", default=DEFAULT_MODEL, help="faster-whisper HF repo id or local model dir (default: %(default)s)")
    ap.add_argument("--compute", default="int8", help="CTranslate2 compute_type (default: int8)")
    ap.add_argument("--device", default="cuda", help="Device: cuda or cpu (default: cuda)")
    ap.add_argument("--cpu-threads", type=int, default=2, help="CPU threads for CTranslate2 (default: 2)")
    ap.add_argument("--preset", choices=("bridge", "improved", "improved_prompt", "beam1_vad"), default="bridge")
    ap.add_argument("--language", default="pl", help="ASR language code (default: pl)")
    ap.add_argument("--prompt", default=None, help="Override initial_prompt for improved_prompt preset (also via HERMES_SPEAKER_ASR_PROMPT env)")
    ap.add_argument("--groups", default="fleurs_clean,fleurs_far,cmd_clean,cmd_far,noise", help="Comma-separated manifest groups to evaluate")
    ap.add_argument("--max-per-group", type=int, default=0, help="Limit clips per group (0 = all clips in group)")
    ap.add_argument("--out", type=Path, required=True, help="Output JSON path (updated after each group)")
    args = ap.parse_args(argv)

    manifest_path = args.data_dir / "manifest.json"
    if not manifest_path.is_file():
        ap.error(f"Benchmark manifest not found: {manifest_path} (run build_asr_data.py first)")

    prompt = args.prompt if args.prompt is not None else os.environ.get("HERMES_SPEAKER_ASR_PROMPT", HA_PROMPT)
    kw = build_decode_kwargs(args.preset, language=args.language, prompt=prompt)

    from faster_whisper import WhisperModel

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    model = WhisperModel(args.model, device=args.device, compute_type=args.compute, cpu_threads=args.cpu_threads)

    out_items = []
    for group in [g.strip() for g in args.groups.split(",") if g.strip()]:
        if group not in manifest:
            ap.error(f"Group {group!r} not present in {manifest_path} (available: {sorted(manifest.keys())})")
        items = manifest[group][: args.max_per_group] if args.max_per_group > 0 else manifest[group]
        t0 = time.time()
        for it in items:
            ts = time.time()
            # Pass decoded numpy samples to transcribe (uses standard mel pad_or_trim internally)
            # so file-path decoding does not depend on PyAV version compatibility.
            samples = read_wav_mono_16k_float32(it["wav"])
            segs, _info = model.transcribe(samples, **kw)
            text = "".join(s.text for s in segs).strip()
            dt = time.time() - ts
            out_items.append({
                "group": group, "id": it["id"], "ref": it["ref"], "hyp": text, "time_s": round(dt, 3),
            })
        print(f"[{args.tag}] {group}: {len(items)} clips in {time.time() - t0:.1f}s", flush=True)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps({
            "tag": args.tag, "model": args.model, "compute": args.compute, "device": args.device,
            "preset": args.preset, "language": args.language, "items": out_items,
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
