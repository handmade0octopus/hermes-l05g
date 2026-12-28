"""Clean-machine import & side-effect tests for server bridge and wake modules.

Runs a fresh Python subprocess with:
  - blocked imports of wilga, faster_whisper, rhasspywake_raven, pywebrtc_audio, webrtcvad,
  - forbidden open() of token/lock/.env/.hermes paths during import,
  - forbidden mkdir/makedirs and file creation during import,
  - forbidden fcntl.flock and socket.socket creation during import,
  - HOME set to a nonexistent directory and an empty cwd.
"""

from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

SERVER_DIR = str(Path(__file__).resolve().parents[1])


SUBPROCESS_CODE = r'''
import builtins
import fcntl
import io
import os
from pathlib import Path
import queue
import socket
import sys
import tempfile

BLOCKED = {"wilga", "faster_whisper", "rhasspywake_raven", "pywebrtc_audio", "webrtcvad"}


class BlockOptionalImports:
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".", 1)[0] in BLOCKED:
            raise ImportError(f"BLOCKED optional module import attempted: {fullname}")
        return None


sys.meta_path.insert(0, BlockOptionalImports())

importing = True
orig_open = builtins.open
orig_io_open = io.open
orig_mkdir = os.mkdir
orig_makedirs = os.makedirs
orig_os_open = os.open
created_paths = []


def check_path(file):
    s = str(file)
    bad = (
        ("/home/" + "hermes") in s or ".hermes" in s or s.endswith("/token")
        or s.endswith("token") and "token" in s.split("/")[-1]
        or s.endswith("server.lock") or s.endswith(".env")
    )
    if bad:
        raise AssertionError(f"forbidden import-time file open: {s}")


def guarded_open(file, mode="r", *a, **kw):
    if importing:
        check_path(file)
        if any(ch in str(mode) for ch in ("w", "a", "x", "+")):
            created_paths.append(str(file))
            raise AssertionError(f"import-time write open forbidden: {file} mode={mode}")
    return orig_open(file, mode, *a, **kw)


def guarded_io_open(file, mode="r", *a, **kw):
    return guarded_open(file, mode, *a, **kw)


def guarded_mkdir(path, *a, **kw):
    if importing:
        raise AssertionError(f"import-time mkdir forbidden: {path}")
    return orig_mkdir(path, *a, **kw)


def guarded_makedirs(path, *a, **kw):
    if importing:
        raise AssertionError(f"import-time makedirs forbidden: {path}")
    return orig_makedirs(path, *a, **kw)


def guarded_os_open(path, flags, *a, **kw):
    if importing and (flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)):
        raise AssertionError(f"import-time os.open write forbidden: {path}")
    return orig_os_open(path, flags, *a, **kw)


def guarded_flock(*a, **kw):
    raise AssertionError("flock called during import!")


orig_socket = socket.socket


class GuardedSocket(orig_socket):
    def __init__(self, *a, **kw):
        if importing:
            raise AssertionError("socket created during import!")
        super().__init__(*a, **kw)


builtins.open = guarded_open
io.open = guarded_io_open
os.mkdir = guarded_mkdir
os.makedirs = guarded_makedirs
os.open = guarded_os_open
fcntl.flock = guarded_flock
socket.socket = GuardedSocket

import speaker_audio_server as srv
import realtime_whisper_wake as rw
import bridge_config
import raven_wake
from raven_wake import RavenWake
import mic_processing
from mic_processing import WebRTCMicProcessor

importing = False
assert not created_paths, created_paths

assert srv.LIVE_WHISPER is None and srv.WHISPER is None and srv.TTS is None and srv._TTS_BACKEND is None
assert srv.WAKE_ENGINE is None and srv.WAKE_KWS is None and srv.TOKEN == ""
assert srv._GW_SESSION_ID is None and srv._GW_KEY is None
assert isinstance(srv.COMMAND_QUEUE, queue.Queue) and srv.COMMAND_QUEUE.maxsize == 1

# No heavy model/optional backend modules imported at module import time.
for name in ("faster_whisper", "wilga", "tts_backends", "pyopen_kws_wake", "whisper_win_kws_wake", "rhasspywake_raven", "pywebrtc_audio", "webrtcvad"):
    assert name not in sys.modules, f"{name} imported at module load time"

# Nonexistent HOME never created, cwd still empty.
home = Path(os.environ["HOME"])
assert not home.exists(), f"HOME was created during import: {home}"
assert os.listdir(os.getcwd()) == [], f"files created in cwd: {os.listdir(os.getcwd())}"

# Env ASR prompt honored consistently in both modules; defaults have no private names.
os.environ["HERMES_SPEAKER_ASR_PROMPT"] = "CustomPromptMarker Hermes"
assert srv.whisper_asr_kwargs("improved_prompt")["initial_prompt"] == "CustomPromptMarker Hermes"
assert rw.whisper_asr_kwargs("improved_prompt")["initial_prompt"] == "CustomPromptMarker Hermes"
assert rw.asr_initial_prompt("en") == "CustomPromptMarker Hermes"
del os.environ["HERMES_SPEAKER_ASR_PROMPT"]
def_prompt = rw.whisper_asr_kwargs("improved_prompt")["initial_prompt"]
for bad in ("Lachow" + "ice", "Marty" + "na", "bo" + "zena"):
    assert bad not in def_prompt and bad not in bridge_config.PL_ASR_PROMPT

# Monkeypatchable WHISPER and TTS receive float32 numpy and synthesize WAV.
import numpy as np
import wave

class DummyWhisper:
    def __init__(self):
        self.seen = []

    def transcribe(self, arg, **kw):
        assert isinstance(arg, np.ndarray) and arg.dtype == np.float32, type(arg)
        self.seen.append((arg, kw))
        return [type("Seg", (), {"text": " test command"})()], None


tmpd = Path(tempfile.mkdtemp(prefix="clean-import-state-"))
srv.CACHE = tmpd
srv.RESULTS = tmpd / "results"
dw = DummyWhisper()
srv.WHISPER = dw
assert srv.transcribe_command_audio((np.full(1600, 500, dtype="<i2")).tobytes()) == "test command"
assert (tmpd / "last-command.wav").is_file()
assert dw.seen[0][1]["language"] in ("pl", "en")


class DummyTTS:
    def speak(self, text, voice=None):
        return np.zeros(800, dtype=np.float32)


srv._TTS_BACKEND = None
srv.TTS = DummyTTS()
wav_bytes = srv.synthesize("hello")
assert wav_bytes[:4] == b"RIFF" and len(wav_bytes) > 44

# Lazy token resolution through bridge_config env without touching disk.
os.environ["HERMES_SPEAKER_TOKEN"] = "env-bridge-token"
assert bridge_config.read_or_create_token() == "env-bridge-token"
del os.environ["HERMES_SPEAKER_TOKEN"]

print("CLEAN IMPORT SUBPROCESS OK")
'''


