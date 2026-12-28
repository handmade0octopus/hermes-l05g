"""Deterministic virtual-clock + fake-Whisper tests for coverage & lossless audio.

Scenarios:
  A) Window latencies of 5.5s and 8.5s with speech in/around gaps: engine must NOT
     cut early and must NOT cut any speech out of `command_audio`.
  B) Words spoken AFTER the last snapshot are 100% present in `command_audio`.
  C) Positive control: after real speech end, cut happens within a bounded time
     and audio contains the whole utterance from first to last word.

All timing uses `clock_fn` (virtual clock); fake Whisper advances virtual time
via Condition waits — no GPU, no network, no multi-second real sleeps.
"""

from __future__ import annotations

import queue
import threading
import time

import numpy as np
import pytest

import realtime_whisper_wake as rw


class VirtualClock:
    def __init__(self, t0=1000.0):
        self.t = float(t0)
        self.cond = threading.Condition()

    def monotonic(self):
        with self.cond:
            return self.t

    def advance(self, dt):
        with self.cond:
            self.t += dt
            self.cond.notify_all()


class W:
    def __init__(self, word, start, end, prob=0.95):
        self.word = word
        self.start = start
        self.end = end
        self.probability = prob


class S:
    def __init__(self, text, words):
        self.text = text
        self.words = words
        self.no_speech_prob = 0.05 if words else 0.95
        self.avg_logprob = -0.2
        self.start = words[0].start if words else 0.0
        self.end = words[-1].end if words else 0.0


class TimelineWhisper:
    """Fake Whisper transcribing ground-truth segments [s0, s1] by capture-clock overlap."""

    def __init__(self, clock, segments, latency_for, fail_calls=None, snap_fn=None, pure=True):
        self.snap_fn = snap_fn
        self.clock = clock
        self.segments = list(segments)
        self.latency_for = latency_for
        self.fail_calls = set(fail_calls or ())
        self.lock = threading.Lock()
        self.calls = []
        self._n = 0
        self.aborted = threading.Event()
        self.pure = pure

    def transcribe(self, samples, **kw):
        if self.pure:
            assert kw.get("temperature") == 0.0 and kw.get("beam_size") == 1, f"bad window kw: {kw}"
        else:
            assert kw.get("beam_size") == 1 and "temperature" not in kw, f"bad bridge kw: {kw}"
        win_dur = len(samples) / 16000.0
        snap_at_call = float(self.snap_fn()) if self.snap_fn is not None else self.clock.monotonic()
        with self.lock:
            self._n += 1
            n = self._n
        lat = float(self.latency_for(n, win_dur))
        target_t = snap_at_call + lat
        while True:
            with self.clock.cond:
                if self.aborted.is_set():
                    return [], None
                if self.clock.t >= target_t - 1e-9:
                    break
                self.clock.cond.wait(timeout=0.005)
        end_t = self.clock.monotonic()
        with self.lock:
            self.calls.append((n, win_dur, snap_at_call, end_t))
        if n in self.fail_calls:
            raise RuntimeError(f"simulated whisper failure on call {n}")
        win_start = snap_at_call - win_dur
        words = []
        for s0, s1, txt in sorted(self.segments, key=lambda x: x[0]):
            mid = 0.5 * (s0 + s1)
            if win_start <= mid <= snap_at_call and s1 <= snap_at_call + 1e-6:
                ws = max(0.0, s0 - win_start)
                we = min(win_dur, max(ws + 0.01, s1 - win_start))
                words.append(W(" " + txt, ws, we))
        txt = "".join(w.word for w in words)
        seg = S(txt, words) if words else S("", [])
        return [seg], None


def make_engine(whisper, clock, **kw):
    events = queue.Queue()
    notes = []
    jobs = []
    lock = threading.Lock()

    def notify(cmd):
        with lock:
            notes.append((clock.monotonic(), cmd))
        return True

    def start_command(cmd, audio):
        with lock:
            jobs.append((clock.monotonic(), cmd, audio))

    params = dict(
        session_seconds=600.0,
        end_of_speech_seconds=4.0,
        asr_preset="bridge",
        max_command_seconds=60.0,
        endpoint_mode="whisper_pure",
        endpoint_vad_guard=False,
        endpoint_word_min_rms=0.0,
        clock_fn=clock.monotonic,
    )
    params.update(kw)
    sr_th = params.pop("silence_rms_threshold", None)
    eng = rw.RealtimeWhisperWake(whisper, events, notify, start_command, **params)
    if sr_th is not None:
        eng.silence_rms_threshold = float(sr_th)
    return eng, notes, jobs


