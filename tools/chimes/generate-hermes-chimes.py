#!/usr/bin/env python3
"""Synthesize the five Hermes L05G notification chimes as pure sine tones.

The output files are 48 kHz, stereo, 16-bit signed little-endian PCM WAV files
with a 44-byte RIFF/WAVE header and dual-mono samples (left == right). Every
note uses a 15 ms linear fade-in and a 50 ms linear fade-out to avoid clicks.

These are synthesized tones, not speech recordings. Running this script with
default parameters reproduces the committed files in assets/ byte for byte.
"""

import argparse
import math
from pathlib import Path
import struct
import wave

RATE = 48000
CHANNELS = 2
SAMPLE_WIDTH_BYTES = 2

# name -> (notes as (frequency_hz, duration_seconds) list, amplitude as fraction of full scale)
# A frequency of 0 Hz produces silence (used as an inter-note gap).
CHIMES = [
    ("chime-armed.wav", [(660, 0.12), (0, 0.035), (880, 0.18)], 0.18),
    ("chime-accepted.wav", [(784, 0.10), (0, 0.025), (988, 0.10), (0, 0.025), (1318, 0.22)], 0.18),
    ("chime-followup.wav", [(880, 0.12), (0, 0.035), (660, 0.18)], 0.18),
    ("chime-timeout.wav", [(660, 0.12), (0, 0.035), (440, 0.20)], 0.18),
    ("chime-session.wav", [(660, 0.12), (0, 0.035), (880, 0.18)], 0.045),
]


def synthesize(notes, amplitude=0.18):
    """Return complete WAV file bytes for a sequence of (frequency_hz, duration_s) notes."""
    frames = bytearray()
    for frequency, duration in notes:
        count = int(RATE * duration)
        for i in range(count):
            envelope = min(1.0, i / (RATE * 0.015), (count - i) / (RATE * 0.05))
            value = int(32767 * amplitude * envelope * math.sin(2 * math.pi * frequency * i / RATE))
            frames += struct.pack("<hh", value, value)
    return bytes(frames)


def write_wav(path, frames):
    """Write raw stereo S16_LE frame bytes as a canonical WAV file."""
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(CHANNELS)
        wav.setsampwidth(SAMPLE_WIDTH_BYTES)
        wav.setframerate(RATE)
        wav.writeframes(frames)
    frame_count = len(frames) // (CHANNELS * SAMPLE_WIDTH_BYTES)
    duration = frame_count / RATE
    print(f"{path}: {RATE} Hz, {CHANNELS} ch, 16-bit PCM, {frame_count} frames ({duration:.3f} s)")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "output_dir",
        nargs="?",
        default="./assets",
        help="Output directory for the generated WAV files (default: ./assets)",
    )
    args = parser.parse_args()

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    for name, notes, amplitude in CHIMES:
        write_wav(out_dir / name, synthesize(notes, amplitude))


if __name__ == "__main__":
    main()
