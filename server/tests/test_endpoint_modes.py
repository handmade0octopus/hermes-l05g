"""Unit and concurrency tests for endpoint modes, SpeechTailTracker, and barge-in.

Offline only: fake Whisper and fake KWS, no GPU, no external network.
"""

from __future__ import annotations

import queue
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

import realtime_whisper_wake as rw


def wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("Timed out waiting for condition")


class FakeWord:
    def __init__(self, word, start, end, prob=0.9):
        self.word = word
        self.start = start
        self.end = end
        self.probability = prob


class FakeSegment:
    def __init__(self, text, start, end, words=None, no_speech=0.05):
        self.text = text
        self.start = start
        self.end = end
        self.words = words
        self.no_speech_prob = no_speech
        self.avg_logprob = -0.2


class FakeRealtimeWhisper:
    """Sliding-window Whisper simulator with inference delay and word timestamps."""

    def __init__(self):
        self.lock = threading.Lock()
        self.text_mode = "continuous"  # 'continuous' | 'fixed' | 'empty'
        self.fixed_text = ""
        self.speech_stop_wall = None
        self.latency = 0.2
        self.calls = []
        self.kwargs_seen = []
        self.word_counter = 0

    def transcribe(self, samples, **kw):
        assert kw.get("word_timestamps") is True, "engine must request word_timestamps=True"
        win_dur = len(samples) / 16000.0
        t_start = time.monotonic()
        time.sleep(self.latency)
        with self.lock:
            self.calls.append((t_start, win_dur, time.monotonic()))
            self.kwargs_seen.append(dict(kw))
            mode = self.text_mode
            fixed = self.fixed_text
            stop_wall = self.speech_stop_wall
            self.word_counter += 1
            n = self.word_counter
        if mode == "empty":
            return [], None
        if mode == "fixed":
            words_txt = fixed.split()
            last_end_rel = win_dur - 0.15
            step = max(0.2, (win_dur - 0.5) / max(1, len(words_txt)))
            words = [
                FakeWord(
                    w,
                    max(0.0, last_end_rel - (len(words_txt) - i) * step),
                    max(0.05, last_end_rel - (len(words_txt) - i - 1) * step),
                )
                for i, w in enumerate(words_txt)
            ]
            seg = FakeSegment(" ".join(words_txt), 0.0, win_dur, words)
            return [seg], None
        if stop_wall is not None and t_start > stop_wall:
            last_end_rel = max(0.01, win_dur - (t_start - stop_wall))
        else:
            last_end_rel = min(
                win_dur,
                max(0.01, (stop_wall - (t_start - win_dur)) if stop_wall is not None else win_dur - 0.12),
            )
        base_words = ["turn", "on", "kitchen", f"light{n}"]
        span = 1.6
        words = []
        for i, wtxt in enumerate(base_words):
            we = max(0.05, last_end_rel - (len(base_words) - 1 - i) * (span / len(base_words)))
            ws = max(0.0, we - 0.2)
            words.append(FakeWord(wtxt, ws, we))
        text = " ".join(base_words)
        return [FakeSegment(" " + text, 0.0, last_end_rel, words)], None


class FakeRaven:
    def __init__(self):
        self.triggered = False
        self.feed_calls = 0
        self.flush_calls = 0
        self.last_score = 0.92
        self.healthy = True

    def feed(self, pcm_bytes):
        self.feed_calls += 1
        if self.triggered:
            self.triggered = False
            return ["hermes"]
        return []

    def flush(self):
        self.flush_calls += 1

    def reset(self):
        pass


def loud_pcm(seconds, amp=1800):
    n = int(seconds * 16000)
    t = np.arange(n, dtype=np.float32) / 16000.0
    env = 0.65 + 0.35 * np.sin(2 * np.pi * 4.0 * t)
    sig = amp * env * (
        0.6 * np.sin(2 * np.pi * 170 * t)
        + 0.3 * np.sin(2 * np.pi * 700 * t)
        + 0.2 * np.sin(2 * np.pi * 1800 * t)
    )
    return np.clip(sig, -32000, 32000).astype("<i2")


