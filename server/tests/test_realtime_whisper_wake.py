"""State-machine tests for RealtimeWhisperWake (offline, fake Whisper / fake KWS)."""

from __future__ import annotations

import queue
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from realtime_whisper_wake import RealtimeWhisperWake


class FakeWhisper:
    def __init__(self):
        self.responses = queue.Queue()
        self.calls = queue.Queue()

    def transcribe(self, samples, **kwargs):
        assert samples.dtype == np.float32
        assert "language" in kwargs
        text = self.responses.get(timeout=2)
        self.calls.put(len(samples))
        return [SimpleNamespace(text=text, words=None)], None


class FakeKWS:
    def __init__(self):
        self.matches = []
        self.healthy = True
        self.flush_calls = 0

    def feed(self, pcm):
        return list(self.matches)

    def reset(self):
        self.matches = []

    def flush(self):
        self.flush_calls += 1
        self.matches = []


def wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("Timed out waiting for engine state")


@pytest.fixture
def engine_factory():
    engines = []

    def make(**kwargs):
        whisper = kwargs.pop("whisper", FakeWhisper())
        events = kwargs.pop("events", queue.Queue())
        notifications = kwargs.pop("notifications", [])
        commands = kwargs.pop("commands", [])
        engine = RealtimeWhisperWake(
            whisper, events, notifications.append, lambda *args: commands.append(args), **kwargs
        )
        engine.silence_rms_threshold = 0
        engines.append(engine)
        return engine, whisper, events, notifications, commands

    yield make
    for e in engines:
        e.close()


def test_asr_only_wake_command_playback_and_endpoint(engine_factory):
    # Tests the legacy RMS acoustic endpoint path explicitly (endpoint_mode="acoustic").
    engine, whisper, events, notifications, commands = engine_factory(endpoint_mode="acoustic")
    second = np.zeros(16000, dtype="<i2")
    voice = np.full(16000, 1000, dtype="<i2")

    trickle = np.zeros(1600, dtype="<i2")
    for _ in range(10):
        engine.push(trickle)
        time.sleep(0.12)
    whisper.responses.put("Dzień dobry, jestem Hermes.")
    whisper.calls.get(timeout=3)
    time.sleep(0.1)
    assert not notifications and not commands

    engine.push(second)
    whisper.responses.put("Hermes!")
    whisper.calls.get(timeout=2)
    wait_for(lambda: engine.state == "ARMED")
    assert notifications == ["CHIME1"]
    assert not commands

    engine.push(second)
    whisper.responses.put("Hermes, która jest godzina?")
    whisper.calls.get(timeout=2)
    wait_for(lambda: bool(commands))
    assert commands[0][0] == "która jest godzina"
    assert notifications == ["CHIME1", "CHIME2"]

    events.put(("START", "PLAY"))
    wait_for(lambda: engine.state == "PLAYING")
    events.put(("DONE", "PLAY"))
    wait_for(lambda: engine.state == "FOLLOWUP")
    assert notifications[-1] == "FOLLOWUP"


def test_kws_session_command_endpoints_and_playback_extension(engine_factory):
    # Tests legacy end_of_speech_seconds acoustic endpointing explicitly.
    raven = FakeKWS()
    engine, whisper, events, notifications, commands = engine_factory(raven=raven, endpoint_mode="acoustic")
    engine.end_of_speech_seconds = 1.0
    second = np.zeros(16000, dtype="<i2")
    voice = np.full(16000, 1000, dtype="<i2")

    engine.push(second)
    time.sleep(0.2)
    assert whisper.calls.empty(), "Whisper ran without a KWS candidate"
    raven.matches = ["wake-1"]
    engine.push(second)
    wait_for(lambda: engine.state == "SESSION")
    assert whisper.calls.empty() and engine.session_active
    assert notifications == ["SESSION"] and not commands

    engine.push(second)
    time.sleep(0.2)
    assert whisper.calls.empty(), "Whisper ran during white SESSION without a candidate"
    raven.matches = ["wake-1"]
    engine.push(second)
    wait_for(lambda: engine.state == "ARMED")
    assert notifications == ["SESSION", "CHIME1"] and not commands
    # clear() used flush() on transitions to avoid stale pre-chime audio
    assert raven.flush_calls >= 2

    engine.push(second)
    whisper.responses.put("Cześć")
    whisper.calls.get(timeout=2)
    time.sleep(0.1)
    assert not commands

    engine.push(voice)
    whisper.responses.put("która jest")
    whisper.calls.get(timeout=2)
    wait_for(lambda: engine.pending_command == "która jest")
    previous_last_word_at = engine.last_word_at

    engine.push(voice)
    whisper.responses.put("która jest godzina")
    whisper.calls.get(timeout=2)
    wait_for(lambda: engine.pending_command == "która jest godzina")
    assert engine.last_word_at > previous_last_word_at

    # Non-extending hallucination on quiet audio must not reset endpoint.
    last_word_at_before = engine.last_word_at
    accepted_audio_before = engine.pending_audio
    engine.push(second)
    whisper.responses.put("która jest godzina")
    whisper.calls.get(timeout=2)
    time.sleep(0.05)
    assert engine.pending_audio == accepted_audio_before
    assert engine.last_word_at == last_word_at_before

    engine.push(second)
    whisper.responses.put("Jest godzina")
    whisper.calls.get(timeout=2)
    time.sleep(0.05)
    assert engine.pending_command == "która jest godzina"
    assert engine.last_word_at == last_word_at_before
    assert not commands, "A non-extending hallucination reset the endpoint"
    wait_for(lambda: bool(commands), timeout=4)
    assert commands[0][0] == "która jest godzina"
    assert notifications == ["SESSION", "CHIME1", "CHIME2"]

    engine.session_deadline = time.monotonic() - 1
    events.put(("START", "PLAY"))
    wait_for(lambda: engine.state == "PLAYING")
    assert engine.session_deadline > time.monotonic() + 50
    events.put(("DONE", "PLAY"))
    wait_for(lambda: engine.state == "SESSION")
    assert notifications[-1] == "WHITE"
    assert engine.session_deadline > time.monotonic() + 50

    previous_deadline = engine.session_deadline
    time.sleep(0.02)
    events.put(("START", "STATUS"))
    wait_for(lambda: engine.state == "PLAYING")
    assert engine.session_deadline > previous_deadline
    previous_deadline = engine.session_deadline
    time.sleep(0.02)
    events.put(("ERROR", ""))
    wait_for(lambda: engine.state == "SESSION")
    assert notifications[-1] == "WHITE"
    assert engine.session_deadline > previous_deadline

    engine.session_deadline = time.monotonic() - 1
    wait_for(lambda: engine.state == "IDLE")
    assert notifications[-1] == "IDLE" and not engine.session_active


