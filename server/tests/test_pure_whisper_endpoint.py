"""Tests for `whisper_pure` endpointing and lossless handoff invariants.

Runs with fake Whisper and synthetic PCM — no GPU, no network, no speaker.
"""

from __future__ import annotations

import queue
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

import realtime_whisper_wake as rw


class WordObj:
    def __init__(self, word, start, end, prob=0.9):
        self.word = word
        self.start = start
        self.end = end
        self.probability = prob


class SegObj:
    def __init__(self, text, words, no_speech=0.05, avg_logprob=-0.2, start=0.0, end=4.0):
        self.text = text
        self.words = words
        self.no_speech_prob = no_speech
        self.avg_logprob = avg_logprob
        self.start = start
        self.end = end


def make_engine(**kw):
    events = queue.Queue()
    notes = []
    jobs = []
    nlock = threading.Lock()

    def notify(cmd):
        with nlock:
            notes.append(cmd)
        return True

    def start_command(cmd, audio):
        jobs.append((time.monotonic(), cmd, audio))

    whisper = kw.pop("whisper", None)
    params = dict(session_seconds=600.0, end_of_speech_seconds=4.0, asr_preset="bridge", max_command_seconds=60.0)
    params.update(kw)
    eng = rw.RealtimeWhisperWake(whisper, events, notify, start_command, **params)
    return eng, whisper, notes, jobs


class TestPureConfig:
    def test_pure_mode_overrides_vad_and_rms_flags(self):
        eng, _, _, _ = make_engine(
            endpoint_mode="whisper_pure",
            endpoint_vad_guard=True,
            endpoint_word_min_rms=500,
            whisper_silence_seconds=4.0,
        )
        try:
            assert eng.endpoint_mode == "whisper_pure"
            assert not eng.endpoint_vad_guard and not eng.vad_guard_enabled()
            assert not eng.speech_tracker.enabled and eng.speech_tracker.vad is None
            assert eng.endpoint_word_min_rms == 0.0
            eng.push(np.full(1600, 5000, dtype="<i2"))
            assert len(eng.speech_tracker._frames) == 0
        finally:
            eng.close()

    def test_silence_ms_4000_from_env_and_clamp(self, monkeypatch):
        monkeypatch.setenv("HERMES_SPEAKER_ENDPOINT_SILENCE_MS", "4000")
        eng, _, _, _ = make_engine(endpoint_mode="whisper_pure")
        try:
            assert eng.whisper_silence_seconds == pytest.approx(4.0)
        finally:
            eng.close()
        monkeypatch.setenv("HERMES_SPEAKER_ENDPOINT_SILENCE_MS", "50")
        eng2, _, _, _ = make_engine()
        try:
            assert eng2.whisper_silence_seconds == pytest.approx(0.3)
        finally:
            eng2.close()

    def test_alias_pure_whisper_mode(self):
        eng, _, _, _ = make_engine(endpoint_mode="pure_whisper")
        try:
            assert eng.endpoint_mode == "whisper_pure"
        finally:
            eng.close()

    def test_whisper_pure_forces_bridge_window_preset_and_keeps_temp0_beam1(self, monkeypatch, capsys):
        class FakeW:
            def __init__(self):
                self.kw = None

            def transcribe(self, samples, **kw):
                self.kw = kw
                return [SegObj(" test", [WordObj(" test", 0.1, 0.5, 0.9)])], None

        monkeypatch.setenv("HERMES_SPEAKER_WAKE_ASR_PRESET", "improved_prompt")
        fw = FakeW()
        eng, _, _, _ = make_engine(endpoint_mode="whisper_pure", asr_preset=None, whisper=fw)
        try:
            assert eng.asr_preset == "bridge"
            out = capsys.readouterr().out
            assert "WARNING" in out and "whisper_pure" in out and "bridge" in out
            # Whisper pure bridge kwargs include prompt hint and language:
            pcm = (np.full(32000, 300.0, dtype=np.int16)).tobytes()
            eng.transcribe(pcm)
            assert fw.kw["temperature"] == 0.0 and fw.kw["beam_size"] == 1
            assert fw.kw["vad_filter"] is False
            assert fw.kw["no_speech_threshold"] == 0.6
            assert fw.kw["hallucination_silence_threshold"] == 1.5
            assert fw.kw["word_timestamps"] is True
            assert fw.kw["condition_on_previous_text"] is False
            assert fw.kw["initial_prompt"] == eng.wake_prompt_hint == "Hermes"
            assert fw.kw["language"] == eng.asr_language == "pl"
        finally:
            eng.close()

        fw2 = FakeW()
        eng2, _, _, _ = make_engine(endpoint_mode="whisper_pure", asr_preset="improved_prompt", whisper=fw2)
        try:
            assert eng2.asr_preset == "bridge"
        finally:
            eng2.close()

        eng3, _, _, _ = make_engine(endpoint_mode="whisper_last_word", asr_preset="beam1_vad")
        try:
            assert eng3.asr_preset == "beam1_vad"
        finally:
            eng3.close()


