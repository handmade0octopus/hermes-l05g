"""Tests for single command queue, barge-in fencing, word filter, gateway runs, and volume proxy.

All HTTP servers bind 127.0.0.1 on ephemeral port 0 and are shut down in fixtures/finally.
No GPU, no external network, no real models.
"""

from __future__ import annotations

import http.client
import http.server
import io
import json
import queue
import socket
import threading
import time
from types import SimpleNamespace
import urllib.error
import wave

import numpy as np
import pytest

import realtime_whisper_wake as rw
import speaker_audio_server as srv


def wait_for(predicate, timeout=3.0, interval=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def _item(text, http=True):
    return {
        "command": text,
        "audio": None,
        "http": http,
        "event": threading.Event(),
        "box": {},
        "epoch": None,
        "cancel_event": threading.Event(),
    }


# ---------------------------------------------------------------------------
# Queue accounting & barge-in cancellation
# ---------------------------------------------------------------------------

class TestQueueAndBargeInAccounting:
    def test_kept_http_partial_requeue_full_no_break_exact_unfinished(self, monkeypatch):
        events = queue.Queue()
        monkeypatch.setattr(srv, "EVENTS", events)
        q = queue.Queue(maxsize=4)
        h0, h1, h2 = _item("http zero words", True), _item("http one words", True), _item("http two words", True)
        v0 = _item("voice command here", False)
        for it in (h0, v0, h1, h2):
            q.put_nowait(it)
        assert q.qsize() == 4 and q.unfinished_tasks == 4

        orig_put = q.put_nowait
        calls = {"n": 0}

        def flaky_put(item):
            calls["n"] += 1
            if calls["n"] == 1:
                return orig_put(item)
            raise queue.Full

        monkeypatch.setattr(q, "put_nowait", flaky_put)
        monkeypatch.setattr(srv, "COMMAND_QUEUE", q)
        monkeypatch.setattr(srv, "ACTIVE_RUN_REF", {"run_id": None})
        monkeypatch.setattr(srv, "CURRENT_EXEC", {"item": None})

        srv.on_voice_barge_in()

        assert v0["event"].wait(timeout=1.0)
        assert isinstance(v0["box"].get("error"), srv.CommandCancelled)
        assert v0["cancel_event"].is_set()

        # Both items that could not be re-put must be failed (never `break` after 1st Full).
        for h in (h1, h2):
            assert h["event"].wait(timeout=1.0), "HTTP item event not set after queue.Full"
            assert isinstance(h["box"].get("error"), srv.CommandBusy)
            assert h["cancel_event"].is_set()

        assert q.qsize() == 1 and q.unfinished_tasks == 1
        got = q.get_nowait()
        assert got is h0
        got["box"]["audio"] = b"wav"
        got["event"].set()
        q.task_done()
        assert q.unfinished_tasks == 0
        jt = threading.Thread(target=q.join, daemon=True)
        jt.start()
        jt.join(timeout=1.0)
        assert not jt.is_alive(), "queue.join() hung"
        assert events.empty(), "on_voice_barge_in must NEVER put EVENTS"

    def test_full_queue_three_http_items_overflow_every_event_set_and_unfinished_zero(self, monkeypatch):
        # Exact scenario: full COMMAND_QUEUE (maxsize=3) with 3 HTTP items; all re-puts raise Full.
        class FullOnReputQueue(queue.Queue):
            def __init__(self):
                super().__init__(maxsize=3)
                self.seed_done = False

            def put_nowait(self, item):
                if not self.seed_done:
                    return super().put_nowait(item)
                raise queue.Full

        q = FullOnReputQueue()
        http_items = [_item(f"http command number {i}", True) for i in range(3)]
        for it in http_items:
            q.put_nowait(it)
        q.seed_done = True
        monkeypatch.setattr(srv, "COMMAND_QUEUE", q)
        monkeypatch.setattr(srv, "EVENTS", queue.Queue())

        srv.on_voice_barge_in()

        assert q.qsize() == 0 and q.unfinished_tasks == 0
        for h in http_items:
            assert h["event"].wait(timeout=1.0)
            assert isinstance(h["box"].get("error"), srv.CommandBusy)
            assert h["cancel_event"].is_set()
        assert q.unfinished_tasks == 0
        q.join()  # must return immediately

    def test_kept_http_requeued_and_processed_by_real_worker_unfinished_zero(self, monkeypatch, tmp_path):
        monkeypatch.setattr(srv, "CACHE", tmp_path)
        results = tmp_path / "results"
        results.mkdir()
        monkeypatch.setattr(srv, "RESULTS", results)
        monkeypatch.setattr(srv, "EVENTS", queue.Queue())
        monkeypatch.setattr(srv, "CURRENT_EXEC", {"item": None})
        monkeypatch.setattr(srv, "VOICE_EPOCH", 5)
        q = srv.init_command_queue(maxsize=4)

        audio_wav = b"RIFF" + b"\x00" * 120

        def fake_process(text, cancel_event=None, epoch=None):
            srv.raise_if_turn_cancelled(cancel_event, epoch)
            rid = f"{text[-1] * 32}"[:32]
            rid = "".join(c if c in "0123456789abcdef" else "a" for c in rid)[:32]
            (results / f"{rid}.wav").write_bytes(audio_wav)
            return f"reply to {text}", rid, 0.01

        monkeypatch.setattr(srv, "process_voice_command", fake_process)

        h_items = [srv.submit_voice_command(f"http query number {i}", http=True) for i in range(3)]
        v_item = srv.submit_voice_command("voice command that gets dropped", None, http=False)
        assert all(h_items) and v_item is not None
        assert q.unfinished_tasks == 4

        srv.on_voice_barge_in()
        assert v_item["event"].wait(timeout=1.0)
        assert isinstance(v_item["box"]["error"], srv.CommandCancelled)
        assert q.qsize() == 3 and q.unfinished_tasks == 3

        stop_ev = threading.Event()
        th = threading.Thread(target=srv.command_queue_worker, args=(stop_ev,), daemon=True)
        th.start()
        try:
            assert _queue_join(q, 3.0), "queue.join() did not complete within timeout"
            for h in h_items:
                assert h["event"].wait(timeout=1.0)
                assert h["box"].get("audio") == audio_wav, h["box"]
            assert q.unfinished_tasks == 0
        finally:
            stop_ev.set()
            th.join(timeout=2.0)
        assert not th.is_alive()


def _queue_join(q, timeout):
    done = threading.Event()

    def waiter():
        q.join()
        done.set()

    t = threading.Thread(target=waiter, daemon=True)
    t.start()
    return done.wait(timeout=timeout)


def test_barge_in_cancels_exec_and_async_stop_and_clears_dedup(monkeypatch):
    events = queue.Queue()
    monkeypatch.setattr(srv, "EVENTS", events)
    monkeypatch.setattr(srv, "COMMAND_QUEUE", queue.Queue(maxsize=4))
    monkeypatch.setattr(srv, "RECENT_ACCEPTED", {"repeat command": time.monotonic()})
    exec_cancel = threading.Event()
    monkeypatch.setattr(srv, "CURRENT_EXEC", {"item": {"cancel_event": exec_cancel}})
    monkeypatch.setattr(srv, "ACTIVE_RUN_REF", {"run_id": "run_active_123"})
    monkeypatch.setattr(srv, "VOICE_EPOCH", 10)
    stopped = []
    monkeypatch.setattr(srv, "_stop_gateway_run_async", lambda rid: stopped.append(rid))

    srv.on_voice_barge_in()

    assert srv.VOICE_EPOCH == 11
    assert exec_cancel.is_set()
    assert stopped == ["run_active_123"]
    assert srv.RECENT_ACCEPTED == {}
    assert events.empty()


def test_submit_voice_command_full_does_not_drop_http_for_voice_and_balances_counts(monkeypatch):
    events = queue.Queue()
    monkeypatch.setattr(srv, "EVENTS", events)
    q = srv.init_command_queue(maxsize=2)
    h1 = srv.submit_voice_command("first http query words", http=True)
    h2 = srv.submit_voice_command("second http query words", http=True)
    assert q.qsize() == 2 and q.unfinished_tasks == 2
    # Queue full of HTTP items: a new voice command must not discard HTTP requests.
    dropped = srv.submit_voice_command("new voice command words", http=False)
    assert dropped is None
    assert q.qsize() == 2 and q.unfinished_tasks == 2
    assert events.get_nowait()[0] == "ERROR"  # releases engine wake state

    # Newer HTTP command with full queue of HTTP items evicts oldest HTTP explicitly (never hangs).
    # (Requeueing h1 after the rejected voice drop rotated h1 behind h2, so oldest is now h2.)
    h3 = srv.submit_voice_command("third http query words", http=True)
    assert h3 is not None
    evicted = [h for h in (h1, h2) if h["event"].is_set()]
    assert len(evicted) == 1
    assert isinstance(evicted[0]["box"]["error"], srv.CommandBusy)
    assert q.qsize() == 2 and q.unfinished_tasks == 2
    for _ in range(q.qsize()):
        q.get_nowait()
        q.task_done()
    assert q.unfinished_tasks == 0


# ---------------------------------------------------------------------------
# Single-word allowlist and intake filter
# ---------------------------------------------------------------------------

class TestWordFilter:
    def test_default_polish_allowlist_playback_only_power_verbs_rejected(self, monkeypatch):
        monkeypatch.setattr(srv, "LANGUAGE", "pl")
        for w in ("stop", "pauza", "wstrzymaj", "wznów", "dalej", "STOP", "Pauza.", "Wznów!"):
            ok, reason = srv.command_allowed(w)
            assert ok, f"{w!r} should be allowed: {reason}"
        for w in ("włącz", "wyłącz", "turn", "swiatlo", "światło", "lampka", "włącznik", "stopa", "wznówka"):
            ok, reason = srv.command_allowed(w)
            assert not ok and reason == "too few words", (w, ok, reason)
        assert srv.command_allowed("włącz światło w kuchni")[0]

    def test_default_english_allowlist_exact_match_rejects_turn(self, monkeypatch):
        monkeypatch.setattr(srv, "LANGUAGE", "en")
        for w in ("stop", "pause", "mute", "unmute", "next", "resume", "Pause!"):
            ok, reason = srv.command_allowed(w)
            assert ok, f"{w!r} should be allowed in EN: {reason}"
        for w in ("turn", "play", "on", "off", "włącz", "wyłącz", "light", "stops"):
            ok, reason = srv.command_allowed(w)
            assert not ok and reason == "too few words", (w, ok, reason)
        assert srv.command_allowed("turn off the kitchen lights")[0]

    def test_noise_repetition_and_max_words_enforced(self, monkeypatch):
        monkeypatch.setattr(srv, "LANGUAGE", "en")
        for phrase in ("thank you", "Thanks for watching", "please subscribe", "subtitles by translator"):
            ok, reason = srv.command_allowed(phrase)
            assert not ok and reason == "known noise phrase", (phrase, reason)
        ok, reason = srv.command_allowed("stop stop stop")
        assert not ok and reason == "repetitive hallucination"
        ok, reason = srv.command_allowed(" ".join(["light"] * 35))
        assert not ok and "too long" in reason
        assert srv.command_allowed("please turn on the kitchen lights now")[0]

    def test_env_overrides_min_words_and_single_word_list(self, monkeypatch):
        monkeypatch.setattr(srv, "LANGUAGE", "en")
        monkeypatch.setenv("HERMES_SPEAKER_MIN_COMMAND_WORDS", "3")
        monkeypatch.setenv("HERMES_SPEAKER_SINGLE_WORD_COMMANDS", "stop")
        assert not srv.command_allowed("stop now")[0]
        assert not srv.command_allowed("turn on")[0]  # 2 words < min 3
        assert srv.command_allowed("stop")[0]
        assert not srv.command_allowed("pause")[0]
        assert srv.command_allowed("turn on light now")[0]

        monkeypatch.setenv("HERMES_SPEAKER_MIN_COMMAND_WORDS", "1")
        assert srv.command_allowed("light")[0]
        monkeypatch.setenv("HERMES_SPEAKER_SINGLE_WORD_COMMANDS", "")
        monkeypatch.setenv("HERMES_SPEAKER_MIN_COMMAND_WORDS", "2")
        assert not srv.command_allowed("stop")[0]

    def test_engine_and_intake_word_gate_parity(self, monkeypatch):
        candidates = ["stop", "pause", "pauza", "wznów", "turn", "włącz", "turn on light", "włącz światło", "stop now"]
        for lang, env_over in (
            ("pl", {}),
            ("en", {}),
            ("en", {"HERMES_SPEAKER_MIN_COMMAND_WORDS": "1"}),
            ("pl", {"HERMES_SPEAKER_SINGLE_WORD_COMMANDS": "stop"}),
            ("en", {"HERMES_SPEAKER_MIN_COMMAND_WORDS": "3", "HERMES_SPEAKER_SINGLE_WORD_COMMANDS": "pause"}),
        ):
            for k in ("HERMES_SPEAKER_MIN_COMMAND_WORDS", "HERMES_SPEAKER_SINGLE_WORD_COMMANDS"):
                monkeypatch.delenv(k, raising=False)
            monkeypatch.setenv("HERMES_SPEAKER_LANGUAGE", lang)
            for k, v in env_over.items():
                monkeypatch.setenv(k, v)
            monkeypatch.setattr(srv, "LANGUAGE", lang)
            eng = rw.RealtimeWhisperWake(None, queue.Queue(), lambda c: True, lambda c, a: None)
            try:
                for text in candidates:
                    ok_intake, _ = srv.command_allowed(text)
                    ok_eng, _ = rw.command_word_count_allowed(
                        text, min_words=eng.min_command_words, single_words=eng.single_word_commands, language=lang,
                    )
                    assert ok_intake == ok_eng, (lang, env_over, text, ok_intake, ok_eng)
            finally:
                eng.close()

    def test_live_session_rejected_candidates_never_move_pending_or_last_word(self, monkeypatch):
        monkeypatch.setenv("HERMES_SPEAKER_SINGLE_WORD_COMMANDS", "stop,pauza")
        clock_t = [5000.0]
        clock_cond = threading.Condition()

        def mono():
            with clock_cond:
                return clock_t[0]

        mode_text = [" światło"]

        class FakeW:
            def __init__(self):
                self.n = 0
                self.lock = threading.Lock()

            def transcribe(self, samples, **kw):
                with self.lock:
                    self.n += 1
                    full = mode_text[0]
                win_dur = len(samples) / 16000.0
                wd = full.strip().split()
                wl = [
                    type("W", (), {
                        "word": " " + w,
                        "start": max(0.0, win_dur - 0.2 - (len(wd) - j) * 0.3),
                        "end": max(0.1, win_dur - 0.2 - (len(wd) - 1 - j) * 0.3),
                        "probability": 0.95,
                    })()
                    for j, w in enumerate(wd)
                ]
                seg = type("S", (), {
                    "text": full, "words": wl, "no_speech_prob": 0.05, "avg_logprob": -0.2,
                    "start": 0.0, "end": win_dur,
                })()
                return [seg], None

        fw = FakeW()
        eng = rw.RealtimeWhisperWake(
            fw, queue.Queue(), lambda c: True, lambda c, a: None,
            endpoint_mode="whisper_pure", whisper_silence_seconds=4.0, clock_fn=mono,
        )
        try:
            with eng.lock:
                eng.state = "ARMED"
                eng.session_active = True
                eng.session_deadline = 5600.0
                eng.armed_at = 5000.0
                eng.deadline = 5020.0
            eng.clear()
            pcm = np.full(1600, 2000, dtype="<i2")

            def pump(seconds_virtual):
                for _ in range(int(round(seconds_virtual / 0.1))):
                    with clock_cond:
                        clock_t[0] += 0.1
                    eng.push(pcm)
                    time.sleep(0.004)

            pump(3.0)
            assert wait_for(lambda: fw.n >= 1, timeout=2.0)
            pump(0.3)
            with eng.lock:
                assert eng.pending_command == "" and eng.last_word_end_mono == 0.0

            mode_text[0] = " stop"
            pump(2.0)
            assert wait_for(lambda: eng.pending_command == "stop" and eng.last_word_end_mono > 0, timeout=2.0)
            with eng.lock:
                lw_after_stop = eng.last_word_end_mono

            mode_text[0] = " włącz lampkę"
            pump(2.0)
            assert wait_for(
                lambda: eng.pending_command == "włącz lampkę" and eng.last_word_end_mono > lw_after_stop,
                timeout=2.0,
            )
        finally:
            eng.close()


# ---------------------------------------------------------------------------
# Intake filter drop releases wake engine state cleanly
# ---------------------------------------------------------------------------

class TestIntakeDropReleasesEngine:
    def _make_engine(self, session_active=True):
        events = queue.Queue()
        notes = []

        class QuietWhisper:
            def transcribe(self, samples, **kw):
                return [], None

        eng = rw.RealtimeWhisperWake(
            QuietWhisper(), events, notes.append, lambda c, a: None,
            endpoint_mode="whisper_last_word",
        )
        return eng, events, notes

    def test_intake_filter_rejection_releases_busy_and_armed_to_session_or_idle(self, monkeypatch):
        monkeypatch.setattr(srv, "LANGUAGE", "pl")
        # Session BUSY -> intake reject ("włącz") -> SESSION + WHITE.
        eng, events, notes = self._make_engine(session_active=True)
        monkeypatch.setattr(srv, "EVENTS", events)
        try:
            with eng.lock:
                eng.session_active = True
                eng.state = "BUSY"
                eng.session_deadline = time.monotonic() + 600.0
            assert srv.submit_voice_command("włącz", b"\x00\x00" * 100, http=False) is None
            assert wait_for(lambda: eng.state == "SESSION", timeout=2.0)
            assert notes[-1] == "WHITE"
            assert eng.session_deadline > time.monotonic() + 500

            # Non-session ARMED -> intake reject duplicate/noise -> IDLE + IDLE notify.
            eng2, events2, notes2 = self._make_engine(session_active=False)
            monkeypatch.setattr(srv, "EVENTS", events2)
            try:
                with eng2.lock:
                    eng2.session_active = False
                    eng2.state = "ARMED"
                assert srv.submit_voice_command("thank you", None, http=False) is None
                assert wait_for(lambda: eng2.state == "IDLE", timeout=2.0)
                assert notes2[-1] == "IDLE"
            finally:
                eng2.close()
        finally:
            eng.close()

    def test_worker_post_transcription_filter_failure_emits_error_for_voice_not_http(self, monkeypatch, tmp_path):
        events = queue.Queue()
        monkeypatch.setattr(srv, "EVENTS", events)
        monkeypatch.setattr(srv, "CACHE", tmp_path)
        monkeypatch.setattr(srv, "RESULTS", tmp_path)
        monkeypatch.setattr(srv, "CURRENT_EXEC", {"item": None})
        monkeypatch.setattr(srv, "VOICE_EPOCH", 0)
        monkeypatch.setattr(srv, "transcribe_command_audio", lambda pcm: "thanks for watching")
        q = srv.init_command_queue(maxsize=2)
        item = srv.submit_voice_command("turn on kitchen lights", b"\x01\x00" * 16000, http=False)
        assert item is not None
        stop_ev = threading.Event()
        th = threading.Thread(target=srv.command_queue_worker, args=(stop_ev,), daemon=True)
        th.start()
        try:
            assert item["event"].wait(timeout=3.0)
            assert isinstance(item["box"].get("error"), srv.CommandBusy)
            assert events.get(timeout=2.0)[0] == "ERROR"
            assert wait_for(lambda: q.unfinished_tasks == 0, timeout=2.0)
        finally:
            stop_ev.set()
            th.join(timeout=2.0)


# ---------------------------------------------------------------------------
# Gateway transport unit tests (/v1/runs and chat)
# ---------------------------------------------------------------------------

class TestGatewayRunsTransport:
    def _base_setup(self, monkeypatch, tmp_path):
        monkeypatch.setattr(srv, "_GW_SESSION_ID", "ses_base")
        monkeypatch.setattr(srv, "_GW_KEY", "test-gw-key")
        monkeypatch.setattr(srv, "SESSION_STATE_FILE", tmp_path / "session-state.json")
        monkeypatch.setattr(srv, "GW_SESSION_TITLE", "hermes-speaker-api")
        monkeypatch.setenv("HERMES_SPEAKER_GATEWAY_TRANSPORT", "runs")
        monkeypatch.setenv("HERMES_SPEAKER_RUN_POLL_SECONDS", "0.01")
        monkeypatch.setenv("HERMES_SPEAKER_LLM_TIMEOUT", "5")

    def test_runs_payload_poll_and_active_run_ref_cleared(self, monkeypatch, tmp_path):
        self._base_setup(monkeypatch, tmp_path)
        calls = []

        def fake_req(method, path, payload=None, timeout=150.0):
            calls.append((method, path, payload))
            if method == "POST" and path == "/v1/runs":
                assert payload == {"input": "hello prompt", "session_id": "ses_base", "if_busy": "interrupt"}
                return {"run_id": "run_abc123", "status": "started"}
            if method == "GET" and path == "/v1/runs/run_abc123":
                n = sum(1 for m, p, _ in calls if m == "GET")
                if n == 1:
                    return {"status": "running"}
                return {"status": "completed", "output": "Assistant reply"}
            raise AssertionError((method, path, payload))

        monkeypatch.setattr(srv, "gateway_request", fake_req)
        ans = srv.ask_hermes_gateway("hello prompt")
        assert ans == "Assistant reply"
        assert srv.ACTIVE_RUN_REF["run_id"] is None
        assert not any("/stop" in p for _, p, _ in calls)

    def test_runs_405_falls_back_to_chat_transport(self, monkeypatch, tmp_path):
        self._base_setup(monkeypatch, tmp_path)
        calls = []

        def fake_req(method, path, payload=None, timeout=150.0):
            calls.append((method, path))
            if method == "POST" and path == "/v1/runs":
                raise urllib.error.HTTPError("http://x", 405, "Method Not Allowed", hdrs=None, fp=io.BytesIO(b"no"))
            if path.endswith("/chat"):
                return {"status": "completed", "message": {"content": "From chat"}}
            raise AssertionError((method, path))

        monkeypatch.setattr(srv, "gateway_request", fake_req)
        assert srv.ask_hermes_gateway("hi") == "From chat"
        assert any(p.endswith("/chat") for _, p in calls)

    def test_runs_404_confirm_missing_recreates_session_but_transient_404_does_not(self, monkeypatch, tmp_path):
        self._base_setup(monkeypatch, tmp_path)
        created = []
        state = {"run_posts": 0}

        def fake_req(method, path, payload=None, timeout=150.0):
            if method == "POST" and path == "/v1/runs":
                state["run_posts"] += 1
                if state["run_posts"] == 1:
                    raise urllib.error.HTTPError("http://x", 404, "Not Found", hdrs=None, fp=io.BytesIO(b"missing"))
                return {"run_id": "run_after_refresh"}
            if method == "GET" and path == "/api/sessions/ses_base":
                raise urllib.error.HTTPError("http://x", 404, "Not Found", hdrs=None, fp=io.BytesIO(b"gone"))
            if method == "GET" and path == "/api/sessions?limit=200":
                return {"data": []}
            if method == "POST" and path == "/api/sessions":
                created.append(payload)
                return {"session": {"id": "ses_new_99"}}
            if method == "GET" and path == "/v1/runs/run_after_refresh":
                return {"status": "completed", "output": "ok after recreate"}
            raise AssertionError((method, path, payload))

        monkeypatch.setattr(srv, "gateway_request", fake_req)
        assert srv.ask_hermes_gateway_runs("hi") == "ok after recreate"
        assert created and created[0]["source"] == "api_server" and srv._GW_SESSION_ID == "ses_new_99"

        # Transient 404 on /v1/runs while session still exists -> retry same sid, NO new session.
        created.clear()
        state = {"run_posts": 0}
        monkeypatch.setattr(srv, "_GW_SESSION_ID", "ses_keep")
        monkeypatch.setattr("time.sleep", lambda s: None)

        def fake_req2(method, path, payload=None, timeout=150.0):
            if method == "POST" and path == "/v1/runs":
                state["run_posts"] += 1
                if state["run_posts"] == 1:
                    raise urllib.error.HTTPError("http://x", 404, "Not Found", hdrs=None, fp=io.BytesIO(b"404"))
                assert payload["session_id"] == "ses_keep"
                return {"run_id": "run_retry"}
            if method == "GET" and path == "/api/sessions/ses_keep":
                return {"session": {"id": "ses_keep"}}
            if method == "GET" and path == "/v1/runs/run_retry":
                return {"status": "completed", "output": "ok same session"}
            raise AssertionError((method, path))

        monkeypatch.setattr(srv, "gateway_request", fake_req2)
        assert srv.ask_hermes_gateway_runs("hi") == "ok same session"
        assert created == [] and srv._GW_SESSION_ID == "ses_keep"

    def test_runs_409_retries_and_gives_up_after_three_attempts(self, monkeypatch, tmp_path):
        self._base_setup(monkeypatch, tmp_path)
        monkeypatch.setattr("time.sleep", lambda s: None)
        calls = []

        def fake_req(method, path, payload=None, timeout=150.0):
            calls.append(path)
            raise urllib.error.HTTPError("http://x", 409, "Conflict", hdrs=None, fp=io.BytesIO(b"busy"))

        monkeypatch.setattr(srv, "gateway_request", fake_req)
        with pytest.raises(RuntimeError, match="409"):
            srv.ask_hermes_gateway_runs("hi")
        assert calls == ["/v1/runs", "/v1/runs", "/v1/runs"]

    def test_runs_cancel_event_and_epoch_stop_run_and_raise_cancelled(self, monkeypatch, tmp_path):
        self._base_setup(monkeypatch, tmp_path)
        stops = []
        monkeypatch.setattr(srv, "stop_gateway_run", lambda rid: stops.append(rid) or True)

        def fake_req(method, path, payload=None, timeout=150.0):
            if method == "POST" and path == "/v1/runs":
                return {"run_id": "run_cancel_me"}
            if method == "GET" and path == "/v1/runs/run_cancel_me":
                return {"status": "running"}
            raise AssertionError((method, path))

        monkeypatch.setattr(srv, "gateway_request", fake_req)
        ce = threading.Event()

        def sleep_then_cancel(sec, ev):
            ce.set()
            if ev is not None:
                ev.wait(timeout=0.001)

        monkeypatch.setattr(srv, "_interruptible_sleep", sleep_then_cancel)
        with pytest.raises(srv.CommandCancelled):
            srv.ask_hermes_gateway_runs("hi", cancel_event=ce)
        assert wait_for(lambda: stops == ["run_cancel_me"], timeout=2.0)
        assert srv.ACTIVE_RUN_REF["run_id"] is None

        # Epoch mismatch BEFORE admission raises CommandCancelled without starting or stopping a run:
        monkeypatch.setattr(srv, "VOICE_EPOCH", 3)
        stops.clear()
        calls_before = []

        def fake_req_pre(method, path, payload=None, timeout=150.0):
            calls_before.append(path)
            return {"run_id": "never_admitted"}

        monkeypatch.setattr(srv, "gateway_request", fake_req_pre)
        with pytest.raises(srv.CommandCancelled):
            srv.ask_hermes_gateway_runs("hi", epoch=2)
        assert calls_before == [] and stops == []

        # Epoch bumped DURING polling (after admission): run is stopped via /stop and cancelled.
        stops.clear()
        monkeypatch.setattr(srv, "VOICE_EPOCH", 3)

        def fake_req2(method, path, payload=None, timeout=150.0):
            if method == "POST" and path == "/v1/runs":
                return {"run_id": "run_epoch_me"}
            return {"status": "running"}

        def bump_epoch_sleep(sec, ev):
            monkeypatch.setattr(srv, "VOICE_EPOCH", 4)
            time.sleep(0.01)

        monkeypatch.setattr(srv, "gateway_request", fake_req2)
        monkeypatch.setattr(srv, "_interruptible_sleep", bump_epoch_sleep)
        with pytest.raises(srv.CommandCancelled):
            srv.ask_hermes_gateway_runs("hi", epoch=3)
        assert wait_for(lambda: stops == ["run_epoch_me"], timeout=2.0)

    def test_runs_timeout_calls_stop_and_raises_timeout_error(self, monkeypatch, tmp_path):
        self._base_setup(monkeypatch, tmp_path)
        monkeypatch.setenv("HERMES_SPEAKER_LLM_TIMEOUT", "0.12")
        monkeypatch.setenv("HERMES_SPEAKER_RUN_POLL_SECONDS", "0.02")
        stops = []
        monkeypatch.setattr(srv, "stop_gateway_run", lambda rid: stops.append(rid) or True)

        def fake_req(method, path, payload=None, timeout=150.0):
            if method == "POST" and path == "/v1/runs":
                return {"run_id": "run_slow"}
            return {"status": "running"}

        monkeypatch.setattr(srv, "gateway_request", fake_req)
        with pytest.raises(TimeoutError):
            srv.ask_hermes_gateway_runs("hi")
        assert wait_for(lambda: stops == ["run_slow"], timeout=2.0)
        assert srv.ACTIVE_RUN_REF["run_id"] is None

    def test_chat_compression_continuation_and_404_session_confirm(self, monkeypatch, tmp_path):
        self._base_setup(monkeypatch, tmp_path)
        monkeypatch.setenv("HERMES_SPEAKER_GATEWAY_TRANSPORT", "chat")
        monkeypatch.setattr("time.sleep", lambda s: None)
        monkeypatch.setattr(srv, "_GW_SESSION_ID", "ses_old")

        def fake_req(method, path, payload=None, timeout=150.0):
            if path == "/api/sessions/ses_old/chat":
                return {"status": "completed", "session_id": "ses_cont", "message": {"content": "ok cont"}}
            raise AssertionError((method, path))

        monkeypatch.setattr(srv, "gateway_request", fake_req)
        assert srv.ask_hermes_gateway("hi") == "ok cont"
        assert srv._GW_SESSION_ID == "ses_cont"
        assert srv._load_session_state()["session_id"] == "ses_cont"
        # created_at preserved, not reset on compression continuation:
        assert time.time() - float(srv._load_session_state()["created_at"]) < 30

    def test_gateway_session_api_owned_lookup_and_24h_rotation(self, monkeypatch, tmp_path):
        monkeypatch.setattr(srv, "SESSION_STATE_FILE", tmp_path / "session-state.json")
        monkeypatch.setattr(srv, "GW_SESSION_TITLE", "hermes-speaker-api")
        monkeypatch.setattr(srv, "_GW_SESSION_ID", None)
        monkeypatch.setenv("HERMES_SPEAKER_SESSION_MAX_AGE_SECONDS", "86400")
        calls = []

        def fake_req(method, path, payload=None, timeout=150.0):
            calls.append((method, path, payload))
            if method == "GET" and path == "/api/sessions?limit=200":
                return {
                    "data": [
                        {"id": "local_sid", "title": "hermes-speaker-api", "source": "local", "archived": False},
                        {"id": "arch_sid", "title": "hermes-speaker-api", "source": "api_server", "archived": True},
                        {"id": "api_sid", "title": "hermes-speaker-api", "source": "api_server", "archived": False},
                    ]
                }
            if method == "POST" and path == "/api/sessions":
                return {"session": {"id": f"new_{len(calls)}"}}
            if method == "PATCH":
                return {"ok": True}
            raise AssertionError((method, path))

        monkeypatch.setattr(srv, "gateway_request", fake_req)
        sid = srv.gateway_session_id()
        assert sid == "api_sid", "must prefer non-local non-archived API session"
        # Persisted to state file:
        assert srv._load_session_state()["session_id"] == "api_sid"
        # Fresh process-like state (memory None) uses durable state without HTTP calls:
        monkeypatch.setattr(srv, "_GW_SESSION_ID", None)
        n_calls = len(calls)
        assert srv.gateway_session_id() == "api_sid" and len(calls) == n_calls

        # Age out -> rotates to new session and archives old:
        st = srv._load_session_state()
        st["created_at"] = time.time() - 100000
        (tmp_path / "session-state.json").write_text(json.dumps(st), encoding="utf-8")
        new_sid = srv.gateway_session_id()
        assert new_sid != "api_sid"
        assert any(m == "PATCH" and p == "/api/sessions/api_sid" for (m, p, _) in calls)


# ---------------------------------------------------------------------------
# End-to-end BUSY barge-in over loopback HTTP fake /v1/runs gateway
# ---------------------------------------------------------------------------

class FakeGatewayState:
    def __init__(self):
        self.lock = threading.Lock()
        self.sessions = {}
        self.runs = {}
        self.http_409_total = 0
        self.sessions_created = 0
        self.sessions_deleted = 0
        self.chat_calls = 0
        self.stop_calls = []
        self.unwind_s = 0.5
        self.run_duration_s = 30.0
        self.run_texts = {}
        self.prompt_log = []

    def submit_run(self, body):
        sid = body.get("session_id")
        prompt = body.get("input", "")
        if_busy = body.get("if_busy")
        with self.lock:
            if sid not in self.sessions:
                return 404, {"error": {"message": "Session not found"}}
            rid = f"run_{len(self.runs) + 1:04d}abcdef"
            self.prompt_log.append((time.monotonic(), prompt, sid))
            head = None
            for r in self.runs.values():
                if r["session_id"] == sid and r["status"] in ("queued", "running"):
                    if head is None or r["seq"] < head["seq"]:
                        head = r
            delivery = None
            if head is not None:
                if if_busy == "interrupt":
                    delivery = "interrupted"
                    self._interrupt_locked(head)
                elif if_busy == "steer":
                    delivery = "steered"
                else:
                    delivery = "queued"
            now = time.monotonic()
            self.runs[rid] = {
                "run_id": rid, "session_id": sid, "seq": len(self.runs) + 1,
                "status": "queued", "created": now, "started_at": None,
                "finish_at": None, "stop_at": None,
                "prompt": prompt, "output": "",
            }
            self.tick_locked(sid)
            return 202, {"run_id": rid, "status": "started", "delivery": delivery}

    def _interrupt_locked(self, r):
        if r["status"] in ("completed", "failed", "cancelled", "interrupted"):
            return
        now = time.monotonic()
        if r["status"] == "queued":
            r["status"] = "cancelled"
            r["finish_at"] = now
        else:
            r["stop_at"] = now + self.unwind_s

    def tick_locked(self, sid=None):
        now = time.monotonic()
        for r in sorted(self.runs.values(), key=lambda x: x["seq"]):
            if sid is not None and r["session_id"] != sid:
                continue
            st = r["status"]
            if st in ("completed", "failed", "cancelled", "interrupted"):
                continue
            if st == "queued":
                ahead_active = any(
                    o["session_id"] == r["session_id"] and o["seq"] < r["seq"]
                    and o["status"] in ("queued", "running")
                    for o in self.runs.values()
                )
                if not ahead_active:
                    r["status"] = "running"
                    r["started_at"] = now
                    r["finish_at"] = now + self.run_duration_s
            elif st == "running":
                if r["stop_at"] is not None and now >= r["stop_at"]:
                    r["status"] = "cancelled"
                elif r["finish_at"] is not None and now >= r["finish_at"]:
                    r["status"] = "completed"
                    out = "Default spoken answer."
                    for key, val in self.run_texts.items():
                        if key in r["prompt"]:
                            out = val
                            break
                    r["output"] = out

    def stop_run(self, rid):
        with self.lock:
            r = self.runs.get(rid)
            if r is None:
                return 404, {"error": "not found"}
            self.stop_calls.append(rid)
            self._interrupt_locked(r)
            return 200, {"run_id": rid, "status": "stopping"}

    def get_run(self, rid):
        with self.lock:
            self.tick_locked()
            r = self.runs.get(rid)
            if r is None:
                return 404, {"error": "not found"}
            return 200, dict(r)


class _FakeGWHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @property
    def gw(self):
        return self.server.gw_state

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(n) or b"{}")
        gw = self.gw
        if self.path == "/api/sessions":
            with gw.lock:
                sid = f"api_fake_{gw.sessions_created + 1}"
                gw.sessions_created += 1
                gw.sessions[sid] = {"id": sid, "title": body.get("title"), "source": body.get("source", "api_server"), "archived": False}
            self._send(201, {"session": {"id": sid}})
            return
        if self.path == "/v1/runs":
            code, obj = gw.submit_run(body)
            if code == 409:
                with gw.lock:
                    gw.http_409_total += 1
            self._send(code, obj)
            return
        if self.path.startswith("/v1/runs/") and self.path.endswith("/stop"):
            rid = self.path.split("/")[3]
            code, obj = gw.stop_run(rid)
            self._send(code, obj)
            return
        if self.path.startswith("/api/sessions/") and self.path.endswith("/chat"):
            sid = self.path.split("/")[3]
            with gw.lock:
                gw.chat_calls += 1
                gw.tick_locked(sid)
                busy = any(r["session_id"] == sid and r["status"] in ("queued", "running") for r in gw.runs.values())
                if busy:
                    gw.http_409_total += 1
            if busy:
                self._send(409, {"error": {"code": "session_active_turn", "message": "active turn"}})
            else:
                self._send(200, {"status": "completed", "session_id": sid, "message": {"content": "chat reply"}})
            return
        self._send(404, {"error": "unknown path"})

    def do_GET(self):
        gw = self.gw
        if self.path.startswith("/api/sessions?") or self.path == "/api/sessions":
            with gw.lock:
                items = [dict(v) for v in gw.sessions.values()]
            self._send(200, {"data": items})
            return
        if self.path.startswith("/api/sessions/"):
            sid = self.path.split("/")[3]
            with gw.lock:
                s = gw.sessions.get(sid)
            self._send(200 if s else 404, {"session": s} if s else {"error": "not found"})
            return
        if self.path.startswith("/v1/runs/"):
            rid = self.path.split("/")[3]
            code, obj = gw.get_run(rid)
            self._send(code, obj)
            return
        self._send(404, {"error": "unknown"})