def make_engine(**kw):
    events = kw.pop("events", queue.Queue())
    notes = kw.pop("notes", [])
    jobs = kw.pop("jobs", [])
    nlock = threading.Lock()

    def notify(cmd):
        with nlock:
            notes.append(cmd)
        return True

    def start_command(cmd, audio):
        with nlock:
            jobs.append((time.monotonic(), cmd, audio))

    whisper = kw.pop("whisper", FakeRealtimeWhisper())
    params = dict(
        session_seconds=600.0,
        end_of_speech_seconds=4.0,
        asr_preset="bridge",
        max_command_seconds=60.0,
    )
    params.update(kw)
    eng = rw.RealtimeWhisperWake(whisper, events, notify, start_command, **params)
    return eng, whisper, events, notes, jobs


class TestPureCutDecision:
    def test_requires_command_and_word(self):
        ok, _ = rw.whisper_last_word_cut_decision(
            now=100.0, has_command=False, last_word_end_mono=50.0, last_window_end_mono=50.5
        )
        assert not ok
        ok, _ = rw.whisper_last_word_cut_decision(
            now=100.0, has_command=True, last_word_end_mono=0.0, last_window_end_mono=50.5
        )
        assert not ok

    def test_short_natural_pause_not_cut(self):
        for pause in (0.3, 0.8, 0.99):
            ok, _ = rw.whisper_last_word_cut_decision(
                now=10.0 + pause, has_command=True,
                last_word_end_mono=10.0, last_window_end_mono=10.4,
                tail_speech_active=True, silence_s=1.0,
            )
            assert not ok

    def test_cut_after_threshold_when_quiet(self):
        ok, reason = rw.whisper_last_word_cut_decision(
            now=11.0, has_command=True,
            last_word_end_mono=10.0, last_window_end_mono=10.2,
            tail_speech_active=False, vad_guard=True, silence_s=1.0,
        )
        assert ok and "Whisper last word" in reason

    def test_vad_guard_protects_speech_during_inference(self):
        ok, _ = rw.whisper_last_word_cut_decision(
            now=11.2, has_command=True,
            last_word_end_mono=10.0, last_window_end_mono=10.1,
            tail_speech_active=True, tail_guard_ready=True, vad_guard=True, silence_s=1.0,
        )
        assert not ok
        ok2, _ = rw.whisper_last_word_cut_decision(
            now=11.3, has_command=True,
            last_word_end_mono=10.0, last_window_end_mono=10.1,
            tail_speech_active=False, tail_guard_ready=True, vad_guard=True, silence_s=1.0,
        )
        assert ok2

    def test_covered_until_overrides_last_window_end(self):
        # Hole between word end and last_window_end: raw last_window_end says 12s,
        # covered_until_mono=100.1 says only 0.1s verified -> must NOT cut without VAD guard.
        ok, reason = rw.whisper_last_word_cut_decision(
            now=112.0, has_command=True,
            last_word_end_mono=100.0, last_window_end_mono=112.0,
            vad_guard=False, silence_s=1.0, covered_until_mono=100.1,
        )
        assert not ok and "verified tail" in reason
        ok2, _ = rw.whisper_last_word_cut_decision(
            now=112.0, has_command=True,
            last_word_end_mono=100.0, last_window_end_mono=100.1,
            vad_guard=False, silence_s=1.0, covered_until_mono=101.2,
        )
        assert ok2

    def test_pure_whisper_without_vad_or_when_tracker_not_ready(self):
        for ready in (True, False):
            ok, _ = rw.whisper_last_word_cut_decision(
                now=12.0, has_command=True,
                last_word_end_mono=10.0, last_window_end_mono=10.2,
                tail_speech_active=False, tail_guard_ready=ready,
                vad_guard=False, silence_s=1.0,
            )
            assert not ok
        ok_notready, _ = rw.whisper_last_word_cut_decision(
            now=12.0, has_command=True,
            last_word_end_mono=10.0, last_window_end_mono=10.2,
            tail_speech_active=False, tail_guard_ready=False, vad_guard=True, silence_s=1.0,
        )
        assert not ok_notready
        ok2, _ = rw.whisper_last_word_cut_decision(
            now=12.0, has_command=True,
            last_word_end_mono=10.0, last_window_end_mono=11.1,
            tail_speech_active=False, tail_guard_ready=False, vad_guard=False, silence_s=1.0,
        )
        assert ok2

    def test_simulated_30s_continuous_speech_never_cut(self):
        latency = 1.8
        silence_s = 1.0
        t0 = 1000.0
        end_sim = t0 + 30.0
        for vad_guard in (True, False):
            last_word_end = 0.0
            last_win_end = 0.0
            snaps = [t0 + 4.0 + k * latency for k in range(18)]
            completed = [(s + latency, min(s - 0.2, end_sim - 0.03), s) for s in snaps]
            now = t0 + 0.2
            cut_time = None
            while now < t0 + 38.0:
                for rt, wc, we in completed:
                    if rt <= now:
                        last_word_end = max(last_word_end, wc)
                        last_win_end = max(last_win_end, we)
                tail_active = (now - silence_s) < end_sim
                ok, _ = rw.whisper_last_word_cut_decision(
                    now=now, has_command=True,
                    last_word_end_mono=last_word_end, last_window_end_mono=last_win_end,
                    tail_speech_active=tail_active, tail_guard_ready=True,
                    vad_guard=vad_guard, silence_s=silence_s,
                )
                if ok:
                    cut_time = now
                    break
                now += 0.05
            assert cut_time is not None
            assert cut_time >= end_sim + silence_s - 1e-6
            assert cut_time - end_sim - silence_s < 4.0