def enter_armed(eng, clock):
    with eng.lock:
        eng.session_active = True
        eng.session_deadline = clock.monotonic() + 600.0
        eng.state = "ARMED"
        eng.armed_at = clock.monotonic()
        eng.deadline = clock.monotonic() + 20.0
    eng.clear()


def pcm_for_interval(t_start, t_end, speech_ranges, step=0.05):
    sr = 16000
    out = []
    t = t_start
    while t < t_end - 1e-9:
        chunk_end = min(t_end, t + step)
        n = max(1, int(round((chunk_end - t) * sr)))
        mid = 0.5 * (t + chunk_end)
        val = 120
        for (s0, s1, _txt, marker) in speech_ranges:
            if s0 <= mid < s1:
                val = marker
                break
        out.append(np.full(n, val, dtype="<i2"))
        t = chunk_end
    if not out:
        return np.empty(0, dtype="<i2")
    return np.concatenate(out)


def step_until(eng, clock, speech_ranges, predicate, max_virtual_s=60.0, step=0.05, real_tick_s=0.0015):
    t_next_push = clock.monotonic()
    horizon = t_next_push + max_virtual_s
    while clock.monotonic() < horizon:
        clock.advance(step)
        pcm = pcm_for_interval(t_next_push, clock.monotonic(), speech_ranges, step=0.05)
        if len(pcm):
            eng.push(pcm)
        t_next_push = clock.monotonic()
        if predicate():
            time.sleep(0.03)
            return True
        time.sleep(real_tick_s)
    return predicate()