class ScriptedKws:
    def __init__(self):
        self.hits = queue.Queue()
        self.feeds = 0
        self.last_prob = 0.99

    def feed(self, b):
        self.feeds += 1
        out = []
        while True:
            try:
                out.append(self.hits.get_nowait())
            except queue.Empty:
                break
        return out

    def flush(self):
        pass

    def reset(self):
        pass


@pytest.fixture
def e2e_env(tmp_path, monkeypatch):
    results = tmp_path / "results"
    results.mkdir()
    monkeypatch.setattr(srv, "CACHE", tmp_path)
    monkeypatch.setattr(srv, "RESULTS", results)
    monkeypatch.setattr(srv, "SESSION_STATE_FILE", tmp_path / "session-state.json")
    monkeypatch.setattr(srv, "_GW_SESSION_ID", None)
    monkeypatch.setattr(srv, "_GW_KEY", "e2e-gw-key")
    monkeypatch.setattr(srv, "TOKEN", "e2e-audio-token")
    monkeypatch.setenv("HERMES_SPEAKER_GATEWAY_KEY", "e2e-gw-key")
    monkeypatch.setenv("HERMES_SPEAKER_USE_GATEWAY", "1")
    monkeypatch.setenv("HERMES_SPEAKER_GATEWAY_TRANSPORT", "runs")
    monkeypatch.setenv("HERMES_SPEAKER_LLM_TIMEOUT", "15")
    monkeypatch.setenv("HERMES_SPEAKER_RUN_POLL_SECONDS", "0.04")

    gw_state = FakeGatewayState()
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeGWHandler)
    httpd.daemon_threads = True
    httpd.gw_state = gw_state
    gw_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    gw_thread.start()
    gw_url = f"http://127.0.0.1:{httpd.server_address[1]}"
    monkeypatch.setattr(srv, "GATEWAY_URL", gw_url)

    events = queue.Queue()
    monkeypatch.setattr(srv, "EVENTS", events)
    spk_calls = []
    spk_lock = threading.Lock()
    timers = []

    def fake_notify(cmd, attempts=8, quiet=False):
        with spk_lock:
            spk_calls.append((time.monotonic(), cmd))
        if cmd.startswith("PLAY "):
            def done_cb():
                events.put(("DONE", "PLAY"))
            t = threading.Timer(0.15, done_cb)
            t.daemon = True
            timers.append(t)
            t.start()
        return True

    monkeypatch.setattr(srv, "notify_speaker", fake_notify)

    # Fast fake TTS backend producing valid 48 kHz stereo S16 WAV bytes (no wilga dependency).
    tts_texts = []

    def fake_tts_synthesize(text):
        tts_texts.append(text)
        time.sleep(0.05)
        pcm = (np.zeros(2400, dtype="<i2")).tobytes()
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(48000)
            wf.writeframes(np.column_stack((np.frombuffer(pcm, dtype="<i2"), np.frombuffer(pcm, dtype="<i2"))).ravel().tobytes())
        return buf.getvalue()

    monkeypatch.setattr(srv, "synthesize", fake_tts_synthesize)

    full_asr_text = ["turn on the kitchen lights"]
    monkeypatch.setattr(srv, "transcribe_command_audio", lambda pcm: full_asr_text[0])

    q = srv.init_command_queue(maxsize=4)
    q_stop = threading.Event()
    worker_th = srv.start_command_workers(count=1, stop_event=q_stop)[0]

    arm_state = {"text": ""}

    class FakeEngineWhisper:
        def transcribe(self, samples, **kw):
            txt = arm_state["text"]
            dur = len(samples) / 16000.0
            words = []
            toks = txt.split()
            for i, w in enumerate(toks):
                we = min(dur, max(0.05, dur - 0.4 - (len(toks) - 1 - i) * 0.12))
                ws = min(we, max(0.0, we - 0.1))
                words.append(SimpleNamespace(word=w, start=ws, end=we))
            seg = SimpleNamespace(
                text=(" " + txt) if txt else "", start=0.0, end=dur, words=words,
                no_speech_prob=0.05 if txt else 0.95, avg_logprob=-0.2,
            )
            return [seg], None

    kws = ScriptedKws()
    eng = rw.RealtimeWhisperWake(
        FakeEngineWhisper(), events, fake_notify,
        lambda c, a: srv.submit_voice_command(c, a, http=False),
        raven=kws,
        endpoint_mode="whisper_last_word",
        whisper_silence_seconds=0.3,
        endpoint_vad_guard=False,
        on_barge_in=srv.on_voice_barge_in,
        session_seconds=600.0,
        end_of_speech_seconds=4.0,
        language="en",
    )
    monkeypatch.setattr(srv, "WAKE_ENGINE", eng)
    monkeypatch.setattr(srv, "LANGUAGE", "en")

    def enter_armed_via_kws():
        with eng.lock:
            eng.state = "IDLE"
            eng.session_active = False
        eng.clear()
        kws.hits.put("hermes")
        eng.push(np.full(1600, 800, dtype="<i2"))
        assert wait_for(lambda: eng.state == "SESSION", timeout=2.0), f"state={eng.state}"
        kws.hits.put("hermes")
        eng.push(np.full(1600, 800, dtype="<i2"))
        assert wait_for(lambda: eng.state == "ARMED", timeout=2.0), f"state={eng.state}"
        time.sleep(0.15)

    yield SimpleNamespace(
        eng=eng, kws=kws, gw=gw_state, spk=spk_calls, spk_lock=spk_lock,
        arm_state=arm_state, full_asr_text=full_asr_text, enter_armed=enter_armed_via_kws,
        queue=q, events=events,
    )

    eng.close()
    q_stop.set()
    worker_th.join(timeout=3.0)
    for t in timers:
        t.cancel()
    httpd.shutdown()
    httpd.server_close()
    gw_thread.join(timeout=2.0)