class TestSpeechTailTracker:
    def test_pause_0_8s_not_cut_and_clears_after_threshold_plus_hangover(self):
        tr = rw.SpeechTailTracker(enabled=True, min_rms=180.0, hangover_s=0.1)

        class FakeVad:
            def is_speech(self, b, sr):
                return True

        tr.vad = FakeVad()
        segments = [(6.0, True), (0.8, False), (8.0, True), (4.0, False)]
        samples = np.concatenate([
            np.full(int(round(d * 16000)), 1500 if sp else 90, dtype="<i2")
            for d, sp in segments
        ])
        chunk = 320  # exact 20 ms frames (no partial-frame remainder dropped)
        bounds = []
        acc = 0.0
        for d, _ in segments:
            bounds.append((acc, acc + d))
            acc += d
        timeline = []
        for i in range(0, len(samples) - chunk + 1, chunk):
            t_end = (i + chunk) / 16000.0
            tr.feed(samples[i:i + chunk], now=t_end)
            active, ready, q_age, thr = tr.tail_speech(t_end, 1.0)
            if t_end >= 0.30:
                assert ready
            si = next((idx for idx, (b0, b1) in enumerate(bounds) if b0 <= t_end < b1), 0)
            timeline.append((t_end, active, si))
        during = [a for (t, a, _) in timeline if 1.5 < t < 14.0]
        assert all(during), "guard dropped during 0.8s sub-threshold pause or speech"
        after = [t for (t, a, si) in timeline if si == 3 and not a]
        assert after
        clear_delay = after[0] - bounds[3][0]
        assert clear_delay == pytest.approx(1.1, abs=0.08)

    def test_adaptive_noise_floor_threshold_bounds(self):
        for base_rms in (110.0, 500.0):
            tr = rw.SpeechTailTracker(enabled=True, min_rms=180.0, hangover_s=0.1, nf_ratio=1.6)

            class FakeVad:
                speech_now = False

                def is_speech(self, b, sr):
                    return self.speech_now

            fv = FakeVad()
            tr.vad = fv
            blk = np.full(320, int(base_rms), dtype="<i2")
            for k in range(200):
                tr.feed(blk, now=(k + 1) * 0.02)
            active, ready, q_age, thr = tr.tail_speech(4.0, 1.0)
            expected_thr = max(180.0, 1.6 * min(300.0, max(80.0, base_rms)))
            assert thr == pytest.approx(expected_thr, abs=2.0)
            assert not active and ready and q_age > 2.0
            fv.speech_now = True
            loud = np.full(320, int(thr * 1.5), dtype="<i2")
            for k in range(20):
                tr.feed(loud, now=4.0 + (k + 1) * 0.02)
            active2, _, q_age2, _ = tr.tail_speech(4.4, 1.0)
            assert active2 and q_age2 < 0.5

    def test_rms_fallback_works_without_webrtcvad_package(self):
        # webrtcvad is intentionally NOT installed in the minimal test venv.
        tr = rw.SpeechTailTracker(enabled=True, min_rms=180.0, hangover_s=0.05)
        if tr.vad is None:
            # Pure RMS fallback: frames marked is_speech=True internally, RMS threshold decides.
            quiet = np.full(320, 80, dtype="<i2")
            loud = np.full(320, 1500, dtype="<i2")
            t = 0.0
            for _ in range(50):
                t += 0.02
                tr.feed(quiet, now=t)
            active, ready, q_age, thr = tr.tail_speech(t, 0.6)
            assert ready and not active and thr >= 180.0
            for _ in range(10):
                t += 0.02
                tr.feed(loud, now=t)
            active2, ready2, q_age2, _ = tr.tail_speech(t, 0.6)
            assert active2 and ready2 and q_age2 < 0.2

    def test_tracker_disabled_collects_nothing(self):
        tr = rw.SpeechTailTracker(enabled=False)
        assert tr.vad is None
        tr.feed(np.full(1600, 9000, dtype="<i2"), now=10.0)
        assert len(tr._frames) == 0
        active, ready, *_ = tr.tail_speech(10.0, 1.0)
        assert active is False and ready is False


