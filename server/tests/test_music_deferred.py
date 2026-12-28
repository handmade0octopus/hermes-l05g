#!/usr/bin/env python3
"""Offline tests for deferred START semantics, PCM allowlist and service lifecycle.

Uses real MusicService instances bound to 127.0.0.1 port 0 (real accept/worker
threads, real loopback TCP PCM connections) with a software model of the speaker's
music-control.sh + daemon and synthetic silent PCM from a fake ffmpeg object.
Never touches real audio hardware, ffmpeg, yt-dlp, SSH or non-loopback addresses.
"""

from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import socket
import sys
import threading
import time

import pytest

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import music_server as ms  # noqa: E402

TOKEN = "test-token"


class _FakeProc:
    """Minimal ffmpeg-like Popen stand-in producing slow synthetic silent PCM."""

    def __init__(self):
        self._killed = threading.Event()
        self.stdout = self
        self.stderr = None
        self.returncode = None

    def read(self, n):
        if self._killed.is_set():
            return b""
        time.sleep(0.005)
        return b"\x00" * min(n, 4096)

    def poll(self):
        return 0 if self._killed.is_set() else None

    def terminate(self):
        self.returncode = 0
        self._killed.set()

    def kill(self):
        self.returncode = -9
        self._killed.set()

    def wait(self, timeout=None):
        self._killed.set()
        return self.returncode or 0

    def close(self):
        self._killed.set()


class _FakeSpeakerForDeferred:
    """Model of speaker music-control.sh + daemon deferred START contract."""

    def __init__(self, voice: bool = True):
        self.lock = threading.Lock()
        self.voice = voice
        self.music_active = False
        self.stream_running = False
        self.deferred_marker = False
        self.stream_started_count = 0
        self.calls: list[tuple[float, str]] = []
        self.pcm_port: int | None = None
        self.connect_on_start = True
        self._held_sockets: list[socket.socket] = []

    def _close_held(self):
        socks = list(self._held_sockets)
        self._held_sockets.clear()
        for s in socks:
            try:
                s.close()
            except OSError:
                pass

    def cmd(self, command, timeout=5.0):
        with self.lock:
            self.calls.append((time.monotonic(), command))
            parts = command.split()
            head = parts[0] if parts else ""
            if head == "START":
                # Daemon MUSIC START marks music session active even when deferred.
                self.music_active = True
                vol = parts[1] if len(parts) > 1 else "20"
                if self.voice:
                    self.deferred_marker = True
                    return f"ok deferred voice=1 volume={vol}"
                self.deferred_marker = False
                # Idempotent START like music_stream_running() in music-control.sh.
                if self.stream_running:
                    return f"ok already running volume={vol}"
                self.stream_running = True
                self.stream_started_count += 1
                if self.pcm_port is not None and self.connect_on_start:
                    try:
                        s = socket.create_connection(("127.0.0.1", self.pcm_port), timeout=2.0)
                        self._held_sockets.append(s)
                    except OSError:
                        pass
                return f"ok started pid=4242 volume={vol}"
            if head == "STOP":
                self.music_active = False
                self.stream_running = False
                self.deferred_marker = False
                self._close_held()
                return "ok stopped"
            if head == "VOICE_STOP":
                # Kills stream process, keeps daemon music_active and deferred marker.
                self.stream_running = False
                self._close_held()
                return "ok voice-stopped"
            if head in ("STATUS", "VOLSTATUS"):
                src = "VOICE" if self.voice else ("MUSIC" if self.music_active else "IDLE")
                return (
                    f"OK source={src} music_active={1 if self.music_active else 0} "
                    f"voice={1 if self.voice else 0} music_volume=20 voice_volume=50 "
                    f"manual_volume=50 voice_mode=AUTO auto_target=50 dac=20"
                )
            return "ok"

    def close_all(self):
        with self.lock:
            self._close_held()