class TestBridgeBargeInEndToEnd:
    def test_normal_command_completes_via_runs_and_plays_tts(self, e2e_env):
        e = e2e_env
        with e.eng.lock:
            e.eng.state = "IDLE"
            e.eng.session_active = False
        e.eng.clear()
        e.arm_state["text"] = "what time is it right now"
        e.full_asr_text[0] = "what time is it right now"
        e.gw.run_duration_s = 0.2
        e.gw.run_texts["what time is it right now"] = "It is noon."
        with e.spk_lock:
            e.spk.clear()
        e.enter_armed()
        with e.spk_lock:
            assert "CHIME1" in [c for _, c in e.spk]

        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            e.eng.push(np.full(800, 9000, dtype="<i2"))
            time.sleep(0.02)
            with e.spk_lock:
                if any(c.startswith("PLAY ") for _, c in e.spk):
                    break
        assert wait_for(lambda: e.eng.state in ("SESSION", "FOLLOWUP", "IDLE"), timeout=4.0)
        with e.spk_lock:
            cmds = [c for _, c in e.spk]
        assert "CHIME1" in cmds and "CHIME2" in cmds
        assert any(c.startswith("PLAY ") for c in cmds), cmds
        assert e.gw.http_409_total == 0 and e.gw.chat_calls == 0
        assert e.gw.runs and all(r["status"] == "completed" for r in e.gw.runs.values())

    def test_busy_barge_in_cancels_run1_and_runs_command2_same_session_no_409(self, e2e_env):
        e = e2e_env
        with e.eng.lock:
            e.eng.state = "IDLE"
            e.eng.session_active = False
        e.eng.clear()

        e.gw.run_duration_s = 30.0
        e.gw.unwind_s = 0.6
        e.arm_state["text"] = "first command count to one hundred"
        e.full_asr_text[0] = "first command count to one hundred"

        e.enter_armed()
        with e.spk_lock:
            e.spk.clear()

        # Speak command 1 until engine enters BUSY and gateway run starts.
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            e.eng.push(np.full(800, 9000, dtype="<i2"))
            time.sleep(0.02)
            with e.gw.lock:
                e.gw.tick_locked()
                r1_running = [
                    r for r in e.gw.runs.values()
                    if r["status"] == "running" and "first command" in r["prompt"]
                ]
            if e.eng.state == "BUSY" and r1_running and srv.ACTIVE_RUN_REF["run_id"]:
                break
        assert e.eng.state == "BUSY"
        run1 = r1_running[0]["run_id"]
        with e.gw.lock:
            sessions_before = set(e.gw.sessions.keys())
            sid1 = e.gw.runs[run1]["session_id"]

        # User says wake word while BUSY -> barge-in!
        t_barge = time.monotonic()
        e.kws.hits.put("hermes")
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and e.eng.state != "ARMED":
            e.eng.push(np.full(1600, 900, dtype="<i2"))
            time.sleep(0.02)
        assert e.eng.state == "ARMED", f"expected ARMED after barge-in, got {e.eng.state}"
        assert wait_for(
            lambda: "CHIME1" in [c for _, c in e.spk] and e.eng.state == "ARMED", timeout=2.0,
        ), f"CHIME1 not emitted after barge-in: {[c for _, c in e.spk]}"

        # Worker must release command 1 quickly (cancel_event / epoch), never wait 30s run.
        assert wait_for(lambda: srv.CURRENT_EXEC["item"] is None, timeout=2.5), "worker not freed after barge-in"
        assert time.monotonic() - t_barge < 2.5
        # Async HTTP /stop reached fake gateway for run1:
        assert wait_for(lambda: run1 in e.gw.stop_calls, timeout=2.5), f"/stop not called: {e.gw.stop_calls}"

        # Command 1 must never emit stale PLAY TTS after cancellation.
        time.sleep(0.5)
        with e.spk_lock:
            plays_before_cmd2 = [c for _, c in e.spk if c.startswith("PLAY ")]
        assert plays_before_cmd2 == [], f"stale TTS played after barge-in: {plays_before_cmd2}"

        # Speak command 2 in new ARMED -> completes on SAME session and plays PLAY.
        e.arm_state["text"] = "second command turn on kitchen lights"
        e.full_asr_text[0] = "second command turn on kitchen lights"
        e.gw.run_duration_s = 0.25
        e.gw.run_texts["second command turn on kitchen lights"] = "Kitchen lights are on."
        with e.spk_lock:
            e.spk.clear()

        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            e.eng.push(np.full(800, 9000, dtype="<i2"))
            time.sleep(0.02)
            with e.spk_lock:
                if any(c.startswith("PLAY ") for _, c in e.spk):
                    break
        with e.spk_lock:
            cmds2 = [c for _, c in e.spk]
        assert "CHIME2" in cmds2, f"command 2 not accepted: {cmds2}"
        assert any(c.startswith("PLAY ") for c in cmds2), f"command 2 TTS never played: {cmds2}"
        assert wait_for(lambda: e.eng.state == "SESSION", timeout=4.0), f"expected SESSION, got {e.eng.state}"
        with e.spk_lock:
            assert "WHITE" in [c for _, c in e.spk]

        with e.gw.lock:
            e.gw.tick_locked()
            r1 = e.gw.runs[run1]
            assert r1["status"] == "cancelled", f"run 1 should be cancelled, got {r1['status']}"
            r2_list = [r for rid, r in e.gw.runs.items() if rid != run1 and "second command" in r["prompt"]]
            assert len(r2_list) == 1, f"expected exactly one run 2, got {r2_list}"
            r2 = r2_list[0]
            assert r2["status"] == "completed"
            assert r2["session_id"] == sid1 == r1["session_id"]
            assert set(e.gw.sessions.keys()) == sessions_before, "durable session set changed"
            assert e.gw.sessions_deleted == 0
            assert e.gw.http_409_total == 0
            assert e.gw.chat_calls == 0
        assert e.eng.thread.is_alive() and e.eng.asr_thread.is_alive()