class TestBargeInAndBusy:
    def _engine(self, barge_in_busy=True, barge_in_playing=False, **kw):
        events = queue.Queue()
        notes = []
        jobs = []
        barge_calls = []

        def notify(cmd):
            notes.append(cmd)
            return True

        eng = rw.RealtimeWhisperWake(
            FakeRealtimeWhisper(), events, notify, lambda c, a: jobs.append((c, a)),
            raven=FakeRaven(),
            barge_in_busy=barge_in_busy,
            barge_in_playing=barge_in_playing,
            barge_in_min_busy_seconds=kw.pop("barge_in_min_busy_seconds", 0.1),
            on_barge_in=lambda: barge_calls.append(time.monotonic()),
            endpoint_mode=kw.pop("endpoint_mode", "whisper_last_word"),
            **kw,
        )
        return eng, events, notes, jobs, barge_calls

    def test_kws_listen_states_and_busy_barge_in_happy_path(self):
        eng, events, notes, jobs, barge_cb = self._engine(barge_in_busy=True, barge_in_min_busy_seconds=0.1)
        try:
            assert eng.kws_listen_states == {"IDLE", "SESSION", "ARMED", "BUSY"}
            with eng.lock:
                eng.state = "BUSY"
                eng.busy_entered_at = time.monotonic() - 2.0
                eng.session_active = True
                eng.session_deadline = time.monotonic() + 600.0
            pcm = loud_pcm(0.1)
            eng.raven.triggered = True
            eng.push(pcm)
            assert eng.raven.feed_calls > 0, "KWS must receive PCM during BUSY"
            wait_for(lambda: eng.state == "ARMED", timeout=2.0)
            assert "CHIME1" in notes
            assert eng.session_active
            assert eng.barge_in_candidate is False
            wait_for(lambda: len(barge_cb) == 1, timeout=1.0)
            time.sleep(0.05)
            assert len(barge_cb) == 1, "on_barge_in must fire exactly once"

            # Stale DONE from interrupted playback must NOT knock us out of ARMED.
            events.put(("DONE", "PLAY"))
            time.sleep(0.15)
            assert eng.state == "ARMED"

            # New command accepted via whisper_last_word with VAD guard off.
            eng.whisper.text_mode = "fixed"
            eng.whisper.fixed_text = "turn on the desk lamp now"
            eng.whisper.latency = 0.1
            eng.endpoint_vad_guard = False
            eng.speech_tracker.enabled = False
            stop = threading.Event()

            def feed():
                while not stop.is_set():
                    eng.push(loud_pcm(0.05, 1500))
                    time.sleep(0.03)

            ft = threading.Thread(target=feed, daemon=True)
            ft.start()
            time.sleep(0.6)
            stop.set()
            ft.join(timeout=1)
            # Switch to silence so last-word silence completes.
            t_end = time.monotonic()
            with eng.whisper.lock:
                eng.whisper.speech_stop_wall = t_end
            deadline = time.monotonic() + 8.0
            while not jobs and time.monotonic() < deadline:
                eng.push(np.full(800, 20, dtype="<i2"))
                time.sleep(0.03)
            assert len(jobs) == 1, f"new command not accepted: jobs={jobs}"
            assert eng.state == "BUSY" and "CHIME2" in notes
            assert isinstance(jobs[0][0], str) and len(jobs[0][0].split()) >= 2
        finally:
            eng.close()

    def test_busy_barge_in_disabled_flag_stops_kws_in_busy(self):
        eng, events, notes, jobs, barge_cb = self._engine(barge_in_busy=False)
        try:
            assert "BUSY" not in eng.kws_listen_states
            with eng.lock:
                eng.state = "BUSY"
                eng.busy_entered_at = time.monotonic() - 5.0
            eng.raven.triggered = True
            eng.push(loud_pcm(0.2))
            time.sleep(0.2)
            assert eng.raven.feed_calls == 0
            assert eng.state == "BUSY" and barge_cb == []
        finally:
            eng.close()

    def test_barge_in_candidate_preserved_until_min_busy_age(self):
        eng, events, notes, jobs, barge_cb = self._engine(
            barge_in_busy=True, barge_in_min_busy_seconds=0.4
        )
        try:
            with eng.lock:
                eng.state = "BUSY"
                eng.busy_entered_at = eng._now() - 0.05  # younger than min age
            eng.raven.triggered = True
            eng.push(loud_pcm(0.1))
            time.sleep(0.15)
            # Candidate preserved across push/loop while min age not reached:
            assert eng.barge_in_candidate is True
            assert eng.state == "BUSY" and not barge_cb
            # Advance past min age -> barge-in fires.
            with eng.lock:
                eng.busy_entered_at = eng._now() - 1.0
            wait_for(lambda: eng.state == "ARMED" and len(barge_cb) == 1, timeout=2.0)
            assert eng.barge_in_candidate is False
        finally:
            eng.close()

    def test_playing_barge_in_opt_in_and_min_age_1_5s(self):
        eng, events, notes, jobs, barge_cb = self._engine(barge_in_busy=True)
        try:
            assert eng.barge_in_playing is False
            assert "PLAYING" not in eng.kws_listen_states
            with eng.lock:
                eng.state = "PLAYING"
                eng.playing_entered_at = time.monotonic() - 5.0
            eng.raven.triggered = True
            eng.push(loud_pcm(0.2))
            time.sleep(0.15)
            assert eng.state == "PLAYING"
        finally:
            eng.close()

        eng2, events2, notes2, _, cb2 = self._engine(barge_in_playing=True)
        try:
            assert eng2.barge_in_playing is True and "PLAYING" in eng2.kws_listen_states
            with eng2.lock:
                eng2.state = "PLAYING"
                eng2.playing_entered_at = time.monotonic() - 0.5  # < 1.5s
            eng2.raven.triggered = True
            eng2.push(loud_pcm(0.2))
            time.sleep(0.15)
            assert eng2.state == "PLAYING" and cb2 == []
            with eng2.lock:
                eng2.playing_entered_at = time.monotonic() - 2.0
            # barge_in_candidate was cleared on non-PLAYING-eligible push, so trigger again
            eng2.raven.triggered = True
            eng2.push(loud_pcm(0.1))
            wait_for(lambda: eng2.state == "ARMED" and len(cb2) == 1, timeout=2.0)
        finally:
            eng2.close()

    def test_busy_entered_at_set_on_accept_and_watchdog_uses_it(self):
        eng, events, notes, jobs, _ = self._engine(max_busy_seconds=0.4, barge_in_min_busy_seconds=10.0)
        try:
            with eng.lock:
                eng.session_active = True
                eng.session_deadline = time.monotonic() + 600.0
                eng.state = "ARMED"
                eng.pending_command = "turn on lights"
            before = time.monotonic()
            assert eng.accept_pending_command("test accept")
            assert eng.state == "BUSY"
            assert before - 0.1 <= eng.busy_entered_at <= time.monotonic() + 0.1
            # Without busy_entered_at being updated, a previous stale timestamp would
            # fire immediately; instead watchdog fires ~max_busy_seconds after entry.
            time.sleep(0.05)
            assert eng.state == "BUSY"
            wait_for(lambda: eng.state == "SESSION", timeout=2.0)
            assert notes[-1] == "WHITE"
            assert eng.session_deadline > time.monotonic() + 500

            # Non-session BUSY watchdog returns to IDLE.
            with eng.lock:
                eng.session_active = False
                eng.state = "BUSY"
                eng.busy_entered_at = time.monotonic() - 5.0
            wait_for(lambda: eng.state == "IDLE", timeout=2.0)
            assert notes[-1] == "IDLE"
        finally:
            eng.close()

    def test_error_event_releases_armed_and_busy_states(self):
        # Session ARMED -> SESSION (WHITE); non-session BUSY -> IDLE.
        eng, events, notes, jobs, _ = self._engine()
        try:
            with eng.lock:
                eng.session_active = True
                eng.session_deadline = time.monotonic() + 600.0
                eng.state = "ARMED"
            events.put(("ERROR", ""))
            wait_for(lambda: eng.state == "SESSION")
            assert notes[-1] == "WHITE"
            assert eng.session_deadline > time.monotonic() + 500

            with eng.lock:
                eng.session_active = False
                eng.state = "BUSY"
            events.put(("ERROR", ""))
            wait_for(lambda: eng.state == "IDLE")
            assert notes[-1] == "IDLE"
        finally:
            eng.close()


