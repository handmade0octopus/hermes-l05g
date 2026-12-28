"""Tests for pluggable TTS backends and the Chatterbox CLI adapter (offline)."""

from __future__ import annotations

import http.server
import importlib.util
import io
import json
from pathlib import Path
import sys
import threading
import wave

import numpy as np
import pytest

from tts_backends import (
    CommandTtsBackend,
    HttpTtsBackend,
    WilgaTtsBackend,
    build_tts_backend,
    wav_bytes_to_speaker_wav,
)


def make_wav_bytes(samples: np.ndarray, rate=24000, channels=1, width=2) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(width)
        wf.setframerate(rate)
        if width == 2:
            data = (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2")
        elif width == 4:
            data = (np.clip(samples, -1.0, 1.0) * 2147483647).astype("<i4")
        wf.writeframes(data.tobytes())
    return buf.getvalue()


def read_wav_params(data: bytes):
    with wave.open(io.BytesIO(data), "rb") as wf:
        return wf.getnchannels(), wf.getsampwidth(), wf.getframerate(), np.frombuffer(wf.readframes(wf.getnframes()), dtype="<i2")


def test_wav_conversion_mono_and_stereo_to_48k():
    t = np.arange(24000) / 24000.0
    mono = (0.5 * np.sin(2 * np.pi * 200 * t)).astype(np.float64)
    out = wav_bytes_to_speaker_wav(make_wav_bytes(mono, rate=24000, channels=1))
    ch, sw, sr, pcm = read_wav_params(out)
    assert (ch, sw, sr) == (2, 2, 48000)
    assert len(pcm) == 48000 * 2
    left, right = pcm[0::2], pcm[1::2]
    np.testing.assert_array_equal(left, right)  # mono duplicated
    assert abs(int(np.max(np.abs(left))) - 16383) < 50

    # Stereo L/R preserved separately (never averaged).
    lr = np.column_stack([np.full(24000, 0.5), np.full(24000, -0.5)]).ravel()
    out2 = wav_bytes_to_speaker_wav(make_wav_bytes(lr, rate=24000, channels=2))
    _, _, _, pcm2 = read_wav_params(out2)
    assert np.allclose(pcm2[0::2], 16383, atol=2)
    assert np.allclose(pcm2[1::2], -16384, atol=2)


def test_wav_conversion_rejects_non_wav():
    with pytest.raises(ValueError, match="RIFF"):
        wav_bytes_to_speaker_wav(b"ID3\x03\x00mp3-not-wav-data" * 10)


def test_wilga_backend_matches_production_math_without_importing_wilga():
    class FakeWilga:
        def speak(self, text, voice=None):
            assert voice == "marta"
            return np.array([0.1, -0.2, 0.3, -0.4], dtype=np.float32)

    b = WilgaTtsBackend(voice="marta", tts_obj=FakeWilga())
    out = b.synthesize("test")
    ch, sw, sr, pcm = read_wav_params(out)
    assert (ch, sw, sr) == (2, 2, 48000)
    expected = (np.array([0.1, -0.2, 0.3, -0.4], dtype=np.float32) * 32767.0).astype("<i2")
    expected = np.column_stack([np.repeat(expected, 2), np.repeat(expected, 2)]).ravel()
    np.testing.assert_array_equal(pcm, expected)


FAKE_TTS_SCRIPT = r"""
import sys, math, wave
args = sys.argv[1:]
if "--file" in args:
    txt = open(args[args.index("--file") + 1], encoding="utf-8").read()
else:
    txt = sys.stdin.read()
out = args[args.index("-o") + 1]
n = max(220, len(txt) * 20)
samples = [int(8000 * math.sin(2 * math.pi * 220 * i / 22050)) for i in range(n)]
import struct
pcm = b"".join(struct.pack("<h", s) for s in samples)
with wave.open(out, "wb") as wf:
    wf.setnchannels(1)
    wf.setsampwidth(2)
    wf.setframerate(22050)
    wf.writeframes(pcm)
"""


def test_command_backend_stdin_and_text_file(tmp_path):
    script = tmp_path / "fake_tts.py"
    script.write_text(FAKE_TTS_SCRIPT)
    cmd_stdin = f"{sys.executable} {script} -o {{out_wav}}"
    b1 = CommandTtsBackend(cmd_stdin, timeout=10)
    out1 = b1.synthesize("Dzien dobry test")
    assert read_wav_params(out1)[:3] == (2, 2, 48000)

    cmd_file = f"{sys.executable} {script} --file {{text_file}} -o {{out_wav}}"
    b2 = CommandTtsBackend(cmd_file, timeout=10)
    out2 = b2.synthesize("Dzien dobry test")
    assert len(out2) == len(out1)  # deterministic synthesis from same text


def test_command_backend_never_executes_shell_metacharacters(tmp_path):
    script = tmp_path / "fake_tts.py"
    script.write_text(FAKE_TTS_SCRIPT)
    canary1 = tmp_path / "pwn_stdin"
    canary2 = tmp_path / "pwn_argv"
    evil = f"$(touch {canary1}); touch {canary2}; `touch {canary2}`"
    b_stdin = CommandTtsBackend(f"{sys.executable} {script} -o {{out_wav}}", timeout=10)
    b_stdin.synthesize(evil)
    assert not canary1.exists() and not canary2.exists()
    b_argv = CommandTtsBackend(f"{sys.executable} {script} -o {{out_wav}} --ignored {{text}}", timeout=10)
    # fake script ignores extra tokens, receives literal text via argv
    try:
        b_argv.synthesize(evil)
    except Exception:
        pass  # script might or might not care; security assertion is on canary files
    assert not canary1.exists() and not canary2.exists()


def test_command_backend_error_paths(tmp_path):
    fail_script = tmp_path / "fail.py"
    fail_script.write_text("import sys; sys.stderr.write('boom-reason'); sys.exit(3)")
    with pytest.raises(RuntimeError, match="boom-reason"):
        CommandTtsBackend(f"{sys.executable} {fail_script} -o {{out_wav}}").synthesize("hi")

    quiet_script = tmp_path / "quiet.py"
    quiet_script.write_text("import sys; sys.exit(0)")
    with pytest.raises(RuntimeError, match="did not write a WAV"):
        CommandTtsBackend(f"{sys.executable} {quiet_script} -o {{out_wav}}").synthesize("hi")

    slow_script = tmp_path / "slow.py"
    slow_script.write_text("import time; time.sleep(3)")
    with pytest.raises(RuntimeError, match="timed out"):
        CommandTtsBackend(f"{sys.executable} {slow_script} -o {{out_wav}}", timeout=0.3).synthesize("hi")

    missing_bin = CommandTtsBackend("/nonexistent/binary/xyz {out_wav}")
    with pytest.raises(RuntimeError, match="not found"):
        missing_bin.synthesize("hi")


class _FakeOpenAITtsHandler(http.server.BaseHTTPRequestHandler):
    received = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(n))
        self.received.append((self.path, payload, self.headers.get("Authorization")))
        if self.path == "/fail":
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"server exploded")
            return
        if payload.get("input") == "BADMP3":
            body = b"ID3\x00mp3-bytes-not-wav" * 10
        else:
            body = make_wav_bytes(np.full(2400, 0.2), rate=24000, channels=1)
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def fake_http_tts():
    _FakeOpenAITtsHandler.received = []
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeOpenAITtsHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    yield base, _FakeOpenAITtsHandler.received
    srv.shutdown()
    srv.server_close()