# ---------------------------------------------------------------------------
# Volume API proxy on bridge HTTP
# ---------------------------------------------------------------------------

class _FakeMusicHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _handle(self, method):
        n = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(n) if n else b""
        rec = {
            "method": method,
            "path": self.path,
            "auth": self.headers.get("Authorization"),
            "content_type": self.headers.get("Content-Type"),
            "raw": raw,
        }
        self.server.requests.append(rec)
        status, obj = self.server.responder(method, self.path, raw)
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")


@pytest.fixture
def volume_proxy(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "TOKEN", "bridge-tok-xyz")
    requests_log = []

    def default_responder(method, path, raw):
        if method == "GET":
            return 200, {"ok": True, "music_volume": 25, "voice_volume": 60, "speaker_online": True}
        data = json.loads(raw)
        return 200, {"ok": True, "echo": data}

    responder = {"fn": default_responder}
    music_httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeMusicHandler)
    music_httpd.daemon_threads = True
    music_httpd.requests = requests_log
    music_httpd.responder = lambda m, p, b: responder["fn"](m, p, b)
    m_th = threading.Thread(target=music_httpd.serve_forever, daemon=True)
    m_th.start()
    music_base = f"http://127.0.0.1:{music_httpd.server_address[1]}"
    monkeypatch.setenv("HERMES_MUSIC_HTTP_BASE", music_base + "/")  # trailing slash stripped by bridge

    bridge_httpd = srv._ThreadingHTTPServer(("127.0.0.1", 0), srv.Handler)
    b_th = threading.Thread(target=bridge_httpd.serve_forever, daemon=True)
    b_th.start()
    b_port = bridge_httpd.server_address[1]

    def request(method, path, body=None, headers=None, raw_headers_only=False):
        conn = http.client.HTTPConnection("127.0.0.1", b_port, timeout=8)
        if raw_headers_only:
            conn.putrequest(method, path)
            for k, v in (headers or {}).items():
                conn.putheader(k, v)
            conn.endheaders()
        else:
            conn.request(method, path, body=body, headers=dict(headers or {}))
        resp = conn.getresponse()
        data = resp.read()
        out = (resp.status, data, resp.getheader("Content-Type"))
        conn.close()
        return out

    yield SimpleNamespace(
        request=request, requests=requests_log, responder=responder, music_base=music_base,
    )

    bridge_httpd.shutdown()
    bridge_httpd.server_close()
    music_httpd.shutdown()
    music_httpd.server_close()
    b_th.join(timeout=2)
    m_th.join(timeout=2)


