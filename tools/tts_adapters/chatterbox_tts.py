#!/usr/bin/env python3
"""CLI adapter for Chatterbox Multilingual TTS (MIT, supports Polish `pl` and English `en`).

Used with the bridge's `command` TTS backend:
  HERMES_SPEAKER_TTS_BACKEND=command
  HERMES_SPEAKER_TTS_COMMAND="python /abs/path/to/chatterbox_tts.py {out_wav} --text-file {text_file} --language pl"

Upstream model: ResembleAI/chatterbox (MIT code and weights; Chatterbox Multilingual
supports 23 languages including `pl` and `en`). Upstream repository notes it was
archived as research in August 2026 (unmaintained, still MIT). Install upstream
package separately (e.g. `pip install chatterbox-tts` in a dedicated venv) and pass
that venv's python interpreter in HERMES_SPEAKER_TTS_COMMAND.

Text comes from --text-file, --text, or stdin. Writes a 16-bit mono PCM WAV at the
model's native sample rate to `out_wav` (the bridge converts it to 48 kHz stereo).
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
import wave

import numpy as np


def load_chatterbox_model(device: str = "cuda", t3_model: str = "v3"):
    from chatterbox.mtl_tts import ChatterboxMultilingualTTS

    if t3_model:
        return ChatterboxMultilingualTTS.from_pretrained(device=device, t3_model=t3_model)
    return ChatterboxMultilingualTTS.from_pretrained(device=device)


def write_mono_wav(path: Path, audio: np.ndarray, sample_rate: int) -> None:
    arr = np.asarray(audio, dtype=np.float32).squeeze()
    if arr.ndim != 1:
        raise ValueError(f"Expected 1-D mono audio after squeeze, got shape {arr.shape}")
    pcm = (np.clip(arr, -1.0, 1.0) * 32767.0).astype("<i2")
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(pcm.tobytes())


def main(argv: list[str] | None = None, model_override=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("out_wav", help="Output WAV file path (pass bridge placeholder {out_wav})")
    src = parser.add_mutually_exclusive_group()
    src.add_argument("--text-file", help="UTF-8 text file path (pass bridge placeholder {text_file})")
    src.add_argument("--text", help="Literal text to synthesize")
    parser.add_argument("--language", default="pl", help="Chatterbox language_id, e.g. pl or en (default: pl)")
    parser.add_argument("--device", default="cuda", help="Torch device: cuda (recommended) or cpu (default: cuda)")
    parser.add_argument("--t3-model", default="v3", help="Multilingual checkpoint selector: v3 (default) or v2; empty string omits")
    parser.add_argument("--voice-prompt", default="", help="Optional reference WAV path for voice cloning")
    args = parser.parse_args(argv)

    if args.text_file:
        text = Path(args.text_file).read_text(encoding="utf-8").strip()
    elif args.text is not None:
        text = args.text.strip()
    else:
        text = sys.stdin.read().strip()
    if not text:
        print("Empty text for TTS", file=sys.stderr)
        return 2

    model = model_override if model_override is not None else load_chatterbox_model(args.device, args.t3_model)
    kwargs = {"language_id": args.language}
    if args.voice_prompt:
        kwargs["audio_prompt_path"] = args.voice_prompt
    wav_tensor = model.generate(text, **kwargs)
    audio = wav_tensor.detach().cpu().numpy() if hasattr(wav_tensor, "detach") else np.asarray(wav_tensor)
    write_mono_wav(Path(args.out_wav), audio, int(model.sr))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
