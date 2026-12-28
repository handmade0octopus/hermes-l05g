"""Pluggable text-to-speech backends for the Hermes L05G bridge.

Selected via HERMES_SPEAKER_TTS_BACKEND (default: `wilga` — recommended default):
  wilga    - Wilga TTS via the `wilga` pip package (small CPU model, PL and EN voices).
             Wilga is licensed CC BY-NC 4.0 (non-commercial).
  command  - any external local TTS CLI via subprocess (no shell=True), e.g. Piper,
             eSpeak NG, or our Chatterbox Multilingual adapter (tools/tts_adapters/).
  http     - any OpenAI-compatible TTS HTTP endpoint (`POST .../v1/audio/speech`,
             `{"model", "voice", "input", "response_format": "wav"}`), e.g. Kokoro-FastAPI.

Every backend returns 48 kHz stereo S16_LE WAV bytes, which the L05G speaker
plays on its `hw:0,2` ALSA output device.
"""

from __future__ import annotations

import io
from pathlib import Path
import shlex
import subprocess
import tempfile
import urllib.error
import urllib.request
import wave

import numpy as np

from bridge_config import default_voice


def _resample_channel(samples: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    samples = np.asarray(samples, dtype=np.float64).reshape(-1)
    if src_rate == dst_rate or len(samples) < 2:
        return samples
    duration = len(samples) / float(src_rate)
    new_n = max(1, int(round(duration * dst_rate)))
    old_t = np.arange(len(samples), dtype=np.float64) / float(src_rate)
    new_t = np.linspace(0.0, max(0.0, duration - 1.0 / src_rate), num=new_n, dtype=np.float64)
    return np.interp(new_t, old_t, samples)


def pack_stereo_48k_wav(left: np.ndarray, right: np.ndarray, src_rate: int) -> bytes:
    l48 = _resample_channel(left, src_rate, 48000)
    r48 = _resample_channel(right, src_rate, 48000)
    n = min(len(l48), len(r48))
    inter = np.empty(n * 2, dtype="<i2")
    inter[0::2] = (np.clip(l48[:n], -1.0, 1.0) * 32767.0).astype("<i2")
    inter[1::2] = (np.clip(r48[:n], -1.0, 1.0) * 32767.0).astype("<i2")
    out = io.BytesIO()
    with wave.open(out, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(48000)
        wf.writeframes(inter.tobytes())
    return out.getvalue()


def pcm_bytes_to_float_frames(raw: bytes, sampwidth: int, channels: int) -> np.ndarray:
    """Return shape (n_frames, channels) float64 array in [-1, 1] from raw PCM bytes."""
    if sampwidth == 2:
        data = np.frombuffer(raw[: (len(raw) // 2) * 2], dtype="<i2").astype(np.float64) / 32768.0
    elif sampwidth == 4:
        data = np.frombuffer(raw[: (len(raw) // 4) * 4], dtype="<i4").astype(np.float64) / 2147483648.0
    elif sampwidth == 1:
        data = (np.frombuffer(raw, dtype=np.uint8).astype(np.float64) - 128.0) / 128.0
    else:
        raise ValueError(f"Unsupported PCM sample width {sampwidth} bytes (expected 8/16/32-bit)")
    usable = (len(data) // channels) * channels
    return data[:usable].reshape(-1, channels)


def wav_bytes_to_speaker_wav(wav_data: bytes) -> bytes:
    """Convert arbitrary PCM WAV bytes (any rate/channels/8-16-32 bit) to 48 kHz stereo S16."""
    if not wav_data or len(wav_data) < 44 or wav_data[:4] != b"RIFF":
        raise ValueError("TTS output is not a valid WAV file (missing RIFF header)")
    with wave.open(io.BytesIO(wav_data), "rb") as wf:
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        sr = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    frames = pcm_bytes_to_float_frames(raw, sw, ch)
    if len(frames) == 0:
        raise ValueError("TTS produced an empty WAV")
    left = frames[:, 0]
    right = frames[:, 1] if ch >= 2 else left
    return pack_stereo_48k_wav(left, right, sr)


def wav_file_to_speaker_wav(path: Path) -> bytes:
    return wav_bytes_to_speaker_wav(Path(path).read_bytes())


class WilgaTtsBackend:
    """Recommended default TTS: Wilga via `wilga` pip package (lazy-imported).

    Note: Wilga package and models are CC BY-NC 4.0 (non-commercial). Bit-exact
    conversion matches the original production bridge (24 kHz -> 48 kHz repeat).
    """

    name = "wilga"

    def __init__(self, language: str = "pl", voice: str | None = None, threads: int = 2, tts_obj=None):
        if tts_obj is not None:
            self._tts = tts_obj
        else:
            import wilga  # lazy: not required at all if command/http backend selected
            self._tts = wilga.load(language, threads=threads)
        self.voice = voice or default_voice(language)

    def synthesize(self, text: str) -> bytes:
        samples = np.asarray(self._tts.speak(text, voice=self.voice), dtype=np.float32)
        pcm = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2")
        resampled = np.repeat(pcm, 2)  # Wilga speaks at 24 kHz -> 48 kHz
        stereo = np.column_stack((resampled, resampled)).ravel()
        out = io.BytesIO()
        with wave.open(out, "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(48000)
            wf.writeframes(stereo.tobytes())
        return out.getvalue()


class CommandTtsBackend:
    """Run an external TTS CLI command without a shell and read back its WAV output.

    `command_template` is split with shlex.split() (no shell=True). Placeholders in
    arguments are replaced literally per token:
      {out_wav}   - path of the WAV file the command must write (required to be used)
      {text_file} - path of a temporary UTF-8 text file containing the text
      {text}      - the text itself as a single argv element (shell metacharacters inert)
    If neither {text} nor {text_file} appears, `text` is piped to the command's stdin.
    """

    name = "command"

    def __init__(self, command_template: str, timeout: float = 60.0):
        if not command_template or not command_template.strip():
            raise ValueError("command TTS backend needs a non-empty HERMES_SPEAKER_TTS_COMMAND")
        self._template_tokens = shlex.split(command_template)
        if not self._template_tokens:
            raise ValueError("HERMES_SPEAKER_TTS_COMMAND parsed to an empty argv")
        self.timeout = float(timeout)

    def synthesize(self, text: str) -> bytes:
        with tempfile.TemporaryDirectory(prefix="hermes-tts-") as tmpdir:
            tmp = Path(tmpdir)
            out_wav = tmp / "output.wav"
            text_file = tmp / "input.txt"
            text_file.write_text(text, encoding="utf-8")
            has_text_token = any("{text}" in tok or "{text_file}" in tok for tok in self._template_tokens)
            argv = [
                tok.replace("{out_wav}", str(out_wav))
                .replace("{text_file}", str(text_file))
                .replace("{text}", text)
                for tok in self._template_tokens
            ]
            stdin_data = None if has_text_token else text.encode("utf-8")
            try:
                proc = subprocess.run(
                    argv, input=stdin_data, capture_output=True, timeout=self.timeout, check=False
                )
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(f"TTS command timed out after {self.timeout:g}s: {argv[0]}") from exc
            except FileNotFoundError as exc:
                raise RuntimeError(f"TTS command executable not found: {argv[0]}") from exc
            stderr_tail = (proc.stderr or b"").decode("utf-8", "replace").strip()[-500:]
            if proc.returncode != 0:
                raise RuntimeError(f"TTS command exited with {proc.returncode}: {stderr_tail}")
            if not out_wav.is_file() or out_wav.stat().st_size < 44:
                raise RuntimeError(
                    f"TTS command did not write a WAV file to {out_wav.name} "
                    f"(make sure it uses {{out_wav}} or --output_file). stderr: {stderr_tail}"
                )
            return wav_file_to_speaker_wav(out_wav)


class HttpTtsBackend:
    """OpenAI-compatible HTTP TTS endpoint (`POST .../v1/audio/speech`, format wav)."""

    name = "http"

    def __init__(
        self,
        url: str,
        voice: str,
        model: str | None = None,
        api_key: str | None = None,
        timeout: float = 60.0,
        speed: float | None = None,
    ):
        if not url:
            raise ValueError("http TTS backend needs HERMES_SPEAKER_TTS_URL (e.g. http://127.0.0.1:8880/v1/audio/speech)")
        self.url = url
        self.voice = voice
        self.model = model
        self.api_key = api_key
        self.timeout = float(timeout)
        self.speed = speed

    def synthesize(self, text: str) -> bytes:
        import json
        payload: dict = {"input": text, "voice": self.voice, "response_format": "wav"}
        if self.model:
            payload["model"] = self.model
        if self.speed is not None:
            payload["speed"] = self.speed
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(self.url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = resp.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise RuntimeError(f"TTS HTTP {exc.code} from {self.url}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"TTS HTTP unreachable at {self.url}: {exc.reason}") from exc
        return wav_bytes_to_speaker_wav(data)


def build_tts_backend(env=None):
    """Factory from environment variables (defaults to recommended `wilga`)."""
    import os
    e = env if env is not None else os.environ
    kind = (e.get("HERMES_SPEAKER_TTS_BACKEND") or "wilga").strip().lower()
    if kind == "wilga":
        lang = e.get("HERMES_SPEAKER_TTS_LANG") or e.get("HERMES_SPEAKER_WAKE_LANGUAGE") or "pl"
        return WilgaTtsBackend(
            language=lang,
            voice=e.get("HERMES_SPEAKER_VOICE") or default_voice(lang),
            threads=int(e.get("HERMES_SPEAKER_TTS_THREADS", "2")),
        )
    if kind == "command":
        return CommandTtsBackend(
            e.get("HERMES_SPEAKER_TTS_COMMAND", ""),
            timeout=float(e.get("HERMES_SPEAKER_TTS_COMMAND_TIMEOUT", e.get("HERMES_SPEAKER_TTS_TIMEOUT", "60"))),
        )
    if kind == "http":
        return HttpTtsBackend(
            url=(e.get("HERMES_SPEAKER_TTS_URL") or "").strip(),
            voice=e.get("HERMES_SPEAKER_VOICE") or "af_heart",
            model=(e.get("HERMES_SPEAKER_TTS_MODEL") or "").strip() or None,
            api_key=(e.get("HERMES_SPEAKER_TTS_API_KEY") or "").strip() or None,
            timeout=float(e.get("HERMES_SPEAKER_TTS_TIMEOUT", "60")),
            speed=float(e["HERMES_SPEAKER_TTS_SPEED"]) if e.get("HERMES_SPEAKER_TTS_SPEED") else None,
        )
    raise ValueError(f"Unknown HERMES_SPEAKER_TTS_BACKEND={kind!r} (expected wilga, command or http)")