class TestCoverageIntervalMath:
    def test_covered_until_never_jumps_hole(self):
        eng, _, _ = make_engine(None, VirtualClock(1000.0), whisper_silence_seconds=4.0)
        eng.close()
        with eng.lock:
            eng._record_coverage_locked(0.0, 10.0)
            eng._record_coverage_locked(11.6, 15.6)
            eng.last_word_end_mono = 9.9
            eng._recompute_covered_until_locked()
            assert len(eng.coverage_intervals) == 2
            covered_until = eng.covered_until_mono
        assert covered_until == pytest.approx(10.0)

        ok_new, _ = rw.whisper_last_word_cut_decision(
            now=16.0, has_command=True,
            last_word_end_mono=9.9, last_window_end_mono=15.6,
            covered_until_mono=covered_until, vad_guard=False, silence_s=4.0,
        )
        assert not ok_new, "must not cut across unverified hole"

        # Regression sensitivity: old formula without covered_until cuts across hole.
        ok_old, _ = rw.whisper_last_word_cut_decision(
            now=16.0, has_command=True,
            last_word_end_mono=9.9, last_window_end_mono=15.6,
            vad_guard=False, silence_s=4.0,
        )
        assert ok_old

        with eng.lock:
            eng.coverage_intervals = []
            eng._record_coverage_locked(20.0, 22.0)
            eng._record_coverage_locked(22.03, 24.0)  # 30ms micro-gap -> merged
            assert len(eng.coverage_intervals) == 1
            assert eng._covered_until_for_locked(21.0) == pytest.approx(24.0)
            eng.coverage_intervals = []
            eng._record_coverage_locked(20.0, 22.0)
            eng._record_coverage_locked(22.2, 24.0)  # 200ms gap -> NOT merged
            assert len(eng.coverage_intervals) == 2
            assert eng._covered_until_for_locked(21.0) == pytest.approx(22.0)

    def test_covered_until_anchor_edge_epsilon_and_no_gap_jump(self):
        eng, _, _ = make_engine(None, VirtualClock(1000.0))
        eng.close()
        with eng.lock:
            # Window ends right at word end (within epsilon) or just after word end:
            eng.coverage_intervals = [[98.0, 100.0]]
            assert eng._covered_until_for_locked(99.97) == pytest.approx(100.0)
            eng.coverage_intervals = [[100.02, 105.0]]
            assert eng._covered_until_for_locked(100.0) == pytest.approx(105.0)
            # Next interval starts 0.5 s after word end (gap > epsilon): must NOT jump!
            eng.coverage_intervals = [[90.0, 95.0], [100.5, 105.0]]
            assert eng._covered_until_for_locked(100.0) == pytest.approx(100.0)
            # Anchor sits in a 0.3 s gap after an earlier interval that ends at 99.9:
            eng.coverage_intervals = [[90.0, 99.9], [100.3, 105.0]]
            assert eng._covered_until_for_locked(100.0) == pytest.approx(100.0)
            # Bridge across later intervals only through gaps <= epsilon:
            eng.coverage_intervals = [[99.0, 101.0], [101.02, 103.0], [104.0, 106.0]]
            assert eng._covered_until_for_locked(99.5) == pytest.approx(103.0)

    def test_failed_transcribe_window_adds_no_coverage(self):
        clock = VirtualClock(4000.0)
        # All calls fail -> zero coverage intervals recorded.
        fw = TimelineWhisper(
            clock, [(4000.2, 4000.8, "hello")], lambda n, wd: 0.4,
            fail_calls=set(range(1, 100)),
            snap_fn=lambda: holder["eng"].asr_snap_at if holder.get("eng") is not None else clock.monotonic(),
        )
        eng, notes, jobs = make_engine(fw, clock, whisper_silence_seconds=1.0, silence_rms_threshold=50.0)
        holder = {"eng": eng}
        try:
            enter_armed(eng, clock)
            speech = [(4000.2, 4000.8, "hello", 4000)]
            # Engine sleeps 1 real second after a failed transcribe before retrying;
            # pump with real-time ticks so >=2 failed attempts complete.
            t_next = clock.monotonic()
            real_deadline = time.monotonic() + 6.0
            while time.monotonic() < real_deadline and not (len(fw.calls) >= 2 and not eng.asr_busy):
                clock.advance(0.05)
                eng.push(pcm_for_interval(t_next, clock.monotonic(), speech))
                t_next = clock.monotonic()
                time.sleep(0.02)
            fw.aborted.set()
            assert len(fw.calls) >= 2, f"expected >=2 failed windows, got {len(fw.calls)}"
            time.sleep(0.05)
            with eng.lock:
                assert eng.coverage_intervals == []
                assert eng.covered_until_mono == 0.0
            assert jobs == []
        finally:
            fw.aborted.set()
            eng.close()

    def test_live_worker_does_not_cut_across_hole_until_continuously_covered(self):
        clock = VirtualClock(1000.0)
        eng, _, jobs = make_engine(None, clock, whisper_silence_seconds=4.0)
        eng.close()
        eng.stop_event.clear()
        audio = b"\x11\x00" * (16 * 16000)
        with eng.lock:
            eng.audio = bytearray(audio)
            eng.audio_end_mono = 1016.0
            eng.audio_start_mono = 1000.0
            eng._record_coverage_locked(1000.0, 1010.0)
            eng._record_coverage_locked(1011.6, 1015.6)
            eng.last_word_end_mono = 1009.9
            eng._recompute_covered_until_locked()
            eng.state = "ARMED"
            eng.pending_command = "turn on kitchen light"
            eng.pending_key = ("turn", "on", "kitchen", "light")
            eng.armed_at = 1000.0
            eng.deadline = 2000.0
        t = threading.Thread(target=eng.worker, daemon=True)
        t.start()
        try:
            for _ in range(50):
                clock.advance(0.2)
                time.sleep(0.004)
            assert jobs == [], "cut occurred despite unverified hole in coverage"

            with eng.lock:
                eng._record_coverage_locked(1009.5, 1015.2)
                eng._recompute_covered_until_locked()
                cu = eng.covered_until_mono
            assert cu - 1009.9 >= 4.0

            deadline = time.monotonic() + 2.0
            while not jobs and time.monotonic() < deadline:
                clock.advance(0.05)
                time.sleep(0.01)
            assert len(jobs) == 1, "did not cut once continuous coverage exceeded silence_s"
            assert jobs[0][2] == audio, "accepted audio must be full untrimmed buffer"
        finally:
            eng.close()
            t.join(timeout=2.0)