def test_http_tts_backend_openai_compatible(fake_http_tts):
    base, received = fake_http_tts
    b = HttpTtsBackend(f"{base}/v1/audio/speech", voice="af_heart", model="kokoro", api_key="tok-123")
    out = b.synthesize("Hello Hermes")
    assert read_wav_params(out)[:3] == (2, 2, 48000)
    path, payload, auth = received[-1]
    assert path == "/v1/audio/speech"
    assert payload == {"input": "Hello Hermes", "voice": "af_heart", "response_format": "wav", "model": "kokoro"}
    assert auth == "Bearer tok-123"

    with pytest.raises(RuntimeError, match="TTS HTTP 500"):
        HttpTtsBackend(f"{base}/fail", voice="v").synthesize("hi")
    with pytest.raises(ValueError, match="RIFF"):
        HttpTtsBackend(f"{base}/v1/audio/speech", voice="v").synthesize("BADMP3")


def test_factory_builds_backends(monkeypatch):
    sentinel = object()

    class DummyWilga:
        def __init__(self, language="pl", voice=None, threads=2):
            self.language, self.voice, self.threads = language, voice, threads

    monkeypatch.setattr("tts_backends.WilgaTtsBackend", DummyWilga)
    w = build_tts_backend({"HERMES_SPEAKER_TTS_BACKEND": "wilga", "HERMES_SPEAKER_TTS_LANG": "en"})
    assert isinstance(w, DummyWilga) and w.voice == "emma" and w.language == "en"

    c = build_tts_backend({"HERMES_SPEAKER_TTS_BACKEND": "command", "HERMES_SPEAKER_TTS_COMMAND": "echo {out_wav}"})
    assert isinstance(c, CommandTtsBackend)
    h = build_tts_backend({"HERMES_SPEAKER_TTS_BACKEND": "http", "HERMES_SPEAKER_TTS_URL": "http://127.0.0.1:8880/v1/audio/speech"})
    assert isinstance(h, HttpTtsBackend) and h.voice == "af_heart"
    with pytest.raises(ValueError, match="Unknown HERMES_SPEAKER_TTS_BACKEND"):
        build_tts_backend({"HERMES_SPEAKER_TTS_BACKEND": "bogus"})