class TestPureTranscribeAndKwargs:
    def test_pure_uses_word_prob_no_speech_and_temperature_zero(self):
        class FakeW:
            def __init__(self):
                self.kw = None

            def transcribe(self, samples, **kw):
                self.kw = kw
                segs = [
                    SegObj(" turn on light", [WordObj(" turn", 0.2, 0.6, 0.95), WordObj(" on", 0.7, 1.0, 0.9), WordObj(" light", 1.05, 1.4, 0.92)]),
                    SegObj(" bye", [WordObj(" bye", 3.4, 3.7, 0.15)]),  # low-prob hallucination at tail
                    SegObj(" extra", [WordObj(" extra", 3.7, 3.95, 0.9)], no_speech=0.95, avg_logprob=-1.6),
                ]
                return segs, None

        fw = FakeW()
        eng, _, _, _ = make_engine(endpoint_mode="whisper_pure", whisper=fw)
        try:
            txt = eng.transcribe((np.full(32000, 300.0, dtype=np.int16)).tobytes())
            assert txt == "turn on light"
            assert len(eng._last_window_words) == 3
            assert eng._last_window_words[-1][2] == pytest.approx(1.4)
            assert fw.kw["temperature"] == 0.0 and fw.kw["vad_filter"] is False
        finally:
            eng.close()

    def test_pure_english_language_kwarg_and_prompt_hint_env(self, monkeypatch):
        monkeypatch.setenv("HERMES_SPEAKER_WAKE_PROMPT_HINT", "Hermes, home assistant")
        fw_kw = {}

        class FakeW:
            def transcribe(self, samples, **kw):
                fw_kw.update(kw)
                return [SegObj(" stop music", [WordObj(" stop", 0.1, 0.4, 0.95), WordObj(" music", 0.5, 0.9, 0.95)])], None

        eng, _, _, _ = make_engine(endpoint_mode="whisper_pure", whisper=FakeW(), language="en")
        try:
            assert eng.asr_language == "en"
            out = eng.transcribe(np.full(64000, 400, dtype=np.int16).tobytes())
            assert out == "stop music"
            assert fw_kw["language"] == "en"
            assert fw_kw["initial_prompt"] == "Hermes, home assistant"
        finally:
            eng.close()

    def test_whisper_last_word_mode_keeps_original_kwargs(self):
        class FakeW:
            def __init__(self):
                self.kw = None

            def transcribe(self, samples, **kw):
                self.kw = kw
                return [SegObj(" test", [WordObj(" test", 0.1, 0.5, 0.9)])], None

        fw = FakeW()
        eng, _, _, _ = make_engine(endpoint_mode="whisper_last_word", whisper=fw)
        try:
            eng.transcribe(np.full(32000, 300, dtype=np.int16).tobytes())
            assert "temperature" not in fw.kw
            assert fw.kw["language"] == "pl" and fw.kw["beam_size"] == 1
        finally:
            eng.close()


class TestLosslessAndTrim:
    def _setup_armed(self, eng, audio, audio_end=1000.0, last_word=995.0):
        with eng.lock:
            eng.audio = bytearray(audio)
            eng.audio_end_mono = audio_end
            eng.audio_start_mono = audio_end - len(audio) / 32000.0
            eng.last_word_end_mono = last_word
            eng.state = "ARMED"
            eng.session_active = True
            eng.session_deadline = audio_end + 1000.0
            eng.pending_command = "turn on light"

    def test_default_never_trims_even_when_last_word_far_from_end(self):
        eng, _, notes, jobs = make_engine(endpoint_mode="whisper_pure", endpoint_tail_margin_ms=300)
        eng.stop_event.set()
        eng.thread.join(timeout=2)
        eng.asr_thread.join(timeout=2)
        try:
            audio = b"Z" * (10 * 32000)
            with eng.lock:
                eng._record_coverage_locked(990.0, 1000.0)
            self._setup_armed(eng, audio)
            assert eng.accept_pending_command("default lossless cut")
            assert len(jobs) == 1 and jobs[0][2] == audio and len(jobs[0][2]) == 10 * 32000
            assert eng.state == "BUSY" and "CHIME2" in notes
            # busy_entered_at refreshed despite clear() inside accept:
            assert abs(eng.busy_entered_at - time.monotonic()) < 2.0
        finally:
            eng.close()

    def test_opt_in_trim_refuses_unverified_or_partially_verified_tail(self):
        eng, _, _, jobs = make_engine(endpoint_mode="whisper_pure", endpoint_tail_margin_ms=300)
        eng.stop_event.set()
        eng.thread.join(timeout=2)
        eng.asr_thread.join(timeout=2)
        try:
            audio = b"Z" * (10 * 32000)

            # 1) No coverage -> no trim.
            self._setup_armed(eng, audio)
            assert eng.accept_pending_command("unverified", trim_to_last_word=True)
            assert jobs[-1][2] == audio

            # 2) Coverage only to 1000 while audio extends to 1002 -> no trim of post-snapshot audio.
            eng.state = "ARMED"
            with eng.lock:
                eng.audio = bytearray(audio)
                eng.audio_end_mono = 1002.0
                eng.last_word_end_mono = 995.0
                eng.coverage_intervals = []
                eng._record_coverage_locked(990.0, 1000.0)
                eng.state = "ARMED"
                eng.pending_command = "second command"
            assert eng.accept_pending_command("post-snapshot audio", trim_to_last_word=True)
            assert len(jobs[-1][2]) == 10 * 32000 and jobs[-1][2] == audio

            # 3) Hole in tail -> no trim.
            eng.state = "ARMED"
            with eng.lock:
                eng.audio = bytearray(audio)
                eng.audio_end_mono = 1000.0
                eng.last_word_end_mono = 995.0
                eng.coverage_intervals = []
                eng._record_coverage_locked(990.0, 994.0)
                eng._record_coverage_locked(997.0, 1000.0)
                eng.state = "ARMED"
                eng.pending_command = "third command"
            assert eng.accept_pending_command("hole in tail", trim_to_last_word=True)
            assert len(jobs[-1][2]) == 10 * 32000

            # 4) Full continuous coverage to audio_end -> opt-in trim allowed.
            eng.state = "ARMED"
            with eng.lock:
                eng.audio = bytearray(audio)
                eng.audio_end_mono = 1000.0
                eng.last_word_end_mono = 995.0
                eng.coverage_intervals = []
                eng._record_coverage_locked(990.0, 1000.0)
                eng.state = "ARMED"
                eng.pending_command = "fourth command"
            assert eng.accept_pending_command("fully verified tail", trim_to_last_word=True)
            expected_bytes = int(round(5.3 * 32000))
            assert len(jobs[-1][2]) == pytest.approx(expected_bytes, abs=640)
            assert jobs[-1][2] == audio[:len(jobs[-1][2])]
        finally:
            eng.close()