@pytest.fixture(autouse=True)
def music_isolation(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith(("HERMES_MUSIC_", "HERMES_SPEAKER_")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HERMES_SPEAKER_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HERMES_SPEAKER_IP", "127.0.0.1")
    monkeypatch.setattr(ms, "TOKEN", TOKEN)
    monkeypatch.setattr(ms, "_TOKEN_CACHE", {})
    monkeypatch.setattr(ms, "SERVICE", None)
    # Default fake ffmpeg (never real subprocess) so accidental spawns are harmless.
    monkeypatch.setattr(ms.MusicService, "_spawn_ffmpeg", lambda self, track, offset: _FakeProc())
    yield tmp_path


@pytest.fixture
def harness(music_isolation, monkeypatch):
    speakers: list[_FakeSpeakerForDeferred] = []
    svcs: list[ms.MusicService] = []
    current: dict = {"speaker": None}

    def make_speaker(voice: bool = True, retry_s: float = 999.0, auto_wire: bool = True) -> _FakeSpeakerForDeferred:
        spk = _FakeSpeakerForDeferred(voice=voice)
        speakers.append(spk)
        if current["speaker"] is None or auto_wire:
            monkeypatch.setattr(ms, "speaker_cmd", spk.cmd)
            current["speaker"] = spk
        return spk

    def make_service(retry_s: float = 999.0) -> ms.MusicService:
        svc = ms.MusicService(host="127.0.0.1", port=0)
        svc.deferred_retry_interval = retry_s
        svc._last_deferred_retry = time.monotonic()
        spk = current["speaker"]
        if spk is not None:
            spk.pcm_port = svc.pcm_port
        svcs.append(svc)
        return svc

    class _H:
        pass

    h = _H()
    h.make_speaker = make_speaker
    h.make_service = make_service
    h.speakers = speakers
    h.svcs = svcs
    yield h

    # Close services BEFORE restoring speaker_cmd (monkeypatch teardown runs after us).
    for svc in svcs:
        svc.close()
    for spk in speakers:
        spk.close_all()
    for svc in svcs:
        assert not svc._accept_thread.is_alive(), "accept thread leaked after close()"
        assert not svc._worker_thread.is_alive(), "worker thread leaked after close()"
        assert svc.pcm_server.fileno() == -1


def _wait_until(pred, timeout_s: float = 3.0, step: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(step)
    return bool(pred())


# ---------------------------------------------------------------------------
# Deferred START scenarios
# ---------------------------------------------------------------------------

def test_deferred_play_from_stopped_then_voice_resume_starts_once(harness):
    spk = harness.make_speaker(voice=True)
    svc = harness.make_service(retry_s=999.0)
    spk.pcm_port = svc.pcm_port

    out = svc.play("radio", "radio zet")
    assert out["state"] == "playing"
    assert out["paused_by_voice"] is False
    assert out["deferred_start"] is True
    assert "Playing on speaker:" in out["message"]
    assert spk.stream_started_count == 0
    assert spk.stream_running is False
    assert spk.deferred_marker is True, "speaker-side deferred marker should exist"
    assert spk.calls[0][1] == "START 20", f"fresh play from stopped must send START 20: {spk.calls}"

    # Voice ends via IDLE/WHITE with NO voice_pause after play().
    spk.voice = False
    r = svc.voice_resume()
    assert r["resumed_after_voice"] is True
    assert r["was_deferred"] is True
    assert r["deferred_start"] is False
    assert svc.deferred_start is False

    # Local speaker-side resume may also connect PCM; idempotent START -> exactly 1 stream.
    deadline = time.monotonic() + 2.0
    while svc.client_sock is None and time.monotonic() < deadline:
        time.sleep(0.02)
    r2 = svc.voice_resume()
    time.sleep(0.2)
    assert spk.stream_started_count == 1, f"expected exactly one stream, got {spk.calls}"
    assert spk.stream_running is True
    assert spk.music_active is True
    assert r2["deferred_start"] is False
    assert not any(cmd == "VOICE_STOP" for _, cmd in spk.calls), "play+voice_resume must not emit VOICE_STOP"


def test_worker_rate_limited_retry_starts_after_voice_ends_without_http(harness):
    # Real instance with real background _worker_loop thread started by __init__.
    spk = harness.make_speaker(voice=True)
    svc = harness.make_service(retry_s=0.1)
    spk.pcm_port = svc.pcm_port
    svc.deferred_retry_interval = 0.1
    svc._last_deferred_retry = time.monotonic()
    assert svc._worker_thread.is_alive()

    out = svc.play("radio", "radio zet")
    assert out["state"] == "playing" and out["deferred_start"] is True
    assert out["paused_by_voice"] is False

    # While voice=1: several retry intervals pass, still zero streams started.
    time.sleep(0.45)
    assert spk.stream_started_count == 0, "stream started while voice was active!"
    assert svc.deferred_start is True
    assert svc.paused_by_voice is False

    starts_during_voice = [t for t, c in spk.calls if c.startswith("START") and spk.voice]
    assert len(starts_during_voice) >= 2, "worker should retry START while deferred"
    deltas = [b - a for a, b in zip(starts_during_voice, starts_during_voice[1:])]
    assert min(deltas) >= 0.07, f"retries were not rate-limited at ~0.1s: {deltas}"

    # Voice ends via IDLE/WHITE with NO HTTP voice_resume call: pure retry path only.
    spk.voice = False
    assert _wait_until(lambda: svc.client_sock is not None and not svc.deferred_start, timeout_s=3.0), (
        f"deferred stream never started via worker retry: client={svc.client_sock} deferred={svc.deferred_start} calls={spk.calls}"
    )
    assert _wait_until(lambda: spk.stream_running, timeout_s=1.0)
    assert spk.stream_started_count == 1
    assert spk.stream_running is True and spk.music_active is True
    assert svc.deferred_start is False and svc.paused_by_voice is False

    # Once client socket is connected, no further START spam.
    time.sleep(0.15)
    starts_after_connect = len([c for _, c in spk.calls if c.startswith("START")])
    time.sleep(0.35)
    starts_later = len([c for _, c in spk.calls if c.startswith("START")])
    assert starts_after_connect == starts_later, "kept sending START while PCM client connected"

    # Explicit clean close check (close() must be fast and join both threads).
    t0 = time.monotonic()
    svc.close()
    elapsed = time.monotonic() - t0
    assert elapsed < 1.5, f"close() took too long: {elapsed:.3f}s"
    assert not svc._worker_thread.is_alive() and not svc._accept_thread.is_alive()
    assert svc.client_sock is None and svc.proc is None
    svc.close()  # idempotent second call


def test_stop_after_deferred_prevents_resurrection(harness):
    spk = harness.make_speaker(voice=True)
    svc = harness.make_service(retry_s=0.1)

    svc.play("radio", "radio zet")
    assert svc.deferred_start is True
    assert spk.deferred_marker is True and spk.music_active is True
    assert spk.stream_running is False

    out = svc.stop()
    assert out["state"] == "stopped"
    assert svc.deferred_start is False and svc.paused_by_voice is False
    assert spk.deferred_marker is False, "STOP must clear speaker deferred marker"
    assert spk.music_active is False, "STOP must clear daemon music_active"
    assert spk.stream_running is False

    n_calls_at_stop = len(spk.calls)
    spk.voice = False  # voice ends after user STOP
    r = svc.voice_resume()
    assert r["resumed_after_voice"] is False
    time.sleep(0.45)  # several retry intervals

    post_stop_cmds = [c for _, c in spk.calls[n_calls_at_stop:]]
    assert not any(c.startswith("START") for c in post_stop_cmds), f"START after STOP: {post_stop_cmds}"
    assert spk.stream_started_count == 0
    assert spk.stream_running is False and spk.music_active is False


def test_pause_after_deferred_clears_and_resume_later_works(harness):
    spk = harness.make_speaker(voice=True)
    svc = harness.make_service(retry_s=0.1)

    svc.play("radio", "radio zet")
    assert svc.deferred_start is True
    svc.pause()
    assert svc.state == "paused" and svc.deferred_start is False
    assert spk.deferred_marker is False and spk.music_active is False

    n_calls_at_pause = len(spk.calls)
    spk.voice = False
    time.sleep(0.35)
    post_pause_cmds = [c for _, c in spk.calls[n_calls_at_pause:]]
    assert not any(c.startswith("START") for c in post_pause_cmds)
    assert spk.stream_started_count == 0

    # User explicitly resumes -> starts once now that voice has ended.
    r = svc.resume()
    assert r["state"] == "playing" and r["deferred_start"] is False
    assert _wait_until(lambda: spk.stream_started_count == 1, timeout_s=2.0)


def test_resume_and_skip_deferred_and_note_start_response_guards(harness):
    spk = harness.make_speaker(voice=True)
    svc = harness.make_service(retry_s=999.0)

    with svc.lock:
        svc.state = "paused"
        svc.queue = [
            {"kind": "url", "title": "u1", "url": "http://127.0.0.1/1.mp3", "is_live": False},
            {"kind": "url", "title": "u2", "url": "http://127.0.0.1/2.mp3", "is_live": False},
        ]
        svc.queue_idx = 0

    r = svc.resume()
    assert r["deferred_start"] is True and r["paused_by_voice"] is False

    r2 = svc.skip(1)
    assert r2["track"]["title"] == "u2"
    assert r2["deferred_start"] is True and r2["paused_by_voice"] is False

    # _note_start_response semantics: deferred / non-deferred / error / stale replies.
    svc._note_start_response("ok deferred voice=1 volume=20")
    assert svc.deferred_start is True
    assert svc._note_start_response("error: TimeoutError") is False
    assert svc.deferred_start is True, "error reply must not clear deferred_start"
    assert svc._note_start_response("ok started pid=11 volume=20") is False
    assert svc.deferred_start is False

    # Stale reply from previous session must not overwrite current deferred flag.
    svc._note_start_response("ok deferred voice=1 volume=20")
    assert svc.deferred_start is True
    stale_sid, stale_gen = "old-session-id", svc.generation - 5
    svc._note_start_response("ok started pid=99 volume=20", session_id=stale_sid, generation=stale_gen)
    assert svc.deferred_start is True, "stale non-deferred reply cleared current deferred_start"
    svc._note_start_response("ok deferred voice=1 volume=20", session_id="unrelated", generation=999)
    assert svc.deferred_start is True


def test_voice_pause_keeps_session_and_deferred_marker_and_blocks_retry(harness):
    spk = harness.make_speaker(voice=False)
    svc = harness.make_service(retry_s=0.08)
    spk.pcm_port = svc.pcm_port

    out = svc.play("url", "http://127.0.0.1/nonlive.mp3")
    assert out["state"] == "playing"
    assert _wait_until(lambda: svc.client_sock is not None, timeout_s=2.0)

    with svc.lock:
        svc.position = 10.0
    spk.voice = True  # daemon voice active

    vp = svc.voice_pause()
    assert vp["ok"] is True and vp["paused_for_voice"] is True and vp["state"] == "playing"
    assert svc.paused_by_voice is True and svc.paused_gen == svc.generation
    assert abs(svc.position - (10.0 - ms.PAUSE_COMPENSATION_SEC)) < 1e-6
    assert spk.music_active is True, "VOICE_STOP must keep music session active in daemon"
    assert "VOICE_STOP" in [c for _, c in spk.calls]
    assert spk.stream_running is False

    # While paused_by_voice=True, worker must NOT retry START even though client_sock is None.
    calls_after_vp = len(spk.calls)
    time.sleep(0.3)
    post_vp = [c for _, c in spk.calls[calls_after_vp:]]
    assert not any(c.startswith("START") for c in post_vp), f"worker retried START during voice pause: {post_vp}"

    # Resume after voice ends -> START sent and flags cleared.
    spk.voice = False
    vr = svc.voice_resume()
    assert vr["ok"] is True and vr["resumed_after_voice"] is True
    assert svc.paused_by_voice is False and svc.deferred_start is False
    assert _wait_until(lambda: svc.client_sock is not None and spk.stream_running, timeout_s=2.0)

    # voice_pause when already stopped does nothing and sends no speaker command.
    svc.stop()
    before = len(spk.calls)
    vp2 = svc.voice_pause()
    assert vp2 == {"ok": True, "paused_for_voice": False, "state": "stopped"}
    assert len(spk.calls) == before


def test_http_voice_pause_and_resume_endpoints_with_bearer(harness):
    spk = harness.make_speaker(voice=False)
    svc = harness.make_service(retry_s=999.0)
    spk.pcm_port = svc.pcm_port

    httpd = ms.MusicHTTPServer(("127.0.0.1", 0), ms.Handler)
    httpd.service = svc
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    port = httpd.server_address[1]

    def post(path):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
        try:
            conn.request("POST", path, body=b"", headers={"Authorization": f"Bearer {TOKEN}"})
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()

    try:
        code, res = post("/api/play")  # missing JSON -> 400
        assert code == 400
        with svc.lock:
            svc.state = "playing"
            svc.queue = [{"kind": "radio", "title": "R", "url": "http://127.0.0.1/r", "is_live": True}]
            svc.session_id = "s1"
            svc.generation = 1
        spk.calls.clear()
        code, vp = post("/api/voice/pause")
        assert code == 200 and vp["paused_for_voice"] is True
        assert [c for _, c in spk.calls][-1] == "VOICE_STOP"
        spk.voice = False
        code, vr = post("/api/voice/resume")
        assert code == 200 and vr["resumed_after_voice"] is True
        assert [c for _, c in spk.calls][-1] == "START"
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=2.0)
        assert not t.is_alive()


# ---------------------------------------------------------------------------
# PCM source IP allowlist and connection lifecycle
# ---------------------------------------------------------------------------

def test_pcm_allowlist_accepts_speaker_and_rejects_other_ip(harness, monkeypatch):
    orig_speaker_ip_fn = ms._speaker_ip
    monkeypatch.setenv("HERMES_SPEAKER_IP", "127.0.0.1")
    harness.make_speaker(voice=False)
    svc = harness.make_service(retry_s=999.0)

    # Positive: 127.0.0.1 matches HERMES_SPEAKER_IP=127.0.0.1.
    c1 = socket.create_connection(("127.0.0.1", svc.pcm_port), timeout=2.0)
    try:
        assert _wait_until(lambda: svc.client_sock is not None, timeout_s=2.0), "allowed speaker IP not accepted"
        accepted1 = svc.client_sock
        assert accepted1 is not None
        assert accepted1.getpeername()[0] == "127.0.0.1"

        # Negative while c1 active: rejected connection must NOT replace/hijack current client_sock.
        monkeypatch.setattr(ms, "_speaker_ip", lambda: "192.0.2.99")
        c2 = socket.create_connection(("127.0.0.1", svc.pcm_port), timeout=2.0)
        try:
            c2.settimeout(2.0)
            # Server closes rejected socket immediately -> EOF (b"").
            assert c2.recv(16) == b""
            time.sleep(0.1)
            assert svc.client_sock is accepted1, "rejected IP replaced existing client_sock"
        finally:
            c2.close()
    finally:
        svc._close_client()
        c1.close()

    assert _wait_until(lambda: svc.client_sock is None, timeout_s=2.0)
    # Now with no existing client, rejected IP must leave client_sock None.
    c3 = socket.create_connection(("127.0.0.1", svc.pcm_port), timeout=2.0)
    try:
        c3.settimeout(2.0)
        assert c3.recv(16) == b""
        time.sleep(0.15)
        assert svc.client_sock is None
    finally:
        c3.close()

    # Env-based _speaker_ip monkeypatch also works dynamically (restored function).
    monkeypatch.setattr(ms, "_speaker_ip", orig_speaker_ip_fn)
    monkeypatch.setenv("HERMES_SPEAKER_IP", "127.0.0.1")
    c4 = socket.create_connection(("127.0.0.1", svc.pcm_port), timeout=2.0)
    try:
        assert _wait_until(lambda: svc.client_sock is not None, timeout_s=2.0)
    finally:
        c4.close()
        svc._close_client()


def test_pcm_empty_speaker_ip_allows_loopback_only_and_warns(harness, monkeypatch, capsys):
    monkeypatch.delenv("HERMES_SPEAKER_IP", raising=False)
    harness.make_speaker(voice=False)
    svc = harness.make_service(retry_s=999.0)
    captured = capsys.readouterr()
    assert "HERMES_SPEAKER_IP" in captured.out, "startup should advise setting HERMES_SPEAKER_IP"

    c = socket.create_connection(("127.0.0.1", svc.pcm_port), timeout=2.0)
    try:
        assert _wait_until(lambda: svc.client_sock is not None, timeout_s=2.0)
    finally:
        c.close()
        svc._close_client()


def test_single_client_replacement_and_close_releases_everything(harness):
    spk = harness.make_speaker(voice=False)
    svc = harness.make_service(retry_s=999.0)

    # Two sequential PCM clients from allowed IP: second replaces first cleanly.
    a1 = socket.create_connection(("127.0.0.1", svc.pcm_port), timeout=2.0)
    try:
        assert _wait_until(lambda: svc.client_sock is not None, timeout_s=2.0)
        accepted1 = svc.client_sock
        a2 = socket.create_connection(("127.0.0.1", svc.pcm_port), timeout=2.0)
        try:
            assert _wait_until(lambda: svc.client_sock is not accepted1 and svc.client_sock is not None, timeout_s=2.0)
            # Old peer socket on server side was closed -> old client a1 sees EOF.
            a1.settimeout(1.0)
            assert a1.recv(16) == b""
        finally:
            a2.close()
    finally:
        a1.close()
        svc._close_client()

    # Port and threads released after close(): rebind same PCM port immediately.
    port = svc.pcm_port
    svc.close()
    svc.close()
    assert svc.pcm_server.fileno() == -1
    assert not any(t.is_alive() for t in svc._threads)
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(("127.0.0.1", port))
    finally:
        probe.close()


def test_pcm_stream_pump_delivers_bytes_and_voice_pause_stops_cleanly(harness):
    spk = harness.make_speaker(voice=False)

    # Part 1: exact PAUSE_COMPENSATION_SEC math on a quiescent service with no stream started.
    # Hold RLock across setup + voice_pause so worker thread cannot interleave position updates.
    svc_unit = harness.make_service(retry_s=999.0)
    with svc_unit.lock:
        svc_unit.queue = [{"title": "unit", "kind": "url", "url": "http://127.0.0.1/unit.mp3"}]
        svc_unit.queue_idx = 0
        svc_unit.state = "playing"
        svc_unit.paused_by_voice = False
        svc_unit.position = 5.0
        vp_u = svc_unit.voice_pause()
    assert vp_u["paused_for_voice"] is True
    expected_unit = max(0.0, 5.0 - ms.PAUSE_COMPENSATION_SEC)
    assert svc_unit.position == expected_unit, (svc_unit.position, expected_unit)
    # Second voice_pause while already paused_by_voice must not subtract compensation twice.
    vp_u2 = svc_unit.voice_pause()
    assert vp_u2["paused_for_voice"] is True
    assert svc_unit.position == expected_unit

    # Part 2: live PCM streaming voice pause kills ffmpeg, keeps session/queue and freezes position.
    svc = harness.make_service(retry_s=999.0)
    spk.pcm_port = svc.pcm_port

    produced = []

    def fake_spawn(track, offset):
        p = _FakeProc()
        produced.append(p)
        return p

    import types
    svc._spawn_ffmpeg = types.MethodType(lambda self, track, offset: fake_spawn(track, offset), svc)

    out = svc.play("url", "http://127.0.0.1/track.mp3")
    assert out["state"] == "playing"
    assert _wait_until(lambda: len(produced) >= 1 and svc.client_sock is not None, timeout_s=3.0)

    spk_held = spk._held_sockets[-1]
    spk_held.settimeout(2.0)
    data = spk_held.recv(4096)
    assert len(data) > 0 and set(data) == {0}, "expected silent PCM bytes on speaker socket"

    vp = svc.voice_pause()
    assert vp["paused_for_voice"] is True
    with svc.lock:
        pos_after_pause = svc.position
    time.sleep(0.2)
    assert svc.state == "playing" and svc.paused_by_voice is True
    assert svc.queue_idx == 0
    assert pos_after_pause >= 0.0
    # Position must be frozen after voice_pause (no pumping/advancing while paused for voice).
    assert svc.position == pos_after_pause, f"position advanced after voice_pause: {pos_after_pause} -> {svc.position}"
    assert produced[0].poll() == 0, "ffmpeg process was not terminated on voice_pause"