class TestWhisperScenarios:
    @pytest.mark.parametrize("mode", ["whisper_pure", "whisper_last_word"])
    def test_scenario_A_latency_5_5_and_8_5s_windows_overlap_no_speech_lost(self, mode):
        clock = VirtualClock(1000.0)
        t0 = clock.monotonic()
        speech_end = t0 + 20.0
        speech_ranges = []
        s = t0 + 1.0
        k = 0
        while s < speech_end - 0.3:
            e = min(speech_end - 0.1, s + 0.4)
            speech_ranges.append((s, e, f"word{k}", 3000 + (k % 20) * 300))
            s += 0.8
            k += 1
        last_word_end = max(r[1] for r in speech_ranges)

        def lat_for(n, win_dur):
            if n == 1:
                return 5.5
            if n == 2:
                return 8.5
            return 2.0

        holder = {}
        fw = TimelineWhisper(
            clock, [(r[0], r[1], r[2]) for r in speech_ranges], lat_for,
            snap_fn=lambda: holder["eng"].asr_snap_at if holder.get("eng") is not None else clock.monotonic(),
            pure=(mode == "whisper_pure"),
        )
        eng, notes, jobs = make_engine(
            fw, clock, whisper_silence_seconds=4.0, silence_rms_threshold=50.0,
            endpoint_mode=mode, endpoint_vad_guard=False,
        )
        holder["eng"] = eng
        try:
            enter_armed(eng, clock)
            ok = step_until(eng, clock, speech_ranges, lambda: len(jobs) >= 1, max_virtual_s=75.0, step=0.1, real_tick_s=0.001)
            fw.aborted.set()
            assert ok, f"no command accepted within horizon; state={eng.state} jobs={len(jobs)}"
            assert len(jobs) == 1
            t_acc, cmd, audio = jobs[0]
            after_last_word = t_acc - last_word_end
            assert after_last_word > 4.0 - 0.4, f"cut too early ({after_last_word:.2f}s) after last word"
            assert after_last_word < 4.0 + 8.5 + 6.0, f"cut too late ({after_last_word:.2f}s)"
            assert eng.state == "BUSY"
            assert any(c == "CHIME2" for _, c in notes)

            armed_calls = [(n, w, s, e) for (n, w, s, e) in fw.calls if w >= 3.9]
            assert any(n >= 2 and w >= 5.5 + 4.0 - 0.05 for n, w, s, e in armed_calls), (
                f"window did not expand after 5.5s latency: {[(n, round(w, 2)) for n, w, _, _ in fw.calls[:5]]}"
            )
            assert any(w >= 8.5 + 4.0 - 0.05 for n, w, s, e in armed_calls), (
                f"window did not expand after 8.5s latency: {[(n, round(w, 2)) for n, w, _, _ in fw.calls[:5]]}"
            )

            arr = np.frombuffer(audio, dtype="<i2")
            uniq = set(np.unique(arr).tolist())
            for r in speech_ranges:
                assert r[3] in uniq, f"speech segment {r[2]} (marker {r[3]}) missing from command_audio"
        finally:
            fw.aborted.set()
            eng.close()

    def test_scenario_B_post_snapshot_untranscribed_words_100pct_in_command_audio(self):
        clock = VirtualClock(1010.0)
        eng, _, jobs = make_engine(None, clock, whisper_silence_seconds=1.0, endpoint_tail_margin_ms=200)
        eng.close()
        eng.stop_event.clear()
        arr = np.full(8 * 16000, 100, dtype="<i2")
        arr[int(1005.2 * 16000) - 1000 * 16000: int(1005.5 * 16000) - 1000 * 16000] = 7777
        arr[int(1006.5 * 16000) - 1000 * 16000: int(1007.6 * 16000) - 1000 * 16000] = 8888

        def fill():
            with eng.lock:
                eng.audio = bytearray(arr.tobytes())
                eng.audio_end_mono = 1008.0
                eng.audio_start_mono = 1000.0
                eng.coverage_intervals = []
                eng._record_coverage_locked(1000.0, 1005.0)
                eng.last_window_end_mono = 1005.0
                eng.last_word_end_mono = 1003.5
                eng._recompute_covered_until_locked()
                eng.state = "ARMED"
                eng.pending_command = "first part of command"
                eng.pending_key = ("first", "part", "of", "command")
                eng.armed_at = 1000.0
                eng.deadline = clock.monotonic() + 20.0

        fill()
        # Explicit trim_to_last_word=True refuses to drop post-snapshot audio:
        assert eng.accept_pending_command("explicit test", trim_to_last_word=True)
        assert len(jobs) == 1 and jobs[0][2] == arr.tobytes()

        # Automatic worker() cut also passes full untrimmed buffer:
        fill()
        wt = threading.Thread(target=eng.worker, daemon=True)
        wt.start()
        try:
            deadline = time.monotonic() + 2.0
            while len(jobs) < 2 and time.monotonic() < deadline:
                clock.advance(0.05)
                time.sleep(0.01)
            assert len(jobs) >= 2, "worker did not accept command"
            got = jobs[-1][2]
            assert got == arr.tobytes()
            u = set(np.unique(np.frombuffer(got, dtype="<i2")).tolist())
            assert 7777 in u and 8888 in u
        finally:
            eng.close()
            wt.join(timeout=2.0)

    @pytest.mark.parametrize("silence_s", [1.0, 4.0])
    def test_scenario_C_real_end_of_speech_cuts_promptly_and_keeps_first_to_last_word(self, silence_s):
        clock = VirtualClock(2000.0)
        t0 = clock.monotonic()
        words = []
        for k in range(8):
            s0 = t0 + 1.0 + k * 0.7
            s1 = s0 + 0.35
            words.append((s0, s1, f"w{k}", 3500 + k * 200))
        last_end = words[-1][1]
        holder = {}
        fw = TimelineWhisper(
            clock, [(w[0], w[1], w[2]) for w in words],
            lambda n, wd: 1.8,
            snap_fn=lambda: holder["eng"].asr_snap_at if holder.get("eng") is not None else clock.monotonic(),
        )
        eng, notes, jobs = make_engine(
            fw, clock, whisper_silence_seconds=silence_s, silence_rms_threshold=50.0,
        )
        holder["eng"] = eng
        try:
            enter_armed(eng, clock)
            ok = step_until(
                eng, clock, words, lambda: len(jobs) >= 1,
                max_virtual_s=40.0, step=0.05, real_tick_s=0.001,
            )
            fw.aborted.set()
            assert ok, f"silence_s={silence_s}: no cut after real speech end"
            assert len(jobs) == 1
            t_acc, _, audio = jobs[0]
            dt = t_acc - last_end
            assert dt > silence_s - 0.3
            assert dt < silence_s + 2 * 1.8 + 3.0
            assert dt < 16.0
            assert eng.state == "BUSY"
            assert any(c == "CHIME2" for _, c in notes)
            u = set(np.unique(np.frombuffer(audio, dtype="<i2")).tolist())
            for w in words:
                assert w[3] in u, f"word {w[2]} missing from final command_audio"
        finally:
            fw.aborted.set()
            eng.close()

    def test_stale_generation_window_never_adds_coverage_or_words(self):
        clock = VirtualClock(3000.0)
        holder = {}
        fw = TimelineWhisper(
            clock, [(3000.2, 3000.8, "command")], lambda n, wd: 5.0,
            snap_fn=lambda: holder["eng"].asr_snap_at if holder.get("eng") is not None else clock.monotonic(),
        )
        eng, _, jobs = make_engine(fw, clock, whisper_silence_seconds=1.0, silence_rms_threshold=50.0)
        holder["eng"] = eng
        try:
            enter_armed(eng, clock)
            speech = [(3000.2, 3000.8, "command", 4000)]
            t_next = clock.monotonic()
            deadline_busy = time.monotonic() + 2.0
            while not eng.asr_busy and time.monotonic() < deadline_busy:
                clock.advance(0.05)
                eng.push(pcm_for_interval(t_next, clock.monotonic(), speech))
                t_next = clock.monotonic()
                time.sleep(0.005)
            assert eng.asr_busy, "expected asr_worker to be inside slow transcribe"
            eng.events.put(("START", "PLAY"))
            deadline = time.monotonic() + 1.0
            while eng.state != "PLAYING" and time.monotonic() < deadline:
                time.sleep(0.01)
            clock.advance(8.0)
            time.sleep(0.15)
            with eng.lock:
                assert eng.coverage_intervals == []
                assert eng.covered_until_mono == 0.0
                assert eng.last_word_end_mono == 0.0
                assert eng.state == "PLAYING"
            assert jobs == []
        finally:
            fw.aborted.set()
            eng.close()