class SpeechAwareFakeWhisper:
    def __init__(self):
        self.lock = threading.Lock()
        self.speaking = True
        self.stop_wall = None
        self.latency = 0.25

    def transcribe(self, samples, **kw):
        snap_wall = time.monotonic()
        win_dur = len(samples) / 16000.0
        time.sleep(self.latency)
        with self.lock:
            speaking = self.speaking
            stop_wall = self.stop_wall
        if speaking or stop_wall is None:
            last_end_rel = win_dur - 0.05
        else:
            last_end_rel = max(0.05, win_dur - max(0.0, snap_wall - stop_wall))
        words = [
            WordObj(" turn", max(0.0, last_end_rel - 1.2), max(0.0, last_end_rel - 0.9), 0.9),
            WordObj(" on", max(0.0, last_end_rel - 0.8), max(0.0, last_end_rel - 0.5), 0.92),
            WordObj(" kitchen", max(0.0, last_end_rel - 0.4), last_end_rel, 0.95),
        ]
        seg = SegObj(" turn on kitchen", words, no_speech=0.05, avg_logprob=-0.2, start=0.0, end=last_end_rel)
        return [seg], None


def test_pure_live_quiet_speech_heard_and_loud_noise_in_silence_does_not_hold_recording():
    silence_s = 1.0
    fw = SpeechAwareFakeWhisper()
    eng, _, notes, jobs = make_engine(
        endpoint_mode="whisper_pure",
        whisper_silence_seconds=silence_s,
        endpoint_tail_margin_ms=200,
        whisper=fw,
    )
    try:
        with eng.lock:
            eng.session_active = True
            eng.session_deadline = time.monotonic() + 600.0
            eng.state = "ARMED"
            eng.armed_at = time.monotonic()
            eng.deadline = eng.armed_at + 20.0
        eng.clear()

        stop_feed = threading.Event()
        loud_noise_mode = [False]
        # Push 20 ms (320 samples) every 20 ms -> real-time 1x audio clock.
        quiet_pcm = (np.sin(2 * np.pi * 220 * np.arange(320) / 16000.0) * 12).astype("<i2")  # RMS ~8
        noise_pcm = (np.sin(2 * np.pi * 110 * np.arange(320) / 16000.0) * 4000).astype("<i2")  # RMS ~2800

        def feed():
            while not stop_feed.is_set():
                eng.push(noise_pcm if loud_noise_mode[0] else quiet_pcm)
                time.sleep(0.02)

        ft = threading.Thread(target=feed, daemon=True)
        ft.start()
        time.sleep(3.2)
        assert jobs == [], f"cut quiet speech early! jobs={jobs}"
        assert eng.state == "ARMED"

        t_stop = time.monotonic()
        with fw.lock:
            fw.speaking = False
            fw.stop_wall = t_stop
        loud_noise_mode[0] = True

        deadline_wait = time.monotonic() + 10.0
        while not jobs and time.monotonic() < deadline_wait:
            time.sleep(0.05)
        stop_feed.set()
        ft.join(timeout=2)

        assert len(jobs) == 1, "did not cut on Whisper silence while loud room noise was present"
        t_acc, cmd, audio = jobs[0]
        after_stop = t_acc - t_stop
        assert after_stop > silence_s - 0.05
        assert after_stop < 6.0, f"cut far too late ({after_stop:.2f}s)"
        assert "CHIME2" in notes and eng.state == "BUSY"
        assert len(audio) / 32000.0 < 12.0
    finally:
        eng.close()