def _load_chatterbox_module():
    path = Path(__file__).resolve().parents[2] / "tools" / "tts_adapters" / "chatterbox_tts.py"
    spec = importlib.util.spec_from_file_location("chatterbox_tts_adapter", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_chatterbox_adapter_with_fake_model(tmp_path):
    mod = _load_chatterbox_module()
    seen = {}

    class FakeModel:
        sr = 24000

        def generate(self, text, **kwargs):
            seen["text"] = text
            seen["kwargs"] = kwargs
            return np.array([[0.1, -0.2, 0.3, 0.4]])  # (1, N) tensor shape

    out_wav = tmp_path / "out.wav"
    rc = mod.main([str(out_wav), "--text", "Czesc swiecie", "--language", "pl"], model_override=FakeModel())
    assert rc == 0
    with wave.open(str(out_wav)) as wf:
        assert (wf.getnchannels(), wf.getsampwidth(), wf.getframerate()) == (1, 2, 24000)
        vals = np.frombuffer(wf.readframes(wf.getnframes()), dtype="<i2")
        np.testing.assert_allclose(vals, [3276, -6553, 9830, 13106], atol=2)
    assert seen["text"] == "Czesc swiecie" and seen["kwargs"] == {"language_id": "pl"}

    # Text file input + voice prompt + English
    tf = tmp_path / "in.txt"
    tf.write_text("Hello there\n", encoding="utf-8")
    rc = mod.main([str(out_wav), "--text-file", str(tf), "--language", "en", "--voice-prompt", "/tmp/ref.wav"], model_override=FakeModel())
    assert rc == 0
    assert seen["kwargs"] == {"language_id": "en", "audio_prompt_path": "/tmp/ref.wav"}

    # Empty text -> exit 2
    assert mod.main([str(out_wav), "--text", "   "], model_override=FakeModel()) == 2
