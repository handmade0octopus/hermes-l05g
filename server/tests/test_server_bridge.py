"""Tests for speaker_audio_server HTTP endpoints, ASR presets, gateway and command flow."""

from __future__ import annotations

import http.client
import io
import json
import queue
import socket
import threading
from types import SimpleNamespace
import urllib.error
import wave

import numpy as np
import pytest

import speaker_audio_server as srv
from bridge_config import PL_ASR_PROMPT


class FakeTTS:
    def speak(self, text, voice=None):
        return np.full(2400, 0.25, dtype=np.float32)


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    events = queue.Queue()
    results = tmp_path / "results"
    results.mkdir()
    notified = []
    monkeypatch.setattr(srv, "TOKEN", "test-token-abc")
    monkeypatch.setattr(srv, "CACHE", tmp_path)
    monkeypatch.setattr(srv, "RESULTS", results)
    monkeypatch.setattr(srv, "EVENTS", events)
    monkeypatch.setattr(srv, "TTS", FakeTTS())
    monkeypatch.setattr(srv, "_TTS_BACKEND", None)
    monkeypatch.setattr(srv, "SPEAKER_IP", "192.0.2.20")
    monkeypatch.setattr(srv, "WAKE_KWS", None)
    monkeypatch.setattr(srv, "WAKE_ENGINE", None)
    monkeypatch.setattr(srv, "notify_speaker", lambda cmd, attempts=8, quiet=False: notified.append(cmd) or True)
    monkeypatch.setattr(srv, "_GW_SESSION_ID", None)
    monkeypatch.setattr(srv, "_GW_KEY", None)
    monkeypatch.setattr(srv, "SESSION_STATE_FILE", tmp_path / "session-state.json")
    monkeypatch.setenv("HERMES_SPEAKER_RUN_POLL_SECONDS", "0.02")
    srv.init_command_queue(maxsize=8)
    q_stop = threading.Event()
    worker_th = srv.start_command_workers(count=1, stop_event=q_stop)[0]
    server = srv._ThreadingHTTPServer(("127.0.0.1", 0), srv.Handler)
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()

    def request(method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
        hdrs = dict(headers or {})
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        status = resp.status
        content_type = resp.getheader("Content-Type")
        conn.close()
        return status, data, content_type

    yield SimpleNamespace(
        request=request, events=events, results=results, notified=notified,
        tmp_path=tmp_path, queue=srv.COMMAND_QUEUE,
    )
    q_stop.set()
    worker_th.join(timeout=3)
    server.shutdown()
    server.server_close()
    th.join(timeout=2)


AUTH = {"Authorization": "Bearer test-token-abc"}


def test_healthz_ok_and_degraded(bridge, monkeypatch):
    st, body, _ = bridge.request("GET", "/healthz")
    assert st == 200 and body == b"ok\n"
    monkeypatch.setattr(srv, "WAKE_KWS", SimpleNamespace(healthy=False))
    st, body, _ = bridge.request("GET", "/healthz")
    assert st == 503 and b"degraded" in body


def test_result_endpoint_auth_and_one_shot_download(bridge):
    rid = srv.publish_result(b"RIFF" + b"\x00" * 100)
    st, _, _ = bridge.request("GET", f"/v1/audio/result/{rid}")
    assert st == 401
    st, data, _ = bridge.request("GET", f"/v1/audio/result/{rid}", headers=AUTH)
    assert st == 200 and data.startswith(b"RIFF")
    assert not (bridge.results / f"{rid}.wav").exists()
    st, _, _ = bridge.request("GET", f"/v1/audio/result/{rid}", headers=AUTH)
    assert st == 404


def test_result_endpoint_concurrent_one_shot_claim(bridge):
    """8 simultaneous authenticated GETs for one result: exactly one 200, seven 404, file already gone on 200."""
    import concurrent.futures
    rid = srv.publish_result(b"RIFF" + b"concurrent-one-shot" * 64)
    fpath = bridge.results / f"{rid}.wav"
    assert fpath.exists()

    def fetch(_):
        return bridge.request("GET", f"/v1/audio/result/{rid}", headers=AUTH)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results_list = list(pool.map(fetch, range(8)))
    statuses = [st for st, _, _ in results_list]
    assert statuses.count(200) == 1, statuses
    assert statuses.count(404) == 7, statuses
    for st, body, _ in results_list:
        if st == 200:
            assert body.startswith(b"RIFF")
    assert not fpath.exists()


def test_say_endpoint_validation_and_flow(bridge):
    st, _, _ = bridge.request("POST", "/v1/audio/say", body=b'{"text":"hi"}', headers={"Content-Type": "application/json"})
    assert st == 401
    st, _, _ = bridge.request("POST", "/v1/audio/say", body=b'{"text":""}', headers={**AUTH, "Content-Type": "application/json"})
    assert st == 400
    long_body = json.dumps({"text": "x" * 301}).encode()
    st, _, _ = bridge.request("POST", "/v1/audio/say", body=long_body, headers=AUTH)
    assert st == 400

    st, body, _ = bridge.request("POST", "/v1/audio/say", body=b'{"text":"Checking lights"}', headers=AUTH)
    assert st == 200 and json.loads(body) == {"ok": True}
    assert bridge.events.get_nowait() == ("START", "STATUS")
    assert len(bridge.notified) == 1 and bridge.notified[0].startswith("STATUS ")
    rid = bridge.notified[0].split()[1]
    assert (bridge.results / f"{rid}.wav").is_file()


def test_query_endpoint_transcribe_llm_and_wav_response(bridge, monkeypatch):
    seen_args = []

    def fake_transcribe(arg, **kw):
        # Must receive float32 numpy samples, never a string path (PyAV 19 breaks path decoding).
        assert isinstance(arg, np.ndarray) and arg.dtype == np.float32
        seen_args.append(arg)
        return [SimpleNamespace(text=" what time is it ", words=None)], None

    fake_whisper = SimpleNamespace(transcribe=fake_transcribe)
    monkeypatch.setattr(srv, "WHISPER", fake_whisper)
    monkeypatch.setattr(srv, "ask_hermes", lambda cmd: f"Answer to: {cmd}")

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(np.zeros(3200, dtype="<i2").tobytes())
    wav_bytes = buf.getvalue()

    st, _, _ = bridge.request("POST", "/v1/audio/query", body=wav_bytes)
    assert st == 401
    st, body, ctype = bridge.request("POST", "/v1/audio/query", body=wav_bytes, headers=AUTH)
    assert st == 200 and body.startswith(b"RIFF") and ctype == "audio/wav"
    # Returned WAV must be 48 kHz stereo S16 (speaker format)
    with wave.open(io.BytesIO(body)) as wf:
        assert wf.getframerate() == 48000 and wf.getnchannels() == 2 and wf.getsampwidth() == 2
    assert (bridge.tmp_path / "last-transcript.txt").read_text(encoding="utf-8").strip() == "what time is it"
    assert (bridge.tmp_path / "last-response.txt").read_text(encoding="utf-8") == "Answer to: what time is it"
    assert len(seen_args) == 1 and abs(len(seen_args[0]) - 3200) <= 2  # 0.2 s at 16 kHz (or resampled)


def test_query_endpoint_empty_transcript_204_and_oversize_413(bridge, monkeypatch):
    monkeypatch.setattr(srv, "transcribe", lambda path: "")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(np.zeros(1600, dtype="<i2").tobytes())
    st, body, _ = bridge.request("POST", "/v1/audio/query", body=buf.getvalue(), headers=AUTH)
    assert st == 204 and body == b""
    st, _, _ = bridge.request("POST", "/v1/audio/query", body=b"tiny", headers=AUTH)
    assert st == 413


def test_query_endpoint_error_status_mapping(bridge, monkeypatch):
    monkeypatch.setattr(srv, "transcribe", lambda path: "what time is it")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(np.zeros(1600, dtype="<i2").tobytes())
    wav = buf.getvalue()

    for exc, expected in (
        (srv.CommandBusy("queue full"), 503),
        (srv.CommandCancelled("cancelled"), 503),
        (TimeoutError("wait timed out"), 504),
        (RuntimeError("llm boom"), 502),
    ):
        def raise_exc(text, _exc=exc):
            raise _exc

        monkeypatch.setattr(srv, "submit_http_command", raise_exc)
        st, body, ctype = bridge.request("POST", "/v1/audio/query", body=wav, headers=AUTH)
        assert st == expected, (type(exc), st, body)
        assert ctype == "application/json"
        assert json.loads(body)["ok"] is False


def test_decode_wav_float32_stereo_s32_selects_channel_without_averaging(tmp_path, monkeypatch):
    buf = io.BytesIO()
    # Stereo S32_LE 16 kHz: ch0 = 32768*65536 (0.5 full scale in int16 terms -> 16384), ch1 = 0
    vals = np.array([1073741824, 0] * 160, dtype="<i4")  # ch0 = 0.5 -> float 0.5, ch1 = 0.0
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(4)
        wf.setframerate(16000)
        wf.writeframes(vals.tobytes())
    p = tmp_path / "stereo_s32.wav"
    p.write_bytes(buf.getvalue())
    monkeypatch.setenv("HERMES_MIC_CHANNEL", "0")
    mono0 = srv.decode_wav_float32_mono(str(p))
    assert mono0.dtype == np.float32 and len(mono0) == 160
    assert np.allclose(mono0, 0.5, atol=1e-6)  # channel 0 only, NOT averaged with ch1 zero
    monkeypatch.setenv("HERMES_MIC_CHANNEL", "1")
    mono1 = srv.decode_wav_float32_mono(str(p))
    assert np.allclose(mono1, 0.0, atol=1e-6)


def test_decode_wav_resamples_48k_to_16k(tmp_path):
    sr = 48000
    t = np.arange(sr, dtype=np.float64) / sr  # 1 second sine at 200 Hz
    pcm = (np.sin(2 * np.pi * 200 * t) * 10000).astype("<i2")
    p = tmp_path / "sine48k.wav"
    with wave.open(str(p), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    out = srv.decode_wav_float32_mono(str(p))
    assert len(out) == 16000 and abs(float(np.max(np.abs(out))) - 10000 / 32768.0) < 0.01


def test_whisper_asr_kwargs_clean_and_configurable():
    kw = srv.whisper_asr_kwargs("improved_prompt", language="pl")
    assert kw["initial_prompt"] == PL_ASR_PROMPT
    assert kw["beam_size"] == 5 and kw["vad_filter"] is True
    kw_en = srv.whisper_asr_kwargs("improved_prompt", language="en", prompt="Custom prompt")
    assert kw_en["language"] == "en" and kw_en["initial_prompt"] == "Custom prompt"
    bridge_kw = srv.whisper_asr_kwargs("bridge")
    assert bridge_kw == dict(language="pl", beam_size=1, vad_filter=False, condition_on_previous_text=False)


def test_run_voice_command_preserves_interior_wake_word(bridge, monkeypatch):
    captured = []
    monkeypatch.setattr(srv, "transcribe_command_audio", lambda audio: "Hermes, trigger word Hermes is broken")
    monkeypatch.setattr(srv, "LANGUAGE", "pl")
    monkeypatch.setattr(srv, "process_voice_command", lambda cmd: (captured.append(cmd) or ("ok", "a" * 32, 1.0)))
    srv.run_voice_command("fallback", b"\x00\x00" * 32000)
    assert captured == ["trigger word Hermes is broken"]
    assert bridge.events.get_nowait() == ("START", "PLAY")
    assert bridge.notified[-1].startswith("PLAY ")


def test_gateway_key_sources(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "_GW_KEY", None)
    env_file = tmp_path / ".env"
    env_file.write_text('FOO=1\nexport API_SERVER_KEY="gw-secret-123"\n', encoding="utf-8")
    monkeypatch.setenv("HERMES_SPEAKER_GATEWAY_ENV_FILE", str(env_file))
    assert srv.gateway_api_key() == "gw-secret-123"

    monkeypatch.setattr(srv, "_GW_KEY", None)
    monkeypatch.setenv("HERMES_SPEAKER_GATEWAY_KEY", "direct-key")
    assert srv.gateway_api_key() == "direct-key"


def test_gateway_session_dedup_and_retry_on_409_404(monkeypatch):
    calls = []
    sleeps = []
    monkeypatch.setattr(srv, "_GW_SESSION_ID", None)
    monkeypatch.setattr("time.sleep", lambda s: sleeps.append(s))
    monkeypatch.setenv("HERMES_SPEAKER_GATEWAY_SESSION", "test-speaker-session")
    monkeypatch.setenv("HERMES_SPEAKER_GATEWAY_TRANSPORT", "chat")
    monkeypatch.setattr(srv, "GW_SESSION_TITLE", "test-speaker-session")

    def fake_request(method, path, payload=None, timeout=150.0):
        calls.append((method, path))
        if method == "GET" and path.startswith("/api/sessions"):
            return {"data": []}
        if method == "POST" and path == "/api/sessions":
            assert payload == {"title": "test-speaker-session", "source": "api_server"}
            return {"session": {"id": "ses_123"}}
        if path.endswith("/chat"):
            n = sum(1 for m, p in calls if p.endswith("/chat"))
            if n == 1:
                raise urllib.error.HTTPError("http://x", 409, "Conflict", hdrs=None, fp=io.BytesIO(b"busy"))
            return {"status": "completed", "message": {"content": "Hello"}}
        raise AssertionError((method, path))

    monkeypatch.setattr(srv, "gateway_request", fake_request)
    monkeypatch.setattr(srv, "gateway_api_key", lambda: "k")
    ans = srv.ask_hermes_gateway("hi")
    assert ans == "Hello"
    assert sleeps == [2.0]
    # Session id cached and reused without another GET/POST
    before = len(calls)
    srv.gateway_session_id()
    assert len(calls) == before


def test_ask_hermes_no_cli_fallback_on_gateway_failure_by_default(monkeypatch):
    monkeypatch.setenv("HERMES_SPEAKER_USE_GATEWAY", "1")
    monkeypatch.delenv("HERMES_SPEAKER_ALLOW_CLI_FALLBACK", raising=False)
    monkeypatch.setattr(srv, "ask_hermes_gateway", lambda p, **kw: (_ for _ in ()).throw(RuntimeError("gateway down")))
    ran = {}

    def fake_run(cmd, **kwargs):
        ran["cmd"] = cmd
        raise AssertionError("CLI must NOT run by default on gateway failure")

    monkeypatch.setattr(srv, "subprocess", SimpleNamespace(run=fake_run, CalledProcessError=Exception))
    with pytest.raises(RuntimeError, match="gateway down"):
        srv.ask_hermes("turn on lights")
    assert ran == {}


def test_ask_hermes_cli_fallback_opt_in_and_direct_cli(monkeypatch):
    class FakeCompleted:
        stdout = "Session 123\nThe lights are on.\n"

    ran = {}

    def fake_run(cmd, **kwargs):
        ran["cmd"] = cmd
        ran["kwargs"] = kwargs
        return FakeCompleted()

    monkeypatch.setattr(srv, "subprocess", SimpleNamespace(run=fake_run, CalledProcessError=Exception))
    monkeypatch.setattr(srv, "hermes_cli_path", lambda: srv.Path("/usr/bin/true"))

    # Opt-in fallback on gateway failure:
    monkeypatch.setenv("HERMES_SPEAKER_USE_GATEWAY", "1")
    monkeypatch.setenv("HERMES_SPEAKER_ALLOW_CLI_FALLBACK", "1")
    monkeypatch.setattr(srv, "ask_hermes_gateway", lambda p, **kw: (_ for _ in ()).throw(RuntimeError("gateway down")))
    ans = srv.ask_hermes("turn on lights")
    assert ans == "The lights are on."
    assert ran["cmd"][1:5] == ["chat", "-c", srv.SESSION, "--create-if-missing"]

    # Direct CLI when gateway explicitly disabled (gateway must not be called):
    ran.clear()
    monkeypatch.setenv("HERMES_SPEAKER_USE_GATEWAY", "0")
    monkeypatch.setenv("HERMES_SPEAKER_ALLOW_CLI_FALLBACK", "0")
    monkeypatch.setattr(srv, "ask_hermes_gateway", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("gateway called")))
    assert srv.ask_hermes("turn on lights") == "The lights are on."
    assert ran["cmd"][1:5] == ["chat", "-c", srv.SESSION, "--create-if-missing"]


def test_transcribe_command_audio_passes_float32_numpy(bridge, monkeypatch):
    seen = []

    def fake_transcribe(samples, **kw):
        assert isinstance(samples, np.ndarray) and samples.dtype == np.float32
        seen.append(samples)
        return [SimpleNamespace(text=" turn on light ")], None

    monkeypatch.setattr(srv, "WHISPER", SimpleNamespace(transcribe=fake_transcribe))
    out = srv.transcribe_command_audio((np.ones(3200, dtype="<i2") * 1000).tobytes())
    assert out == "turn on light"
    assert len(seen) == 1 and len(seen[0]) == 3200 and abs(float(seen[0][0]) - 1000 / 32768.0) < 1e-6


def test_playback_event_listener_token_and_peer_checks(monkeypatch):
    events = queue.Queue()
    monkeypatch.setattr(srv, "EVENTS", events)
    monkeypatch.setattr(srv, "TOKEN", "cb-secret")
    monkeypatch.setattr(srv, "SPEAKER_IP", "127.0.0.1")
    assert srv._playback_peer_allowed(("192.0.2.50", 1234)) is False
    monkeypatch.setattr(srv, "SPEAKER_IP", "192.0.2.50")
    assert srv._playback_peer_allowed(("127.0.0.1", 1234)) is False
    assert srv._playback_peer_allowed(("192.0.2.50", 1234)) is True
    monkeypatch.setattr(srv, "SPEAKER_IP", "127.0.0.1")

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(4)
    stop_ev = threading.Event()
    th = threading.Thread(target=srv.run_playback_event_listener, args=(sock, stop_ev), daemon=True)
    th.start()
    port = sock.getsockname()[1]
    try:
        for payload in (b"wrong-token PLAY\n", b"cb-secret UNKNOWN\n"):
            with socket.create_connection(("127.0.0.1", port), timeout=2) as c:
                c.sendall(payload)
        with pytest.raises(queue.Empty):
            events.get(timeout=0.2)

        with socket.create_connection(("127.0.0.1", port), timeout=2) as c:
            c.sendall(b"cb-secret PLAY\n")
        assert events.get(timeout=2) == ("DONE", "PLAY")
        with socket.create_connection(("127.0.0.1", port), timeout=2) as c:
            c.sendall(b"cb-secret ERROR\n")
        assert events.get(timeout=2) == ("ERROR", "")
    finally:
        stop_ev.set()
        th.join(timeout=2)
        sock.close()
    assert not th.is_alive()


def test_wake_connection_pcm_token_gate(monkeypatch):
    monkeypatch.setattr(srv, "TOKEN", "pcm-secret")
    monkeypatch.setattr(srv, "SPEAKER_IP", "")
    monkeypatch.setenv("HERMES_MIC_CHANNEL", "0")
    pushed = []
    engine = SimpleNamespace(
        state="IDLE",
        clear=lambda: None,
        push=lambda mono: pushed.append(mono),
    )
    monkeypatch.setattr(srv, "WAKE_ENGINE", engine)
    monkeypatch.setattr(srv, "AUTO_VOLUME", SimpleNamespace(reset_window=lambda: None))

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(2)
    port = listener.getsockname()[1]
    threads = []

    def serve_one():
        conn, addr = listener.accept()
        srv.handle_wake_connection(conn, addr)

    # Wrong token: no PCM reaches engine.push.
    t1 = threading.Thread(target=serve_one)
    t1.start()
    threads.append(t1)
    with socket.create_connection(("127.0.0.1", port), timeout=2) as c:
        c.sendall(b"bad-token\n" + b"\x01\x00\x00\x00" * 64)
    t1.join(timeout=2)
    assert not t1.is_alive() and pushed == []

    # Right token + 16 frames of stereo S32: ch0 = 65536*1000 -> int16 1000, ch1 = 0.
    t2 = threading.Thread(target=serve_one)
    t2.start()
    threads.append(t2)
    stereo = np.zeros((16, 2), dtype="<i4")
    stereo[:, 0] = 65536 * 1000
    with socket.create_connection(("127.0.0.1", port), timeout=2) as c:
        c.sendall(b"pcm-secret\n" + stereo.tobytes())
    t2.join(timeout=3)
    listener.close()
    assert not t2.is_alive()
    assert pushed and len(pushed[0]) == 16
    assert pushed[0].dtype == np.int16 and int(pushed[0][0]) == 1000


def test_health_status_helper(monkeypatch):
    monkeypatch.setattr(srv, "WAKE_KWS", None)
    monkeypatch.setattr(srv, "WAKE_ENGINE", SimpleNamespace(kws_healthy=False))
    ok, reason = srv.health_status()
    assert not ok and reason == "kws_feed_unhealthy"
    monkeypatch.setattr(srv, "WAKE_ENGINE", SimpleNamespace(kws_healthy=True))
    assert srv.health_status() == (True, "ok")