class TestInteriorWakeEndpoint:
    def test_english_hey_hermes_interior_cut_and_alignment(self):
        eng, _, _, _, _ = make_engine(language="en", endpoint_mode="whisper_last_word")
        try:
            assert eng.wake_pattern.search("Hey Hermes") is not None
            pcm_arr = np.full(5 * 16000, 1200, dtype="<i2")
            pcm = pcm_arr.tobytes()
            text = "Hey Hermes, turn on the kitchen light, hey Hermes"
            with eng.lock:
                eng.state = "ARMED"
                eng.session_active = True
                eng.audio = bytearray(pcm)
                eng.asr_snap_bytes = len(pcm)
                eng._last_window_words = [
                    ("Hey", 0.0, 0.2), ("Hermes", 0.2, 0.5),
                    ("turn", 0.7, 0.9), ("on", 0.9, 1.0),
                    ("the", 1.0, 1.1), ("kitchen", 1.1, 1.4), ("light", 1.4, 1.7),
                    ("hey", 4.2, 4.4), ("Hermes", 4.4, 4.7),
                ]
                ep = eng._session_endpoint_slice_locked(text, pcm)
            assert ep is not None
            fallback, cut_audio, pos = ep
            assert fallback == "turn on the kitchen light"
            assert cut_audio == pcm[:len(cut_audio)]
            assert 4.5 < pos < 5.0, f"unexpected cut pos {pos}"
            # Never sliced away prior speech: starts from byte 0.
            assert len(cut_audio) > int(4.4 * 32000)
        finally:
            eng.close()

    def test_custom_wake_words_and_polish_interior(self):
        eng, _, _, _, _ = make_engine(language="pl", endpoint_mode="acoustic")
        try:
            pcm = np.full(4 * 16000, 900, dtype="<i2").tobytes()
            with eng.lock:
                eng.audio = bytearray(pcm)
                eng.asr_snap_bytes = len(pcm)
                eng._last_window_words = []
                ep = eng._session_endpoint_slice_locked("Hermes włącz lampkę w pokoju Hermes", pcm)
            assert ep is not None
            assert ep[0] == "włącz lampkę w pokoju"
        finally:
            eng.close()

        eng2, _, _, _, _ = make_engine(language="en", wake_words=["computer"], endpoint_mode="acoustic")
        try:
            pcm = np.full(4 * 16000, 900, dtype="<i2").tobytes()
            with eng2.lock:
                eng2.audio = bytearray(pcm)
                eng2.asr_snap_bytes = len(pcm)
                eng2._last_window_words = []
                ep = eng2._session_endpoint_slice_locked("computer set timer for five minutes computer", pcm)
            assert ep is not None
            assert ep[0] == "set timer for five minutes"
        finally:
            eng2.close()

    def test_interior_cut_env_disable_and_silent_hallucination_guard(self, monkeypatch):
        monkeypatch.setenv("HERMES_SPEAKER_INTERIOR_WAKE_ENDPOINT", "0")
        eng, _, _, _, _ = make_engine(language="en")
        try:
            assert eng.interior_wake_endpoint is False
            pcm = np.full(4 * 16000, 1000, dtype="<i2").tobytes()
            with eng.lock:
                eng.audio = bytearray(pcm)
                eng.asr_snap_bytes = len(pcm)
                assert eng._session_endpoint_slice_locked("turn on light hey Hermes", pcm) is None
        finally:
            eng.close()

        # Local RMS guard rejects hallucinated wake word on silent PCM.
        eng2, _, _, _, _ = make_engine(language="en", interior_wake_endpoint=True)
        try:
            pcm = np.zeros(4 * 16000, dtype="<i2").tobytes()
            with eng2.lock:
                eng2.audio = bytearray(pcm)
                eng2.asr_snap_bytes = len(pcm)
                eng2._last_window_words = []
                assert eng2._session_endpoint_slice_locked("turn on light, hey Hermes", pcm) is None
        finally:
            eng2.close()