class TestVolumeProxy:
    AUTH = {"Authorization": "Bearer bridge-tok-xyz", "Content-Type": "application/json"}

    def test_auth_required_401_on_get_and_post(self, volume_proxy):
        st, _, _ = volume_proxy.request("GET", "/api/volumes")
        assert st == 401
        st, _, _ = volume_proxy.request("GET", "/api/volumes", headers={"Authorization": "Bearer wrong"})
        assert st == 401
        st, _, _ = volume_proxy.request("POST", "/api/volume", body=b'{"target":"music","value":30}', headers={"Content-Type": "application/json"})
        assert st == 401
        assert volume_proxy.requests == [], "unauthenticated requests must never reach music service"

    def test_get_proxy_passthrough_status_body_and_bearer_forwarded(self, volume_proxy):
        st, body, ctype = volume_proxy.request("GET", "/api/volumes", headers={"Authorization": "Bearer bridge-tok-xyz"})
        assert st == 200 and ctype == "application/json"
        assert json.loads(body) == {"ok": True, "music_volume": 25, "voice_volume": 60, "speaker_online": True}
        assert len(volume_proxy.requests) == 1
        r = volume_proxy.requests[0]
        assert r["method"] == "GET" and r["path"] == "/api/volumes"
        assert r["auth"] == "Bearer bridge-tok-xyz"

    def test_post_proxy_passthrough_200_400_503_and_bearer(self, volume_proxy):
        st, body, ctype = volume_proxy.request(
            "POST", "/api/volume", body=b'{"target":"music","value":42}', headers=self.AUTH,
        )
        assert st == 200 and ctype == "application/json"
        assert json.loads(body) == {"ok": True, "echo": {"target": "music", "value": 42}}
        r = volume_proxy.requests[-1]
        assert r["auth"] == "Bearer bridge-tok-xyz" and r["content_type"] == "application/json"

        # Music semantic 400 and 503 statuses/bodies pass through unchanged:
        volume_proxy.responder["fn"] = lambda m, p, raw: (400, {"ok": False, "error": "value out of range"})
        st, body, _ = volume_proxy.request("POST", "/api/volume", body=b'{"target":"music","value":999}', headers=self.AUTH)
        assert st == 400 and json.loads(body) == {"ok": False, "error": "value out of range"}

        volume_proxy.responder["fn"] = lambda m, p, raw: (503, {"ok": False, "error": "speaker offline"})
        st, body, _ = volume_proxy.request("POST", "/api/volume", body=b'{"target":"music","action":"up"}', headers=self.AUTH)
        assert st == 503 and json.loads(body) == {"ok": False, "error": "speaker offline"}

    def test_post_invalid_json_non_dict_400_and_oversize_413(self, volume_proxy):
        st, body, ctype = volume_proxy.request("POST", "/api/volume", body=b"{not valid json", headers=self.AUTH)
        assert st == 400 and ctype == "application/json" and json.loads(body)["ok"] is False
        st, body, _ = volume_proxy.request("POST", "/api/volume", body=b"[1, 2, 3]", headers=self.AUTH)
        assert st == 400 and json.loads(body)["ok"] is False
        assert volume_proxy.requests == []

        # Oversize Content-Length (> 4096) -> 413 without forwarding:
        hdrs = dict(self.AUTH)
        hdrs["Content-Length"] = "5000"
        st, _, _ = volume_proxy.request("POST", "/api/volume", headers=hdrs, raw_headers_only=True)
        assert st == 413
        assert volume_proxy.requests == []

    def test_music_service_down_returns_503_json_both_endpoints(self, volume_proxy, monkeypatch):
        # Bind and close a loopback port to obtain a port with nothing listening.
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        monkeypatch.setenv("HERMES_MUSIC_HTTP_BASE", f"http://127.0.0.1:{port}")

        st, body, ctype = volume_proxy.request("GET", "/api/volumes", headers=self.AUTH)
        assert st == 503 and ctype == "application/json"
        assert json.loads(body) == {"ok": False, "error": "music service unavailable"}

        st, body, ctype = volume_proxy.request("POST", "/api/volume", body=b'{"target":"music","value":30}', headers=self.AUTH)
        assert st == 503 and ctype == "application/json"
        assert json.loads(body) == {"ok": False, "error": "music service unavailable"}
