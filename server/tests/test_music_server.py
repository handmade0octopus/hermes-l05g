#!/usr/bin/env python3
"""Offline unit tests for music_server.py HTTP/volume API and music.py CLI.

All tests run purely on loopback with ephemeral ports and mocked speaker/subprocess
transports. No real audio, no real yt-dlp/ffmpeg network streams, no SSH, no LAN
addresses and no files created outside pytest's tmp_path.
"""

from __future__ import annotations

import http.client
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import music_server as ms  # noqa: E402
import music as cli  # noqa: E402

# Capture original implementations before autouse safety stubs replace them.
_REAL_YTDLP_JSON = ms.ytdlp_json
_REAL_RESOLVE_YT = ms.resolve_youtube_stream
_REAL_SPAWN_FFMPEG = ms.MusicService._spawn_ffmpeg
TOKEN = "test-token"


@pytest.fixture(autouse=True)
def music_isolation(tmp_path, monkeypatch):
    """Hermetic env/token state for standalone and full-suite runs alike."""
    for key in list(os.environ):
        if key.startswith(("HERMES_MUSIC_", "HERMES_SPEAKER_")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HERMES_SPEAKER_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HERMES_SPEAKER_IP", "127.0.0.1")
    monkeypatch.setattr(ms, "TOKEN", TOKEN)
    monkeypatch.setattr(ms, "_TOKEN_CACHE", {})
    monkeypatch.setattr(ms, "SERVICE", None)

    def _forbid_external(*args, **kwargs):
        raise AssertionError("Real yt-dlp / stream resolution is forbidden in unit tests")

    def _forbid_ffmpeg(self, track, offset):
        raise AssertionError("Real ffmpeg spawn is forbidden in unit tests")

    monkeypatch.setattr(ms, "ytdlp_json", _forbid_external)
    monkeypatch.setattr(ms, "resolve_youtube_stream", _forbid_external)
    monkeypatch.setattr(ms.MusicService, "_spawn_ffmpeg", _forbid_ffmpeg)
    yield tmp_path


def _http_req(port: int, method: str, path: str, body=None, raw_body: bytes | None = None,
              token: str | None = TOKEN, extra_headers: dict | None = None):
    headers = dict(extra_headers or {})
    data = None
    if raw_body is not None:
        data = raw_body
        headers.setdefault("Content-Type", "application/json")
    elif body is not None:
        data = json.dumps(body).encode("utf-8")
        headers.setdefault("Content-Type", "application/json")
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    try:
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            parsed = {"raw": raw.decode("utf-8", errors="replace")}
        return resp.status, parsed
    finally:
        conn.close()


class MockSpeakerArbiter:
    """Software model of music-control.sh + C++ daemon volume arbitration."""

    def __init__(self):
        self.online = True
        self.music_volume = 20
        self.volume_state = "AUTO"  # voice volume-state ("AUTO" or numeric string)
        self.manual_volume = 60
        self.auto_target = 50
        self.music_active = False
        self.voice_active = False
        self.muted = False
        self.voice_gen = 0
        self.calls: list[str] = []
        self.short_status = True

    @staticmethod
    def snap10(v: int) -> int:
        return max(0, min(100, ((int(v) + 5) // 10) * 10))

    def voice_volume(self) -> int:
        return self.auto_target if self.volume_state == "AUTO" else self.manual_volume

    def source(self) -> str:
        if self.voice_active:
            return "VOICE"
        return "MUSIC" if self.music_active else "IDLE"

    def voice_mode(self) -> str:
        return "AUTO" if self.volume_state == "AUTO" else "MANUAL"

    def daemon_status(self) -> str:
        return (
            f"OK muted={1 if self.muted else 0} mode={self.volume_state} auto_target={self.auto_target} "
            f"source={self.source()} music_active={1 if self.music_active else 0} "
            f"voice={1 if self.voice_active else 0} music_volume={self.music_volume} "
            f"voice_volume={self.voice_volume()} manual_volume={self.manual_volume} "
            f"voice_mode={self.voice_mode()} voice_gen={self.voice_gen} dac={self.music_volume if self.music_active and not self.voice_active else self.voice_volume()}"
        )

    def ctrl_status(self) -> str:
        if not self.short_status:
            return self.daemon_status()
        return (
            f"aplay_alive={1 if self.music_active and not self.voice_active else 0} "
            f"pcm_state=RUNNING music_volume={self.music_volume} source={self.source()} "
            f"voice={1 if self.voice_active else 0} music_active={1 if self.music_active else 0} deferred=0"
        )

    def handle(self, cmd: str) -> str:
        self.calls.append(cmd)
        if not self.online:
            return "error: ConnectionRefusedError"
        parts = cmd.split()
        if not parts:
            return "err empty"
        p0 = parts[0]
        if p0 == "STATUS":
            return self.ctrl_status()
        if p0 == "VOLSTATUS":
            return self.daemon_status()
        if p0 == "MVOL":
            sub = parts[1] if len(parts) > 1 else "GET"
            if sub == "SET":
                self.music_volume = int(parts[2])
            elif sub == "UP":
                self.music_volume = min(100, self.music_volume + 10)
            elif sub == "DOWN":
                self.music_volume = max(0, self.music_volume - 10)
            return self.daemon_status()
        if p0 == "VVOL":
            sub = parts[1] if len(parts) > 1 else "GET"
            if sub == "AUTO":
                self.volume_state = "AUTO"
            elif sub == "SET":
                self.manual_volume = self.snap10(int(parts[2]))
                self.volume_state = str(self.manual_volume)
            elif sub == "UP":
                self.manual_volume = min(100, self.manual_volume + 10)
                self.volume_state = str(self.manual_volume)
            elif sub == "DOWN":
                self.manual_volume = max(0, self.manual_volume - 10)
                self.volume_state = str(self.manual_volume)
            return self.daemon_status()
        return f"error: unknown {cmd}"


@pytest.fixture
def http_stack(music_isolation, monkeypatch):
    """Factory for MusicService + MusicHTTPServer pairs with strict cleanup."""
    services = []
    httpds = []
    speakers = []

    def make_stack(speaker: MockSpeakerArbiter | None = None):
        spk = speaker or MockSpeakerArbiter()
        speakers.append(spk)
        monkeypatch.setattr(ms, "speaker_cmd", spk.handle)
        svc = ms.MusicService(host="127.0.0.1", port=0)
        svc.deferred_retry_interval = 999.0
        svc._last_deferred_retry = time.monotonic()
        services.append(svc)
        httpd = ms.MusicHTTPServer(("127.0.0.1", 0), ms.Handler)
        httpd.service = svc  # Handler uses httpd.service; global SERVICE stays None
        httpds.append(httpd)
        t = threading.Thread(target=httpd.serve_forever, name="test-httpd", daemon=True)
        t.start()
        httpd._test_thread = t
        port = httpd.server_address[1]
        return svc, spk, port

    yield make_stack

    for httpd in httpds:
        try:
            httpd.shutdown()
        except Exception:
            pass
        httpd.server_close()
        t = getattr(httpd, "_test_thread", None)
        if t is not None:
            t.join(timeout=2.0)
        assert t is None or not t.is_alive(), "HTTP server thread did not terminate"
    for svc in services:
        svc.close()
    for svc in services:
        assert not svc._accept_thread.is_alive(), "PCM accept thread leaked"
        assert not svc._worker_thread.is_alive(), "Music worker thread leaked"
        assert svc.pcm_server.fileno() == -1, "PCM listening socket still open"


# ---------------------------------------------------------------------------
# Clean import & configuration helpers
# ---------------------------------------------------------------------------

def test_clean_import_no_sockets_files_or_env_reads(tmp_path):
    cwd = tmp_path / "child-cwd"
    cwd.mkdir()
    nonexistent_home = str(tmp_path / "does-not-exist-home")
    child_code = r"""
import builtins
import os
import socket

orig_socket = socket.socket
orig_create_conn = socket.create_connection
orig_open = builtins.open
opened = []

class GuardedSocket(orig_socket):
    def __init__(self, *a, **kw):
        raise AssertionError("socket.socket instantiated during module import!")

def forbidden_conn(*a, **kw):
    raise AssertionError("socket.create_connection called during module import!")

def guarded_open(file, mode="r", *a, **kw):
    s = str(file)
    if any(x in s for x in ("token", ".hermes", "nonexistent")):
        opened.append(s)
        raise AssertionError(f"file open during import: {s}")
    return orig_open(file, mode, *a, **kw)

socket.socket = GuardedSocket
socket.create_connection = forbidden_conn
builtins.open = guarded_open

import music_server
import music

socket.socket = orig_socket
socket.create_connection = orig_create_conn
builtins.open = orig_open

assert music_server.SERVICE is None, "SERVICE must not be instantiated at import"
assert not opened, opened
assert os.environ.get("HERMES_SPEAKER_STATE_DIR") == ""
# Lazy token lookup uses env only when asked, never at import.
os.environ["HERMES_MUSIC_TOKEN"] = "post-import-env-token"
assert music_server._token() == "post-import-env-token"
assert music._token() == "post-import-env-token"
print("IMPORT_OK")
"""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": nonexistent_home,
        "HERMES_SPEAKER_STATE_DIR": "",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": str(SERVER_DIR),
    }
    args = ["env", "-i"]
    args += [f"{k}={v}" for k, v in env.items()]
    args += [sys.executable, "-B", "-c", child_code]
    proc = subprocess.run(
        args, cwd=str(cwd), capture_output=True, text=True, timeout=30, check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "IMPORT_OK" in proc.stdout
    assert list(cwd.iterdir()) == [], "import created files in working directory"
    assert not Path(nonexistent_home).exists(), "import created nonexistent HOME"


def test_dynamic_env_helpers(monkeypatch):
    monkeypatch.setenv("HERMES_MUSIC_HOST", "127.0.0.1")
    monkeypatch.setenv("HERMES_MUSIC_HTTP_PORT", "18895")
    monkeypatch.setenv("HERMES_MUSIC_PCM_PORT", "18894")
    monkeypatch.setenv("HERMES_SPEAKER_IP", "192.0.2.44")
    monkeypatch.setenv("HERMES_MUSIC_CTRL_PORT", "18770")
    assert ms._server_bind_host() == "127.0.0.1"
    assert ms._http_bind_host() == "127.0.0.1"
    assert ms._http_port() == 18895
    assert ms._pcm_port() == 18894
    assert ms._speaker_ip() == "192.0.2.44"
    assert ms._music_ctrl_port() == 18770

    monkeypatch.setenv("HERMES_YTDLP_BIN", "/opt/tools/yt-dlp")
    monkeypatch.setenv("HERMES_FFMPEG_BIN", "/opt/tools/ffmpeg")
    assert ms.ytdlp_bin() == "/opt/tools/yt-dlp"
    assert ms.ffmpeg_bin() == "/opt/tools/ffmpeg"

    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.delenv("HERMES_NODE_BIN_DIR", raising=False)
    env1 = ms.ytdlp_env()
    assert env1["PATH"] == "/usr/bin:/bin"
    monkeypatch.setenv("HERMES_NODE_BIN_DIR", "/opt/node/bin")
    env2 = ms.ytdlp_env()
    assert env2["PATH"].startswith("/opt/node/bin" + os.pathsep)
    env2["PATH"] = "mutated"
    assert os.environ["PATH"] == "/usr/bin:/bin", "ytdlp_env must return a fresh dict"


def test_token_resolution_order(tmp_path, monkeypatch):
    # 1. Module global TOKEN takes precedence over everything.
    monkeypatch.setenv("HERMES_MUSIC_TOKEN", "env-music-tok")
    tf = tmp_path / "music-token"
    tf.write_text("file-music-tok\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_MUSIC_TOKEN_FILE", str(tf))
    monkeypatch.setattr(ms, "TOKEN", "explicit-global-tok")
    assert ms._token() == "explicit-global-tok"

    # 2. HERMES_MUSIC_TOKEN next.
    monkeypatch.setattr(ms, "TOKEN", "")
    assert ms._token() == "env-music-tok"
    assert not (tmp_path / "state").exists(), "env token path must not touch state dir"

    # 3. HERMES_MUSIC_TOKEN_FILE next.
    monkeypatch.delenv("HERMES_MUSIC_TOKEN", raising=False)
    assert ms._token() == "file-music-tok"

    # 4. Fallback to bridge_config shared token (HERMES_SPEAKER_TOKEN or auto-created 0600 file).
    monkeypatch.delenv("HERMES_MUSIC_TOKEN_FILE", raising=False)
    monkeypatch.setenv("HERMES_SPEAKER_TOKEN", "shared-bridge-env-token")
    assert ms._token() == "shared-bridge-env-token"
    assert not (tmp_path / "state").exists()

    monkeypatch.delenv("HERMES_SPEAKER_TOKEN", raising=False)
    ms._TOKEN_CACHE.clear()
    tok = ms._token()
    assert tok
    token_file = tmp_path / "state" / "token"
    assert token_file.is_file()
    assert token_file.read_text(encoding="utf-8").strip() == tok
    assert (token_file.stat().st_mode & 0o777) == 0o600


# ---------------------------------------------------------------------------
# speaker_cmd wire format
# ---------------------------------------------------------------------------

def test_speaker_cmd_wire_format_and_fast_reply(monkeypatch):
    received = []
    stop_srv = threading.Event()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(2)
    srv.settimeout(0.2)
    port = srv.getsockname()[1]
    held_conns = []

    def server_thread():
        while not stop_srv.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            held_conns.append(conn)
            try:
                conn.settimeout(2.0)
                data = b""
                while b"\n" not in data:
                    chunk = conn.recv(1024)
                    if not chunk:
                        break
                    data += chunk
                received.append(data)
                conn.sendall(b"ok started pid=4242 volume=20\n")
                # Deliberately keep socket open (like nc -l wrappers that linger):
                # speaker_cmd must still return quickly after first line.
                stop_srv.wait(3.0)
            except OSError:
                pass

    t = threading.Thread(target=server_thread, daemon=True)
    t.start()
    try:
        monkeypatch.setenv("HERMES_SPEAKER_IP", "127.0.0.1")
        monkeypatch.setenv("HERMES_MUSIC_CTRL_PORT", str(port))
        monkeypatch.setattr(ms, "TOKEN", "wire-secret-token")
        t0 = time.monotonic()
        reply = ms.speaker_cmd("START 20", timeout=2.5)
        elapsed = time.monotonic() - t0
        assert reply == "ok started pid=4242 volume=20"
        assert elapsed < 1.5, f"speaker_cmd took too long ({elapsed:.2f}s) on one-line reply"
        assert received == [b"wire-secret-token START 20\n"]
    finally:
        stop_srv.set()
        for c in held_conns:
            try:
                c.close()
            except OSError:
                pass
        srv.close()
        t.join(timeout=2.0)


def test_speaker_cmd_error_paths_never_leak_token(monkeypatch, capsys):
    monkeypatch.setenv("HERMES_SPEAKER_IP", "127.0.0.1")
    # Find a closed loopback port.
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    closed_port = probe.getsockname()[1]
    probe.close()
    monkeypatch.setenv("HERMES_MUSIC_CTRL_PORT", str(closed_port))
    monkeypatch.setattr(ms, "TOKEN", "super-secret-bearer-value")
    resp = ms.speaker_cmd("STATUS", timeout=1.0)
    assert resp.startswith("error:")
    assert "super-secret-bearer-value" not in resp
    assert "super-secret-bearer-value" not in capsys.readouterr().out

    # Empty speaker IP never opens a socket and returns error string.
    monkeypatch.setenv("HERMES_SPEAKER_IP", "")
    resp2 = ms.speaker_cmd("STATUS", timeout=1.0)
    assert resp2.startswith("error:")


# ---------------------------------------------------------------------------
# HTTP auth, body size and JSON validation
# ---------------------------------------------------------------------------

def test_auth_required_on_every_endpoint_without_speaker_calls(http_stack):
    _, spk, port = http_stack()
    cases = [
        ("GET", "/healthz"),
        ("GET", "/api/volumes"),
        ("GET", "/api/volume"),
        ("GET", "/api/status"),
        ("GET", "/status"),
        ("POST", "/api/volume"),
        ("POST", "/api/voice/pause"),
        ("POST", "/api/voice/resume"),
        ("POST", "/api/play"),
        ("POST", "/api/stop"),
        ("POST", "/api/pause"),
        ("POST", "/api/resume"),
        ("POST", "/api/next"),
        ("POST", "/api/prev"),
        ("POST", "/api/skip"),
        ("POST", "/api/status"),
        ("POST", "/api/music/play"),
        ("POST", "/api/music/stop"),
        ("POST", "/api/music/pause"),
        ("POST", "/api/music/resume"),
        ("POST", "/api/music/skip"),
        ("GET", "/api/music/status"),
        ("GET", "/totally-unknown-route"),
    ]
    for bad_token in (None, "wrong-token", "test-token-wrong"):
        for method, path in cases:
            code, body = _http_req(port, method, path, body={"target": "music", "value": 20}, token=bad_token)
            assert code == 401, f"{method} {path} with token={bad_token!r} returned {code}: {body}"
            assert body == {"ok": False, "error": "unauthorized"}
    assert spk.calls == [], f"Unauthorized requests touched speaker: {spk.calls}"

    # Oversized body without token must still be 401 (auth precedes body size check).
    code, _ = _http_req(
        port, "POST", "/api/volume", raw_body=b"{}",
        token=None, extra_headers={"Content-Length": "70000"},
    )
    assert code == 401
    assert spk.calls == []


def test_body_size_limit_and_malformed_json(http_stack):
    _, spk, port = http_stack()
    # 413 on Content-Length > 64 KiB without reading body.
    code, body = _http_req(
        port, "POST", "/api/volume", raw_body=b"x",
        extra_headers={"Content-Length": str(64 * 1024 + 1)},
    )
    assert code == 413
    assert body["ok"] is False

    for raw in (b"{broken json", b"[1, 2]", b'"str"', b"123", b"true", b"\xff\xfe{", b""):
        code, body = _http_req(port, "POST", "/api/volume", raw_body=raw)
        assert code == 400, f"expected 400 for raw {raw!r}, got {code} {body}"
        assert body["ok"] is False
        assert isinstance(body["error"], str) and body["error"]

    # Non-JSON object / missing query on play -> 400 without touching speaker.
    for raw in (b"", b"{bad", b"[1]", b'{"source": 123, "query": "abc"}', b'{"source": "radio", "query": 5}',
                b'{"source": "youtube", "query": "abc", "count": "five"}',
                b'{"source": "youtube", "query": "abc", "count": true}', b'{"source": "radio", "query": "  "}'):
        code, body = _http_req(port, "POST", "/api/play", raw_body=raw or None)
        assert code == 400, f"play raw {raw!r} -> {code} {body}"
        assert body["ok"] is False

    assert spk.calls == [], f"Bad JSON requests touched speaker: {spk.calls}"


# ---------------------------------------------------------------------------
# Volume API semantics
# ---------------------------------------------------------------------------

def test_volume_validation_rejects_bad_inputs_with_zero_speaker_calls(http_stack):
    _, spk, port = http_stack()
    bad_payloads = [
        {},
        {"target": "denon", "value": 20},
        {"target": 123, "value": 20},
        {"target": None, "value": 20},
        {"target": True, "value": 20},
        {"target": "music"},
        {"target": "voice"},
        {"target": "music", "value": 20, "action": "up"},
        {"target": "voice", "value": 20, "action": "down"},
        {"target": "music", "value": -1},
        {"target": "music", "value": 101},
        {"target": "voice", "value": -5},
        {"target": "voice", "value": 150},
        {"target": "music", "value": True},
        {"target": "music", "value": False},
        {"target": "music", "value": 20.5},
        {"target": "music", "value": 20.0},
        {"target": "music", "value": "20"},
        {"target": "voice", "value": "20"},
        {"target": "music", "value": "abc"},
        {"target": "music", "value": None},
        {"target": "music", "value": "auto"},
        {"target": "music", "action": "auto"},
        {"target": "music", "action": "explode"},
        {"target": "voice", "action": "explode"},
        {"target": "voice", "action": 123},
        {"target": "voice", "action": True},
        {"target": "voice", "action": None},
    ]
    for payload in bad_payloads:
        before = len(spk.calls)
        code, body = _http_req(port, "POST", "/api/volume", body=payload)
        assert code == 400, f"expected 400 for {payload}, got {code}: {body}"
        assert body.get("ok") is False
        assert isinstance(body.get("error"), str) and len(body["error"]) >= 5
        assert len(spk.calls) == before, f"speaker_cmd called for invalid payload {payload}: {spk.calls[before:]}"


def test_music_volume_set_up_down_never_touches_voice_volume(http_stack):
    spk = MockSpeakerArbiter()
    _, spk, port = http_stack(spk)

    code, res = _http_req(port, "POST", "/api/volume", body={"target": "voice", "value": 40})
    assert code == 200 and res["voice_volume"] == 40 and res["voice_mode"] == "MANUAL"
    assert spk.manual_volume == 40 and spk.volume_state == "40"

    spk.calls.clear()
    code, res = _http_req(port, "POST", "/api/volume", body={"target": "music", "value": 20})
    assert code == 200 and res["ok"] is True and res["target"] == "music"
    assert res["music_volume"] == 20
    assert res["voice_volume"] == 40, "music volume change leaked into voice volume"
    assert spk.manual_volume == 40 and spk.volume_state == "40"
    assert any("MVOL SET 20" in c for c in spk.calls)
    assert not any("VVOL" in c or "VOLUME SET" in c or "manual-volume" in c for c in spk.calls)

    spk.calls.clear()
    code, res = _http_req(port, "POST", "/api/volume", body={"target": "music", "action": "up"})
    assert code == 200 and res["music_volume"] == 30
    assert "MVOL UP" in spk.calls
    assert spk.manual_volume == 40

    spk.calls.clear()
    code, res = _http_req(port, "POST", "/api/volume", body={"target": "music", "action": "down"})
    assert code == 200 and res["music_volume"] == 20
    assert "MVOL DOWN" in spk.calls
    assert spk.manual_volume == 40
    assert "20" in res["message"]

    # Exact non-multiple-of-10 music volume works.
    code, res = _http_req(port, "POST", "/api/volume", body={"target": "music", "value": 25})
    assert code == 200 and res["music_volume"] == 25 and spk.music_volume == 25


def test_voice_volume_auto_and_status_actions(http_stack):
    spk = MockSpeakerArbiter()
    _, spk, port = http_stack(spk)
    spk.music_volume = 33

    spk.calls.clear()
    code, res = _http_req(port, "POST", "/api/volume", body={"target": "voice", "action": "auto"})
    assert code == 200
    assert res["voice_mode"] == "AUTO" and res["voice_auto"] is True
    assert "VVOL AUTO" in spk.calls
    assert res["music_volume"] == 33, "voice AUTO must not overwrite music volume"

    spk.calls.clear()
    code, res = _http_req(port, "POST", "/api/volume", body={"target": "voice", "value": "auto"})
    assert code == 200 and res["voice_mode"] == "AUTO"
    assert "VVOL AUTO" in spk.calls

    code, res = _http_req(port, "POST", "/api/volume", body={"target": "voice", "value": 44})
    assert code == 200 and res["voice_volume"] == 40 and res["voice_mode"] == "MANUAL"
    assert res["music_volume"] == 33

    spk.calls.clear()
    code, res = _http_req(port, "POST", "/api/volume", body={"target": "music", "action": "status"})
    assert code == 200 and "music_volume" in res
    assert not any(c.startswith(("MVOL", "VVOL")) for c in spk.calls)


def test_get_volumes_online_offline_and_cache(http_stack):
    spk = MockSpeakerArbiter()
    spk.short_status = True
    spk.music_volume = 37
    _, spk, port = http_stack(spk)

    spk.calls.clear()
    code, res = _http_req(port, "GET", "/api/volumes")
    assert code == 200
    assert res["ok"] is True and res["speaker_online"] is True
    assert res["music_volume"] == 37
    assert res["manual_volume"] == 60 and res["auto_target"] == 50
    assert res["voice_mode"] == "AUTO" and res["mode"] == "AUTO"
    assert res["source"] in ("IDLE", "MUSIC", "VOICE")
    # Read-only: STATUS (+ VOLSTATUS enrichment), never MVOL/VVOL/START/STOP.
    assert "STATUS" in spk.calls
    assert all(c in ("STATUS", "VOLSTATUS") for c in spk.calls), spk.calls

    # Also works when STATUS returns full daemon line (only STATUS needed).
    spk.short_status = False
    spk.calls.clear()
    code, res2 = _http_req(port, "GET", "/api/volume")
    assert code == 200 and res2["speaker_online"] is True and res2["music_volume"] == 37
    assert spk.calls == ["STATUS"]

    # Cache last known volume, then go offline -> HTTP 200 speaker_online false + last known values.
    spk.online = False
    spk.calls.clear()
    code, off = _http_req(port, "GET", "/api/volumes")
    assert code == 200
    assert off["speaker_online"] is False
    assert off["music_volume"] == 37
    assert "music_volume" in off and "warning" in off
    assert all(c in ("STATUS", "VOLSTATUS") for c in spk.calls)

    # Invalid POST offline is still 400 with zero mutating commands.
    before = list(spk.calls)
    code, bad = _http_req(port, "POST", "/api/volume", body={"target": "music", "value": 999})
    assert code == 400 and bad["ok"] is False
    assert spk.calls == before

    # Valid mutating POST offline -> 503 ok:false.
    for bad_payload in (
        {"target": "music", "value": 20},
        {"target": "music", "action": "up"},
        {"target": "voice", "action": "up"},
        {"target": "voice", "action": "auto"},
    ):
        code, body = _http_req(port, "POST", "/api/volume", body=bad_payload)
        assert code == 503, f"expected 503 offline for {bad_payload}, got {code}: {body}"
        assert body["ok"] is False and isinstance(body["error"], str)


# ---------------------------------------------------------------------------
# Music playback, voice pause/resume HTTP routes and module helpers
# ---------------------------------------------------------------------------

def test_music_routes_and_voice_pause_resume(http_stack):
    svc, spk, port = http_stack()
    assert ms.SERVICE is None, "tests must not require mutating global SERVICE"

    for method, path in (("GET", "/api/status"), ("GET", "/status"), ("GET", "/api/music/status"),
                         ("POST", "/api/status"), ("POST", "/api/music/status")):
        code, body = _http_req(port, method, path)
        assert code == 200 and body["state"] == "stopped"

    # Resume/skip on empty queue -> 400 without speaker START.
    code, body = _http_req(port, "POST", "/api/resume", body={})
    assert code == 400 and body["ok"] is False
    code, body = _http_req(port, "POST", "/api/skip", body={"delta": "bad"})
    assert code == 400 and body["ok"] is False
    code, body = _http_req(port, "POST", "/api/skip", body={"delta": True})
    assert code == 400 and body["ok"] is False

    spk.music_active = True  # pretend speaker is idle from voice perspective
    # Fresh radio play from stopped -> START 20 on speaker.
    spk.music_active = False
    code, res = _http_req(port, "POST", "/api/play", body={"source": "radio", "query": "radio zet"})
    assert code == 200, res
    assert res["state"] == "playing" and res["track"]["title"] == "Radio ZET"
    assert "Playing on speaker:" in res["message"]
    assert spk.calls[0] == "START 20", spk.calls

    # Pause route -> sends STOP and state paused.
    spk.calls.clear()
    code, res = _http_req(port, "POST", "/api/pause", body={})
    assert code == 200 and res["state"] == "paused" and "STOP" in spk.calls

    # Resume route -> sends START and state playing.
    spk.calls.clear()
    code, res = _http_req(port, "POST", "/api/resume", body={})
    assert code == 200 and res["state"] == "playing" and "START" in spk.calls

    # Voice pause/resume endpoints: VOICE_STOP then START.
    spk.calls.clear()
    code, res = _http_req(port, "POST", "/api/voice/pause")
    assert code == 200 and res["ok"] is True and res["paused_for_voice"] is True
    assert spk.calls == ["VOICE_STOP"], spk.calls
    assert svc.paused_by_voice is True

    spk.calls.clear()
    code, res = _http_req(port, "POST", "/api/voice/resume", body={})
    assert code == 200 and res["ok"] is True and res["resumed_after_voice"] is True
    assert "START" in spk.calls and svc.paused_by_voice is False

    # Stop route -> STOP, state stopped.
    spk.calls.clear()
    code, res = _http_req(port, "POST", "/api/stop", body={})
    assert code == 200 and res["state"] == "stopped" and "STOP" in spk.calls

    # Unknown route after auth -> 404 JSON ok false.
    code, body = _http_req(port, "GET", "/api/does-not-exist")
    assert code == 404 and body["ok"] is False
    code, body = _http_req(port, "POST", "/api/does-not-exist", body={})
    assert code == 404 and body["ok"] is False

    # Music alias routes /api/music/* exist too.
    code, body = _http_req(port, "POST", "/api/music/play", body={"source": "url", "query": "http://127.0.0.1/s.mp3"})
    assert code == 200 and body["state"] == "playing"
    code, body = _http_req(port, "POST", "/api/music/stop", body={})
    assert code == 200 and body["state"] == "stopped"


def test_find_radio_local_presets():
    assert ms.find_radio("radio zet")[0] == "Radio ZET"
    assert ms.find_radio("Trójka")[0] == "Radio Trójka"
    assert ms.find_radio("trojka")[0] == "Radio Trójka"
    assert ms.find_radio("trzysta piecdziesiat siedem")[0] == "Radio 357"
    assert ms.find_radio("") is None


def test_ytdlp_and_ffmpeg_subprocess_helpers(monkeypatch):
    monkeypatch.setenv("HERMES_YTDLP_BIN", "/custom/yt-dlp")
    monkeypatch.setenv("HERMES_FFMPEG_BIN", "/custom/ffmpeg")
    monkeypatch.setenv("HERMES_NODE_BIN_DIR", "/opt/node")
    monkeypatch.setenv("PATH", "/usr/bin")

    run_calls = []

    def fake_run(cmd, **kwargs):
        run_calls.append((cmd, kwargs))
        if "-J" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout='{"entries": []}', stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="https://stream.example/audio.m4a\n", stderr="")

    monkeypatch.setattr(ms.subprocess, "run", fake_run)
    data = _REAL_YTDLP_JSON("ytsearch1:test", timeout=50)
    assert data == {"entries": []}
    cmd, kw = run_calls[0]
    assert cmd[0] == "/custom/yt-dlp" and "-J" in cmd
    assert kw.get("shell", False) is False
    assert kw["timeout"] == 50
    assert kw["env"]["PATH"].startswith("/opt/node" + os.pathsep)

    track = {"kind": "youtube", "video_id": "abc", "url": "https://www.youtube.com/watch?v=abc"}
    url = _REAL_RESOLVE_YT(track, timeout=40)
    assert url == "https://stream.example/audio.m4a"
    assert _REAL_RESOLVE_YT(track) == url  # cached
    assert len(run_calls) == 2  # second resolve did not spawn yt-dlp

    # Error from yt-dlp raises RuntimeError with English message.
    monkeypatch.setattr(
        ms.subprocess, "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 1, stdout="", stderr="boom"),
    )
    with pytest.raises(RuntimeError):
        _REAL_RESOLVE_YT({"kind": "youtube", "video_id": "def"})

    # _spawn_ffmpeg command construction uses ffmpeg_bin(), 48k stereo s16le and no shell.
    popen_calls = []

    class _DummyPopen:
        def __init__(self, cmd, **kwargs):
            popen_calls.append((cmd, kwargs))
            self.stdout = io.BytesIO(b"")
            self.stderr = None

    monkeypatch.setattr(ms.subprocess, "Popen", _DummyPopen)
    svc = ms.MusicService.__new__(ms.MusicService)
    import threading as _t
    svc._stop_event = _t.Event()
    proc = _REAL_SPAWN_FFMPEG(svc, {"kind": "radio", "url": "http://127.0.0.1/radio", "title": "R"}, 0.0)
    assert isinstance(proc, _DummyPopen)
    cmd, kw = popen_calls[0]
    assert cmd[0] == "/custom/ffmpeg"
    assert "-ar" in cmd and "48000" in cmd and "-ac" in cmd and "2" in cmd and "s16le" in cmd
    assert kw.get("shell", False) is False


# ---------------------------------------------------------------------------
# music.py CLI tests (urllib.request.urlopen monkeypatched)
# ---------------------------------------------------------------------------

class _FakeUrlResp:
    def __init__(self, payload: dict, status: int = 200):
        self.payload = payload
        self.status = status
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8")

    def close(self):
        self.closed = True


def _patch_cli_transport(monkeypatch, tmp_path, status=200, payload=None):
    calls = []

    def fake_urlopen(req, timeout=None):
        body_bytes = req.data
        parsed_body = json.loads(body_bytes.decode("utf-8")) if body_bytes is not None else None
        calls.append({
            "url": req.full_url,
            "method": req.get_method(),
            "body": parsed_body,
            "auth": req.get_header("Authorization"),
            "timeout": timeout,
        })
        if isinstance(status, Exception):
            raise status
        return _FakeUrlResp(payload if payload is not None else {"ok": True, "message": "Done"}, status)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("HERMES_MUSIC_TOKEN", "cli-bearer-token")
    monkeypatch.delenv("HERMES_MUSIC_TOKEN_FILE", raising=False)
    monkeypatch.delenv("HERMES_MUSIC_HTTP_BASE", raising=False)
    return calls


def test_cli_play_volume_status_and_auth(monkeypatch, tmp_path, capsys):
    calls = _patch_cli_transport(monkeypatch, tmp_path, payload={"ok": True, "state": "playing", "message": "Playing on speaker: Radio ZET"})

    # Default base URL http://127.0.0.1:8795 and positional remainder query.
    assert cli.main(["play", "--source", "radio", "radio", "zet"]) == 0
    c = calls[-1]
    assert c["url"] == "http://127.0.0.1:8795/api/play"
    assert c["method"] == "POST"
    assert c["body"] == {"source": "radio", "query": "radio zet"}
    assert c["auth"] == "Bearer cli-bearer-token"

    # Auto-detect radio preset and YouTube search, plus HERMES_MUSIC_HTTP_BASE override.
    monkeypatch.setenv("HERMES_MUSIC_HTTP_BASE", "http://127.0.0.1:18888/")
    assert cli.main(["play", "radio zet"]) == 0
    assert calls[-1]["url"] == "http://127.0.0.1:18888/api/play"
    assert calls[-1]["body"]["source"] == "radio"

    assert cli.main(["play", "some artist", "some song", "--count", "3"]) == 0
    assert calls[-1]["body"] == {"source": "youtube", "query": "some artist some song", "count": 3}

    # volume 30 -> /api/volume target music, integer 30.
    calls.clear()
    assert cli.main(["volume", "30"]) == 0
    assert calls[0]["url"] == "http://127.0.0.1:18888/api/volume"
    assert calls[0]["method"] == "POST"
    assert calls[0]["body"] == {"target": "music", "value": 30}
    assert type(calls[0]["body"]["value"]) is int
    assert calls[0]["auth"] == "Bearer cli-bearer-token"

    assert cli.main(["volume", "up"]) == 0
    assert calls[-1]["body"] == {"target": "music", "action": "up"}
    assert cli.main(["volume", "down"]) == 0
    assert calls[-1]["body"] == {"target": "music", "action": "down"}

    # volume status -> GET /api/volumes (never changes voice volume).
    vol_calls = _patch_cli_transport(
        monkeypatch, tmp_path,
        payload={"ok": True, "speaker_online": True, "music_volume": 30, "voice_mode": "AUTO", "auto_target": 50, "manual_volume": 60, "source": "IDLE"},
    )
    assert cli.main(["volume", "status"]) == 0
    assert vol_calls[0]["method"] == "GET" and vol_calls[0]["url"].endswith("/api/volumes")
    assert vol_calls[0]["body"] is None
    out = capsys.readouterr().out
    assert "Music volume: 30" in out

    # Invalid CLI volume values exit non-zero without HTTP calls.
    vol_calls.clear()
    assert cli.main(["volume", "101"]) != 0
    assert cli.main(["volume", "-1"]) != 0
    assert cli.main(["volume", "abc"]) != 0
    assert vol_calls == []

    # status, stop, pause, resume, skip.
    st_calls = _patch_cli_transport(
        monkeypatch, tmp_path,
        payload={"ok": True, "state": "stopped", "track": None, "queue_length": 0},
    )
    assert cli.main(["status"]) == 0
    assert st_calls[0]["method"] == "GET" and st_calls[0]["url"].endswith("/api/status")
    assert st_calls[0]["auth"] == "Bearer cli-bearer-token"

    assert cli.main(["stop"]) == 0 and st_calls[-1]["url"].endswith("/api/stop") and st_calls[-1]["method"] == "POST"
    assert cli.main(["pause"]) == 0 and st_calls[-1]["url"].endswith("/api/pause")
    assert cli.main(["resume"]) == 0 and st_calls[-1]["url"].endswith("/api/resume")
    assert cli.main(["skip"]) == 0 and st_calls[-1]["url"].endswith("/api/next")
    assert cli.main(["skip", "prev"]) == 0 and st_calls[-1]["url"].endswith("/api/prev")

    # --json raw output works before or after subcommand.
    assert cli.main(["--json", "status"]) == 0
    assert cli.main(["status", "--json"]) == 0


def test_cli_nonzero_exit_on_http_and_network_errors(monkeypatch, tmp_path):
    for http_code in (400, 401, 503):
        err = urllib.error.HTTPError(
            "http://127.0.0.1:8795/api/volume", http_code, "Error",
            hdrs=None, fp=io.BytesIO(json.dumps({"ok": False, "error": "boom"}).encode("utf-8")),
        )
        calls = _patch_cli_transport(monkeypatch, tmp_path, status=err)
        assert cli.main(["volume", "30"]) != 0
        assert len(calls) == 1

    err_url = urllib.error.URLError("connection refused")
    _patch_cli_transport(monkeypatch, tmp_path, status=err_url)
    assert cli.main(["status"]) != 0


def test_cli_token_lazy_and_create_false(tmp_path, monkeypatch):
    # bridge fallback with create=False must NEVER create token files.
    monkeypatch.delenv("HERMES_MUSIC_TOKEN", raising=False)
    monkeypatch.delenv("HERMES_MUSIC_TOKEN_FILE", raising=False)
    monkeypatch.delenv("HERMES_SPEAKER_TOKEN", raising=False)
    state_dir = tmp_path / "cli-state"
    monkeypatch.setenv("HERMES_SPEAKER_STATE_DIR", str(state_dir))
    monkeypatch.delenv("HERMES_SPEAKER_TOKEN_FILE", raising=False)
    with pytest.raises(Exception):
        cli._token()
    assert not state_dir.exists(), "CLI token lookup must not create state dir or token file"

    # Token from file works.
    tf = tmp_path / "tokfile"
    tf.write_text("file-cli-token\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_MUSIC_TOKEN_FILE", str(tf))
    assert cli._token() == "file-cli-token"