class TestLanguageAndAsrPrompt:
    def test_asr_language_used_for_windows_and_prompt_priority(self, monkeypatch):
        class CapWhisper:
            def __init__(self):
                self.kw = None

            def transcribe(self, samples, **kw):
                self.kw = kw
                return [SimpleNamespace(text=" ok light", words=[FakeWord(" ok", 0.1, 0.3), FakeWord(" light", 0.4, 0.6)])], None

        cw = CapWhisper()
        eng = rw.RealtimeWhisperWake(
            cw, queue.Queue(), lambda c: True, lambda c, a: None,
            language="en", asr_preset="improved_prompt", asr_prompt="ExplicitPrompt Hermes",
        )
        try:
            assert eng.asr_prompt_text == "ExplicitPrompt Hermes"
            assert eng.asr_language == "en"
            out = eng.transcribe(np.full(64000, 500, dtype="<i2").tobytes())
            assert out == "ok light"
            assert cw.kw["language"] == "en"
            assert cw.kw["initial_prompt"] == "ExplicitPrompt Hermes"
        finally:
            eng.close()

        monkeypatch.setenv("HERMES_SPEAKER_ASR_PROMPT", "EnvPrompt Hermes")
        eng2 = rw.RealtimeWhisperWake(
            cw, queue.Queue(), lambda c: True, lambda c, a: None, language="en",
        )
        try:
            assert eng2.asr_prompt_text == "EnvPrompt Hermes"
        finally:
            eng2.close()

        eng3 = rw.RealtimeWhisperWake(
            cw, queue.Queue(), lambda c: True, lambda c, a: None, language="en",
        )
        monkeypatch.delenv("HERMES_SPEAKER_ASR_PROMPT")
        # Default prompt resolves by language after construction; also check default_asr_prompt path:
        from bridge_config import default_asr_prompt
        assert rw.whisper_asr_kwargs("improved_prompt", language="en")["initial_prompt"] == default_asr_prompt("en")
        try:
            assert eng3.language == "en" and eng3.wake_words == rw.WAKE_WORDS_EN
        finally:
            eng3.close()

    def test_snapshot_even_bytes_for_fractional_seconds(self):
        eng = rw.RealtimeWhisperWake(None, queue.Queue(), lambda c: True, lambda c, a: None)
        try:
            with eng.lock:
                eng.audio = bytearray(b"\x01\x02" * 1000)
                snap = eng._snapshot_locked(1.23456)
            assert len(snap) % 2 == 0 and len(snap) <= 2 * int(16000 * 1.23456)
        finally:
            eng.close()

    def test_default_endpoint_mode_is_whisper_last_word_and_acoustic_selectable(self, monkeypatch):
        monkeypatch.delenv("HERMES_SPEAKER_ENDPOINT_MODE", raising=False)
        eng = rw.RealtimeWhisperWake(None, queue.Queue(), lambda c: True, lambda c, a: None)
        try:
            assert eng.endpoint_mode == "whisper_last_word"
            assert eng.whisper_silence_seconds == pytest.approx(1.0)
        finally:
            eng.close()
        eng2 = rw.RealtimeWhisperWake(
            None, queue.Queue(), lambda c: True, lambda c, a: None, endpoint_mode="acoustic",
            whisper_silence_seconds=99.0,
        )
        try:
            assert eng2.endpoint_mode == "acoustic"
            assert eng2.whisper_silence_seconds <= 5.0  # clamped 0.3..5.0
        finally:
            eng2.close()