def test_clean_subprocess_import_without_optional_packages_or_home(tmp_path):
    nonexist_home = str(tmp_path / "nonexistent-home")
    cwd = tmp_path / "empty-cwd"
    cwd.mkdir()
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": nonexist_home,
        "PYTHONPATH": SERVER_DIR,
        "PYTHONDONTWRITEBYTECODE": "1",
        "TMPDIR": str(tmp_path),
    }
    proc = subprocess.run(
        [sys.executable, "-B", "-c", SUBPROCESS_CODE],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "CLEAN IMPORT SUBPROCESS OK" in proc.stdout
    assert not os.path.exists(nonexist_home)
    assert os.listdir(str(cwd)) == []


def test_lazy_model_imports_ast_and_systemd_placeholders():
    # WhisperModel imported inside init_runtime(), never at module level.
    tree = ast.parse((Path(SERVER_DIR) / "speaker_audio_server.py").read_text(encoding="utf-8"))
    module_level_fw = [
        n for n in tree.body
        if (isinstance(n, ast.ImportFrom) and n.module == "faster_whisper")
        or (isinstance(n, ast.Import) and any(a.name == "faster_whisper" for a in n.names))
        or (isinstance(n, ast.ImportFrom) and n.module == "tts_backends")
    ]
    assert not module_level_fw, "heavy model imports must be lazy inside functions"

    in_text = (Path(SERVER_DIR) / "systemd" / "hermes-speaker-audio.service.in").read_text(encoding="utf-8")
    sh_text = (Path(SERVER_DIR) / "install-service.sh").read_text(encoding="utf-8")
    placeholders = set(re.findall(r"__[A-Z_]+__", in_text))
    mapping_placeholders = set(re.findall(r'"(__[A-Z_]+__)"\s*:', sh_text))
    assert placeholders, "expected placeholders in service template"
    assert placeholders <= mapping_placeholders, placeholders - mapping_placeholders

    # New drop-in examples are English, PII-free, valid systemd fragments, and keep placeholder rule.
    dropin_dir = Path(SERVER_DIR) / "systemd" / "dropins"
    banned = (
        "192." + "168.", "/home/" + "hermes", "glos" + "nik", "/m" + "nt/",
        "Lachow" + "ice", "Marty" + "na",
    )
    for name in (
        "93-gateway-runs-transport.conf.example",
        "94-whisper-last-word-bargein.conf.example",
        "95-whisper-pure-experimental.conf.example",
    ):
        text = (dropin_dir / name).read_text(encoding="utf-8")
        assert "[Service]" in text
        for b in banned:
            assert b not in text, (name, b)
        assert "__" not in text  # no unrendered placeholders in copy-ready examples