def test_kws_second_hit_cuts_command_immediately(engine_factory):
    raven = FakeKWS()
    engine, whisper, events, notifications, commands = engine_factory(raven=raven)
    engine.session_active = True
    engine.state = "SESSION"
    engine.session_deadline = time.monotonic() + 60

    voice = np.full(16000, 1000, dtype="<i2")
    raven.matches = ["wake"]
    engine.push(voice)
    wait_for(lambda: engine.state == "ARMED")
    # Wait past 1.5 s protection window (set armed_at back instead of sleeping 1.5 s).
    engine.armed_at = time.monotonic() - 2.0
    engine.push(voice)
    whisper.responses.put("włącz światło w pokoju")
    whisper.calls.get(timeout=2)
    raven.matches = ["wake"]
    engine.push(voice)
    wait_for(lambda: bool(commands))
    assert notifications == ["CHIME1", "CHIME2"]


def test_near_silent_window_suppressed(engine_factory):
    engine, whisper, *_ = engine_factory()
    engine.silence_rms_threshold = 100.0
    silent = np.zeros(16000, dtype="<i2").tobytes()
    assert engine.transcribe(silent) == ""
    assert whisper.calls.empty()


def test_english_asr_wake_and_language_kwargs(engine_factory):
    engine, whisper, events, notifications, commands = engine_factory(language="en")
    engine.silence_rms_threshold = 0
    silence = np.zeros(16000, dtype="<i2")
    noise = np.full(16000, 1000, dtype="<i2")
    # Push enough PCM for a window then queue "Hey Hermes"
    for _ in range(3):
        engine.push(noise)
        engine.push(silence)
    whisper.responses.put("Hey Hermes")
    whisper.calls.get(timeout=3)
    wait_for(lambda: engine.state == "ARMED")
    assert notifications == ["CHIME1"]


def test_kws_feed_errors_tracked_and_recovered(engine_factory):
    class FlakyKWS(FakeKWS):
        def __init__(self):
            super().__init__()
            self.fail = True

        def feed(self, pcm):
            if self.fail:
                raise RuntimeError("simulated backend failure")
            return []

    kws = FlakyKWS()
    engine, *_ = engine_factory(raven=kws)
    chunk = np.zeros(1600, dtype="<i2")
    for _ in range(25):
        engine.push(chunk)
    assert engine.kws_healthy is False
    assert "simulated backend failure" in engine.kws_last_error
    kws.fail = False
    engine.push(chunk)
    assert engine.kws_healthy is True
    kws.healthy = False
    assert engine.kws_healthy is False


def test_clear_invalidates_inflight_asr_result():
    class BlockingWhisper:
        def __init__(self):
            self.started = threading.Event()
            self.release = threading.Event()
            self.calls = 0

        def transcribe(self, samples, **kwargs):
            self.calls += 1
            self.started.set()
            self.release.wait(timeout=3)
            return [SimpleNamespace(text="Hermes", words=None)], None

    whisper = BlockingWhisper()
    notifications = []
    engine = RealtimeWhisperWake(
        whisper, queue.Queue(), notifications.append, lambda *a: None,
    )
    engine.silence_rms_threshold = 0
    try:
        voice = np.full(16000, 1000, dtype="<i2")
        for _ in range(3):
            engine.push(voice)
        assert whisper.started.wait(timeout=3)
        # Simulate external state change (e.g. playback START) while Whisper runs.
        engine.clear()
        engine.state = "PLAYING"
        whisper.release.set()
        time.sleep(0.2)
        assert notifications == []  # stale ASR wake discarded, no CHIME1
    finally:
        engine.close()
