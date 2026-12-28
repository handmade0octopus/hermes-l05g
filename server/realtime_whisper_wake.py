"""Real-time sliding-window Whisper wake engine with no stale-audio backlog.

State machine coordinating KWS hits, optional legacy ASR wake-word matching,
command endpointing (KWS second-hit, interior wake-word text cut, Whisper
last-word + coverage endpoint, or legacy acoustic silence) and barge-in during
BUSY (opt-in PLAYING). The control loop never runs Whisper itself.
"""

from __future__ import annotations

from collections import deque
import os
import queue
import re
import threading
import time
import unicodedata
import wave

import numpy as np

from bridge_config import default_asr_prompt


WAKE_WORDS_PL = frozenset({"hermes", "hermesie", "hermez"})
WAKE_WORDS_EN = frozenset({"hermes"})
# Backwards-compatible module-level defaults (Polish "Hermes" + vocative form).
WAKE_WORDS = WAKE_WORDS_PL
WAKE_PATTERN = re.compile(r"\b(?:hermes|hermesie|hermez)\b", flags=re.IGNORECASE)
LEADING_WAKE_RE = re.compile(r"^\s*(?:hermes|hermesie|hermez)\b[\s,.:;!?\-]*", flags=re.IGNORECASE)
TRAILING_WAKE_RE = re.compile(r"[\s,.\-]*\b(?:hermes|hermesie|hermez)[\s,.:;!?]*$", flags=re.IGNORECASE)

# Letters and digits used by Polish and English ASR transcripts.
WORD_RE = re.compile(r"[a-ząćęłńóśźż0-9]+")
LETTER_CLASS_RE = r"a-ząćęłńóśźż0-9"

# Safe default single-word commands: playback control ONLY (never device power
# verbs such as "turn on"/"włącz"/"wyłącz", which noise hallucinations could trigger).
DEFAULT_SINGLE_WORD_COMMANDS_PL = "stop,pauza,wstrzymaj,wznów,dalej"
DEFAULT_SINGLE_WORD_COMMANDS_EN = "stop,pause,mute,unmute,next,resume"

# Micro-gap epsilon allowed when verifying continuous coverage at the last word.
COVERAGE_ANCHOR_EPS_S = 0.05


def wake_regexes(
    language: str = "pl",
    wake_words: list[str] | tuple[str, ...] | set[str] | None = None,
    allow_hey_prefix: bool | None = None,
) -> tuple[re.Pattern, re.Pattern, re.Pattern]:
    """Compile (wake, leading, trailing) regexes for a wake-word configuration."""
    lang = (language or "pl").lower()
    if wake_words:
        words = [w.strip().lower() for w in wake_words if w and w.strip()]
        if not words:
            raise ValueError("wake_words must contain at least one non-empty word")
    elif lang.startswith("en"):
        words = sorted(WAKE_WORDS_EN, key=len, reverse=True)
    else:
        words = sorted(WAKE_WORDS_PL, key=len, reverse=True)
    if allow_hey_prefix is None:
        allow_hey_prefix = lang.startswith("en")
    alternation = "|".join(re.escape(w) for w in sorted(set(words), key=len, reverse=True))
    prefix = r"(?:(?:hey|hei)[\s,.:-]+)?" if allow_hey_prefix else r""
    body = rf"{prefix}(?:{alternation})"
    wake_re = re.compile(rf"\b{body}\b", flags=re.IGNORECASE)
    leading_re = re.compile(rf"^\s*{body}\b[\s,.:;!?\-]*", flags=re.IGNORECASE)
    trailing_re = re.compile(rf"[\s,.\-]*\b{body}[\s,.:;!?]*$", flags=re.IGNORECASE)
    return wake_re, leading_re, trailing_re


def _extract_with_pattern(text: str, pattern: re.Pattern) -> tuple[str, bool] | None:
    matches = list(pattern.finditer(text))
    if not matches:
        return None
    last = matches[-1]
    tail = text[last.end():].strip(" \t,.?!;:")
    if tail:
        return tail, False

    # A trailing second wake word is an explicit end-of-question marker:
    # supports both "question, <wake>" and "<wake>, question, <wake>".
    before = text[:last.start()].strip(" \t,.?!;:")
    if len(matches) > 1 and not text[:matches[0].start()].strip(" \t,.?!;:"):
        before = text[matches[0].end():last.start()].strip(" \t,.?!;:")
    return before, True


def extract_command(text: str, language: str = "pl") -> tuple[str, bool] | None:
    """Return (command, explicit_end), or None when no wake word is present."""
    pattern, _, _ = wake_regexes(language)
    return _extract_with_pattern(text, pattern)


def clean_command_text(text: str, language: str = "pl") -> str:
    """Strip only a leading or trailing standalone wake word.

    Never slices at an interior 'Hermes': a long utterance can legitimately
    mention the wake word mid-sentence (e.g. "the wake word Hermes stopped working"),
    and slicing at the last match would drop most of the user's command.
    """
    _, leading_re, trailing_re = wake_regexes(language)
    return _clean_with_res(text, leading_re, trailing_re)


def _clean_with_res(text: str, leading_re: re.Pattern, trailing_re: re.Pattern) -> str:
    cleaned = leading_re.sub("", text, count=1).strip(" \t,.?!;:")
    cleaned = trailing_re.sub("", cleaned).strip(" \t,.?!;:")
    return cleaned


def _plain_ascii_words(text: str) -> list[str]:
    s = str(text).replace("ł", "l").replace("Ł", "L")
    plain = unicodedata.normalize("NFKD", s.lower()).encode("ascii", "ignore").decode("ascii")
    return re.findall(r"[a-z0-9]+", plain)


def command_min_words(value=None) -> int:
    if value is None:
        value = os.environ.get("HERMES_SPEAKER_MIN_COMMAND_WORDS", "2")
    try:
        v = int(str(value).strip())
    except (TypeError, ValueError):
        v = 2
    return max(1, min(30, v))


def default_single_word_commands(language: str | None = None) -> str:
    lang = (
        language
        or os.environ.get("HERMES_SPEAKER_WAKE_LANGUAGE")
        or os.environ.get("HERMES_SPEAKER_LANGUAGE")
        or "pl"
    ).lower()
    return DEFAULT_SINGLE_WORD_COMMANDS_EN if lang.startswith("en") else DEFAULT_SINGLE_WORD_COMMANDS_PL


def single_word_command_set(raw=None, language: str | None = None) -> set[str]:
    if raw is None:
        raw = os.environ.get("HERMES_SPEAKER_SINGLE_WORD_COMMANDS")
        if raw is None:
            raw = default_single_word_commands(language)
    items = raw if isinstance(raw, (set, frozenset, list, tuple)) else str(raw).split(",")
    out = set()
    for item in items:
        w = _plain_ascii_words(str(item).strip())
        if len(w) == 1:
            out.add(w[0])
    return out


def command_word_count_allowed(
    text: str, min_words=None, single_words=None, language: str | None = None
) -> tuple[bool, str]:
    """Shared min-word / single-word allowlist gate used by intake and wake engine.

    Exact whole-utterance match on normalized single tokens only (never substring).
    Noise phrases, MAX_COMMAND_WORDS and repetition filters in server.command_allowed
    still apply on top at intake and after final transcription.
    """
    mw = command_min_words(min_words)
    ss = single_word_command_set(single_words, language=language)
    words = WORD_RE.findall(text.lower())
    pwords = _plain_ascii_words(text)
    if len(words) >= mw:
        return True, "ok"
    if len(words) == 1 and len(pwords) == 1 and pwords[0] in ss:
        return True, "ok (allowlisted single-word command)"
    return False, "too few words"


def asr_initial_prompt(language: str = "pl", prompt: str | None = None) -> str:
    """Resolve ASR initial prompt: explicit arg -> env -> language default."""
    lang = language or os.environ.get("HERMES_SPEAKER_ASR_LANGUAGE") or "pl"
    return prompt or os.environ.get("HERMES_SPEAKER_ASR_PROMPT") or default_asr_prompt(lang)


def whisper_asr_kwargs(preset: str = "bridge", language: str = "pl", prompt: str | None = None) -> dict:
    """Shared window ASR kwargs builder (language-aware, override via HERMES_SPEAKER_ASR_PROMPT)."""
    lang = language or "pl"
    if preset in {"improved", "improved_prompt", "beam1_vad"}:
        kw = dict(
            language=lang,
            beam_size=5 if preset != "beam1_vad" else 1,
            vad_filter=True,
            condition_on_previous_text=False,
            no_speech_threshold=0.6,
            hallucination_silence_threshold=1.5,
        )
        if preset == "improved_prompt":
            kw["initial_prompt"] = asr_initial_prompt(lang, prompt)
        return kw
    return dict(language=lang, beam_size=1, vad_filter=False, condition_on_previous_text=False)


def whisper_last_word_cut_decision(
    *,
    now: float,
    has_command: bool,
    last_word_end_mono: float,
    last_window_end_mono: float,
    tail_speech_active: bool = False,
    tail_guard_ready: bool = True,
    vad_guard: bool = True,
    silence_s: float = 1.0,
    min_verified_tail_s: float | None = None,
    covered_until_mono: float | None = None,
) -> tuple[bool, str]:
    """Pure decision: should ARMED recording end based on Whisper's last word?

    Why both Whisper word end and a short tail guard:
      On GPU hosts a Whisper window can take longer than the silence threshold.
      During CONTINUOUS speech Whisper's last word ended near the snapshot time,
      so `now - last_word_end_mono` can exceed `silence_s` even while the user is
      still talking. Therefore wall time since `last_word_end_mono` alone cannot
      detect speech that continued during inference.

    Combination used here:
      - Whisper anchors the last recognized word end (`last_word_end_mono`, mapped
        to capture clock) and provides an accepted command candidate. Repeated
        windows re-reporting the same candidate do not reset the timer, and
        low-energy hallucinated words below `word_min_rms` are ignored.
      - With `vad_guard=True` and `tail_guard_ready=True`, `SpeechTailTracker`
        verifies that real captured microphone audio has been quiet for at least
        `silence_s` seconds after the last active speech frame.
      - Without VAD guard (or when the tail tracker lacks fresh mic frames),
        require `silence_s` of audio AFTER `last_word_end_mono` inside continuous
        verified coverage (`covered_until_mono - last_word_end_mono >= silence_s`).
        `covered_until_mono` is the end of continuous verified coverage containing
        `last_word_end_mono` — it NEVER jumps across unverified gaps between windows.
    """
    if not has_command or last_word_end_mono <= 0.0:
        return False, "no Whisper command words yet"
    quiet_for = now - last_word_end_mono
    if quiet_for < silence_s:
        return False, f"{quiet_for:.2f}s since last Whisper word (< {silence_s:g}s)"
    tail_guard_active = bool(vad_guard and tail_guard_ready)
    if tail_guard_active:
        need_tail = 0.0 if min_verified_tail_s is None else float(min_verified_tail_s)
        if tail_speech_active:
            return False, "speech still active in last silence window after Whisper word"
    else:
        need_tail = silence_s if min_verified_tail_s is None else float(min_verified_tail_s)
    win_end = float(covered_until_mono) if covered_until_mono is not None else float(last_window_end_mono)
    verified_tail = win_end - last_word_end_mono
    if verified_tail < need_tail - 1e-9:
        return False, f"last word at window edge (verified tail {verified_tail:.2f}s < {need_tail:.2f}s)"
    return True, f"Accepted command {quiet_for:.2f}s after Whisper last word (threshold {silence_s:g}s)"


class SpeechTailTracker:
    """Thread-safe 20 ms WebRTC VAD (optional) + adaptive-RMS frame tracker (CPU-only).

    Measures speech activity in recent real microphone audio using an adaptive
    loudness threshold `thr = max(min_rms, nf_ratio * clamp(p10, 80, 300))` so room
    noise floor and louder rooms are both tracked without losing quiet speech.
    Uses pure RMS fallback when `webrtcvad` is not installed.
    """

    FRAME_SAMPLES = 320  # 20 ms at 16 kHz S16

    def __init__(
        self,
        enabled: bool = True,
        min_rms: float = 180.0,
        mode: int = 3,
        nf_ratio: float = 1.6,
        hangover_s: float = 0.12,
    ):
        self.enabled = bool(enabled)
        self.min_rms = float(min_rms)
        self.nf_ratio = float(nf_ratio)
        self.hangover_s = float(hangover_s)
        self._lock = threading.Lock()
        self.vad = None
        if self.enabled:
            try:
                import webrtcvad

                self.vad = webrtcvad.Vad(mode)
            except Exception as exc:
                print(
                    f"SpeechTailTracker: webrtcvad unavailable ({exc}); RMS-only fallback",
                    flush=True,
                )
        self._frames: deque[tuple[float, float, bool]] = deque(maxlen=2500)  # ~50 s at 20 ms

    def feed(self, mono: np.ndarray, now: float | None = None) -> None:
        if not self.enabled or mono is None:
            return
        arr = np.asarray(mono, dtype="<i2").reshape(-1)
        n = len(arr) // self.FRAME_SAMPLES
        if n <= 0:
            return
        end_mono = time.monotonic() if now is None else float(now)
        total_used = n * self.FRAME_SAMPLES
        rows = []
        for k in range(n):
            f_end = end_mono - (total_used - (k + 1) * self.FRAME_SAMPLES) / 16000.0
            frame = arr[k * self.FRAME_SAMPLES:(k + 1) * self.FRAME_SAMPLES]
            rms = float(np.sqrt(np.mean(frame.astype(np.float64) ** 2)))
            is_speech = bool(self.vad.is_speech(frame.tobytes(), 16000)) if self.vad is not None else True
            rows.append((f_end, rms, is_speech))
        with self._lock:
            self._frames.extend(rows)

    def tail_speech(self, now: float, lookback_s: float) -> tuple[bool, bool, float, float]:
        """Return (speech_active, guard_ready, quiet_age_s, rms_threshold)."""
        if not self.enabled:
            return False, False, 99.0, self.min_rms
        lookback_s = max(0.2, float(lookback_s))
        with self._lock:
            recent = [f for f in self._frames if f[0] >= now - max(5.0, lookback_s + 2.0)]
            win_fresh = [
                f for f in self._frames
                if (now - min(lookback_s, 0.6)) - 1e-6 < f[0] <= now + 0.1
            ]
            hist = [r for (t, r, _) in self._frames if t >= now - 20.0]
        expected_fresh = int(round(min(lookback_s, 0.6) * 50))
        if len(win_fresh) < max(5, int(expected_fresh * 0.5)):
            # Mic stream not delivering fresh frames right now -> never cut blindly.
            return True, False, 0.0, self.min_rms
        if hist:
            p10 = float(np.percentile(np.array(hist, dtype=np.float64), 10))
            nf = min(300.0, max(80.0, p10))
        else:
            nf = 150.0
        thr = max(self.min_rms, self.nf_ratio * nf)
        last_act = 0.0
        for t, r, v in recent:
            if t <= now + 0.05 and v and r >= thr:
                last_act = max(last_act, t)
        quiet_age = (now - (last_act + self.hangover_s)) if last_act > 0.0 else 99.0
        active = quiet_age < lookback_s
        return active, True, max(0.0, quiet_age), thr

    def last_speech_end(self) -> float:
        with self._lock:
            if not self._frames:
                return 0.0
            return self._frames[-1][0]

    def last_speech_after(self, cutoff_mono: float) -> float:
        with self._lock:
            for t, r, v in reversed(self._frames):
                if t > cutoff_mono + 1e-6 and v and r >= self.min_rms:
                    return t
            return 0.0

    def reset(self) -> None:
        with self._lock:
            self._frames.clear()


class RealtimeWhisperWake:
    def __init__(
        self, whisper, events, notify, start_command,
        debug_path=None, raven=None, raven_end=None, session_seconds=600.0,
        end_of_speech_seconds=4.0, asr_preset=None, max_command_seconds=60.0,
        language=None, wake_words=None, asr_prompt=None,
        endpoint_mode=None, whisper_silence_seconds=None, endpoint_vad_guard=None,
        endpoint_vad_min_rms=None, endpoint_word_min_rms=None, endpoint_min_tail_seconds=None,
        endpoint_word_min_prob=None, endpoint_tail_margin_ms=None,
        barge_in_busy=None, barge_in_playing=None, barge_in_min_busy_seconds=None,
        max_busy_seconds=None, on_barge_in=None,
        min_command_words=None, single_word_commands=None, clock_fn=None,
        interior_wake_endpoint=None,
    ):
        self.clock_fn = clock_fn if clock_fn is not None else time.monotonic
        self.language = (
            language
            or os.environ.get("HERMES_SPEAKER_WAKE_LANGUAGE")
            or os.environ.get("HERMES_SPEAKER_LANGUAGE")
            or "pl"
        ).lower()
        if wake_words is None:
            env_words = os.environ.get("HERMES_SPEAKER_WAKE_WORDS", "").strip()
            wake_words = [w.strip() for w in env_words.split(",") if w.strip()] if env_words else None
        self.wake_pattern, self.leading_wake_re, self.trailing_wake_re = wake_regexes(
            self.language, wake_words
        )
        self.wake_words = WAKE_WORDS_PL if self.language.startswith("pl") else WAKE_WORDS_EN
        if wake_words:
            self.wake_words = frozenset(w.strip().lower() for w in wake_words if w and w.strip())
        self.wake_fillers = (
            {"hey", "hei", "hi"} if self.language.startswith("en") else {"tu", "to", "a", "no"}
        )
        self.asr_language = os.environ.get("HERMES_SPEAKER_ASR_LANGUAGE", self.language)
        self.asr_prompt_text = (
            asr_prompt
            or os.environ.get("HERMES_SPEAKER_ASR_PROMPT")
            or default_asr_prompt(self.language)
        )
        self.wake_prompt_hint = os.environ.get("HERMES_SPEAKER_WAKE_PROMPT_HINT", "Hermes")
        # KWS health tracking (pushed PCM feeds run inside the socket reader thread).
        self._kws_consecutive_errors = 0
        self.kws_max_consecutive_errors = 20
        self.kws_last_error = ""

        # Sliding windows during ARMED must stay fast (bridge preset by default);
        # HERMES_SPEAKER_ASR_PRESET applies to the final full command transcription.
        self.asr_preset = str(asr_preset or os.environ.get(
            "HERMES_SPEAKER_WAKE_ASR_PRESET", "bridge"
        )).strip()
        self.whisper = whisper
        self.events = events
        self.notify = notify
        self.start_command = start_command
        self.debug_path = debug_path
        self.raven = raven
        self.raven_end = raven_end
        self.raven_candidate = False
        self.endpoint_candidate = False
        self.barge_in_candidate = False
        self.armed_at = 0.0
        self.session_seconds = session_seconds
        self.session_active = False
        self.session_deadline = 0.0
        self.pending_command = ""
        self.pending_audio = b""
        self.pending_key = tuple()
        self.last_words_key = tuple()
        self.last_word_at = 0.0
        self.end_of_speech_seconds = end_of_speech_seconds
        self.max_command_seconds = float(os.environ.get("HERMES_SPEAKER_MAX_COMMAND_SECONDS", max_command_seconds))
        self.audio_cap_bytes = int(self.max_command_seconds * 32000)
        self.silence_rms_threshold = 100.0
        self.activity_rms_threshold = 300.0
        # Acoustic speech threshold (~-42.3 dBFS in int16): room tone sits near 70-130 RMS.
        self.speech_rms_threshold = float(os.environ.get("HERMES_SPEAKER_SPEECH_RMS", "250"))
        self.last_speech_at = self._now()

        # Endpoint mode: 'whisper_last_word' (default) cuts from Whisper's last word
        # end + verified silence; 'whisper_pure' drops VAD/RMS word gates; 'acoustic'
        # keeps the legacy RMS silence timeout.
        raw_mode = endpoint_mode if endpoint_mode is not None else os.environ.get(
            "HERMES_SPEAKER_ENDPOINT_MODE", "whisper_last_word"
        )
        raw_mode = str(raw_mode).strip().lower()
        if raw_mode in {"whisper_pure", "pure_whisper", "whisper_only"}:
            self.endpoint_mode = "whisper_pure"
        elif raw_mode in {"whisper_last_word", "last_word", "whisper"}:
            self.endpoint_mode = "whisper_last_word"
        elif raw_mode in {"acoustic", "rms", "silence_rms", "off", "0", "false"}:
            self.endpoint_mode = "acoustic"
        else:
            self.endpoint_mode = "whisper_last_word"
            print(f"Unknown HERMES_SPEAKER_ENDPOINT_MODE={raw_mode!r}; using whisper_last_word", flush=True)

        if self.endpoint_mode == "whisper_pure" and self.asr_preset != "bridge":
            print(
                f"WARNING: whisper_pure forces window asr_preset='bridge' (was {self.asr_preset!r}); "
                "window Whisper keeps temperature=0.0, beam_size=1 for overlap guarantees",
                flush=True,
            )
            self.asr_preset = "bridge"

        self.min_command_words = command_min_words(min_command_words)
        self.single_word_commands = single_word_command_set(single_word_commands, language=self.language)
        if whisper_silence_seconds is not None:
            ws = float(whisper_silence_seconds)
        else:
            ws = float(os.environ.get("HERMES_SPEAKER_ENDPOINT_SILENCE_MS", "1000")) / 1000.0
        self.whisper_silence_seconds = max(0.3, min(5.0, ws))
        if endpoint_vad_guard is not None:
            self.endpoint_vad_guard = bool(endpoint_vad_guard)
        else:
            self.endpoint_vad_guard = os.environ.get("HERMES_SPEAKER_ENDPOINT_VAD_GUARD", "1") != "0"
        self.endpoint_vad_min_rms = float(
            endpoint_vad_min_rms if endpoint_vad_min_rms is not None
            else os.environ.get("HERMES_SPEAKER_ENDPOINT_VAD_MIN_RMS", "180")
        )
        self.endpoint_word_min_rms = float(
            endpoint_word_min_rms if endpoint_word_min_rms is not None
            else os.environ.get("HERMES_SPEAKER_ENDPOINT_WORD_MIN_RMS", "350")
        )
        if endpoint_min_tail_seconds is not None:
            self.endpoint_min_tail_s = float(endpoint_min_tail_seconds)
        elif os.environ.get("HERMES_SPEAKER_ENDPOINT_MIN_TAIL_MS") is not None:
            self.endpoint_min_tail_s = float(os.environ["HERMES_SPEAKER_ENDPOINT_MIN_TAIL_MS"]) / 1000.0
        else:
            self.endpoint_min_tail_s = None  # auto: 0.0 with VAD guard, silence_s without VAD
        self.endpoint_word_min_prob = float(
            endpoint_word_min_prob if endpoint_word_min_prob is not None
            else os.environ.get("HERMES_SPEAKER_ENDPOINT_WORD_MIN_PROB", "0.45")
        )
        if endpoint_tail_margin_ms is not None:
            self.endpoint_tail_margin_s = float(endpoint_tail_margin_ms) / 1000.0
        else:
            self.endpoint_tail_margin_s = float(os.environ.get("HERMES_SPEAKER_ENDPOINT_TAIL_MARGIN_MS", "300")) / 1000.0
        if self.endpoint_mode == "whisper_pure":
            # Pure Whisper endpointing: no WebRTC VAD loop and no PCM RMS word gate.
            self.endpoint_vad_guard = False
            self.endpoint_word_min_rms = 0.0

        if interior_wake_endpoint is not None:
            self.interior_wake_endpoint = bool(interior_wake_endpoint)
        else:
            self.interior_wake_endpoint = os.environ.get("HERMES_SPEAKER_INTERIOR_WAKE_ENDPOINT", "1") != "0"

        self.barge_in_busy = (
            bool(barge_in_busy) if barge_in_busy is not None
            else os.environ.get("HERMES_SPEAKER_BARGE_IN_BUSY", "1") != "0"
        )
        self.barge_in_playing = (
            bool(barge_in_playing) if barge_in_playing is not None
            else os.environ.get("HERMES_SPEAKER_BARGE_IN_PLAYING", "0") == "1"
        )
        self.barge_in_min_busy_seconds = float(
            barge_in_min_busy_seconds if barge_in_min_busy_seconds is not None
            else os.environ.get("HERMES_SPEAKER_BARGE_IN_MIN_BUSY_SECONDS", "0.8")
        )
        self.max_busy_seconds = float(
            max_busy_seconds if max_busy_seconds is not None
            else os.environ.get("HERMES_SPEAKER_MAX_BUSY_SECONDS", "240")
        )
        self.on_barge_in = on_barge_in
        self.kws_listen_states = {"IDLE", "SESSION", "ARMED"}
        if self.barge_in_busy:
            self.kws_listen_states.add("BUSY")
        if self.barge_in_playing:
            self.kws_listen_states.add("PLAYING")

        self.last_word_end_mono = 0.0
        self.last_window_end_mono = 0.0
        self.audio_end_mono = 0.0
        self.audio_start_mono = 0.0
        # Continuous Whisper-verified capture-clock coverage intervals [start, end]
        # merged across touching/overlapping intervals or micro-gaps <= coverage_max_gap_s.
        # Results discarded by generation/state mismatch or failed transcribe() never enter here.
        self.coverage_intervals: list[list[float]] = []
        self.covered_until_mono = 0.0
        self.coverage_max_gap_s = max(
            0.0, min(0.2, float(os.environ.get("HERMES_SPEAKER_COVERAGE_MAX_GAP_MS", "50")) / 1000.0)
        )
        self._asr_durations: deque[float] = deque(maxlen=5)
        self._last_snap_mono = 0.0
        self.busy_entered_at = self._now()
        self.playing_entered_at = self._now()
        self.speech_tracker = SpeechTailTracker(
            enabled=self.endpoint_vad_guard and self.endpoint_mode == "whisper_last_word",
            min_rms=self.endpoint_vad_min_rms,
            hangover_s=float(os.environ.get("HERMES_SPEAKER_ENDPOINT_VAD_HANGOVER_MS", "120")) / 1000.0,
        )
        self.asr_busy = False
        self.asr_snap_at = 0.0
        self.asr_snap_bytes = 0
        self._last_window_words = []
        self._last_ep_dbg = 0.0
        self.lock = threading.Lock()
        self.audio = bytearray()
        self.new_audio = 0
        self.quiet_samples = 0
        self.generation = 0
        self.state = "IDLE"
        self.deadline = 0.0
        self.playback_pending = 0
        self.stop_event = threading.Event()
        # Control loop (deadlines, KWS wake/endpoint/barge-in, events) never blocks on Whisper.
        self.thread = threading.Thread(target=self.worker, daemon=True)
        self.asr_thread = threading.Thread(target=self.asr_worker, daemon=True)
        self.thread.start()
        self.asr_thread.start()

    def _now(self) -> float:
        return float(self.clock_fn())

    def close(self):
        self.stop_event.set()
        self.thread.join(timeout=2)
        self.asr_thread.join(timeout=2)

    @property
    def kws_healthy(self) -> bool:
        if self._kws_consecutive_errors >= self.kws_max_consecutive_errors:
            return False
        if self.raven is not None and not getattr(self.raven, "healthy", True):
            return False
        return True

    def _feed_kws(self, engine, pcm: bytes) -> list[str]:
        try:
            out = list(engine.feed(pcm) or [])
            self._kws_consecutive_errors = 0
            return out
        except Exception as exc:
            self._kws_consecutive_errors += 1
            self.kws_last_error = f"{type(exc).__name__}: {exc}"[:300]
            if self._kws_consecutive_errors <= 3 or self._kws_consecutive_errors % 50 == 0:
                print(
                    f"KWS feed error (#{self._kws_consecutive_errors}): {self.kws_last_error}",
                    flush=True,
                )
            return []

    def push(self, mono: np.ndarray):
        pcm = mono.tobytes()
        now = self._now()
        raven_matches = []
        endpoint_matches = []
        # KWS listens in IDLE/SESSION/ARMED, plus BUSY (and opt-in PLAYING) when
        # barge-in is enabled. PLAYING stays opt-in because L05G has no AEC.
        if self.raven is not None and self.state in self.kws_listen_states:
            raven_matches = self._feed_kws(self.raven, pcm)
        if (
            self.raven_end is not None
            and self.state in {"ARMED", "FOLLOWUP"}
            and now - self.armed_at >= 0.75
        ):
            endpoint_matches = self._feed_kws(self.raven_end, pcm)
        rms = float(np.sqrt(np.mean(mono.astype(np.float64) ** 2))) if len(mono) else 0.0
        with self.lock:
            if rms >= self.speech_rms_threshold:
                self.last_speech_at = now
            if rms < 700:
                self.quiet_samples = min(32000, self.quiet_samples + len(mono))
            else:
                self.quiet_samples = 0
            self.audio.extend(pcm)
            if len(self.audio) > self.audio_cap_bytes:
                del self.audio[:-self.audio_cap_bytes]
            self.audio_end_mono = now
            self.audio_start_mono = now - len(self.audio) / 32000.0
            self.new_audio += len(pcm)
            if raven_matches and self.state in {"IDLE", "SESSION"}:
                self.raven_candidate = True
            elif raven_matches and self.state == "ARMED" and now - self.armed_at >= 1.5:
                self.endpoint_candidate = True
            elif raven_matches and self.state == "BUSY" and self.barge_in_busy:
                # Keep candidate until handle_barge_in's min-age gate passes so a hit
                # arriving near CHIME2 end is deferred, never silently lost.
                self.barge_in_candidate = True
            elif (
                raven_matches and self.state == "PLAYING" and self.barge_in_playing
                and now - self.playing_entered_at >= 1.5
            ):
                self.barge_in_candidate = True
            if endpoint_matches and self.state in {"ARMED", "FOLLOWUP"}:
                self.endpoint_candidate = True
        if self.speech_tracker.enabled and self.endpoint_mode == "whisper_last_word":
            self.speech_tracker.feed(mono, now=now)
        if raven_matches:
            score = getattr(self.raven, "last_score", None)
            if not isinstance(score, (int, float)):
                score = getattr(self.raven, "last_prob", None)
            suffix = f" (score={score:.3f})" if isinstance(score, (int, float)) else ""
            print(f"KWS candidate [{self.state}]: {', '.join(raven_matches)}{suffix}", flush=True)
        if endpoint_matches:
            print(f"KWS endpoint candidate: {', '.join(endpoint_matches)}", flush=True)

    def _snapshot_locked(self, seconds: float) -> bytes:
        size = min(len(self.audio), int(16000 * 2 * seconds))
        size -= size % 2  # whole S16_LE samples even for fractional window seconds
        return bytes(self.audio[-size:]) if size >= 2 else b""

    def snapshot(self, seconds: float) -> bytes:
        with self.lock:
            return self._snapshot_locked(seconds)

    def clear(self):
        """Clear buffered audio and candidates; does not change `self.state`."""
        with self.lock:
            self.generation += 1
            self.audio.clear()
            self.audio_end_mono = 0.0
            self.audio_start_mono = 0.0
            self.new_audio = 0
            self.quiet_samples = 0
            self.raven_candidate = False
            self.endpoint_candidate = False
            self.barge_in_candidate = False
            self.last_word_end_mono = 0.0
            self.last_window_end_mono = 0.0
            self.coverage_intervals = []
            self.covered_until_mono = 0.0
            self._last_snap_mono = 0.0
            self.pending_command = ""
            self.pending_audio = b""
            self.pending_key = tuple()
            self.last_words_key = tuple()
            self.last_speech_at = self._now()
            self._last_window_words = []
        if self.speech_tracker.enabled:
            self.speech_tracker.reset()
        for kws in (self.raven, self.raven_end):
            if kws is None:
                continue
            flush = getattr(kws, "flush", None)
            if callable(flush):
                flush()
            else:
                reset = getattr(kws, "reset", None)
                if callable(reset):
                    reset()

    def _record_coverage_locked(self, start_mono: float, end_mono: float) -> None:
        """Merge a verified Whisper window [start, end] into continuous coverage intervals."""
        if end_mono < start_mono:
            start_mono, end_mono = end_mono, start_mono
        gap = self.coverage_max_gap_s
        ivs = list(self.coverage_intervals) + [[start_mono, end_mono]]
        ivs.sort(key=lambda iv: (iv[0], iv[1]))
        merged: list[list[float]] = []
        for s, e in ivs:
            if merged and s <= merged[-1][1] + gap:
                if e > merged[-1][1]:
                    merged[-1][1] = e
            else:
                merged.append([s, e])
        # Bound memory over long sessions without touching anything near last_word_end.
        floor_t = (self.last_word_end_mono - 120.0) if self.last_word_end_mono > 0.0 else 0.0
        self.coverage_intervals = [iv for iv in merged if iv[1] >= floor_t]

    def _covered_until_for_locked(self, anchor_mono: float) -> float:
        """End of continuous verified coverage starting at/containing `anchor_mono`.

        Never jumps across a preceding gap into a later window: an interval must
        contain `anchor_mono` (allowing tiny epsilon <= 0.05 s at the edges so a
        window ending right at word end, or starting immediately at word end, works),
        and subsequent intervals are followed only across gaps <= epsilon.
        """
        if anchor_mono <= 0.0:
            return 0.0
        eps = COVERAGE_ANCHOR_EPS_S
        cur_end = None
        for s, e in sorted(self.coverage_intervals, key=lambda iv: (iv[0], iv[1])):
            if cur_end is None:
                if e < anchor_mono - eps:
                    continue
                if s > anchor_mono + eps:
                    return anchor_mono
                cur_end = e
            else:
                if s <= cur_end + eps:
                    if e > cur_end:
                        cur_end = e
                else:
                    break
        if cur_end is None:
            return anchor_mono
        return max(anchor_mono, cur_end)

    def _recompute_covered_until_locked(self) -> None:
        self.covered_until_mono = (
            self._covered_until_for_locked(self.last_word_end_mono)
            if self.last_word_end_mono > 0.0 else 0.0
        )

    def process_events(self, now: float):
        while True:
            try:
                event, source = self.events.get_nowait()
            except queue.Empty:
                return
            if event == "START":
                if self.barge_in_candidate and self.barge_in_busy and self.state == "BUSY":
                    print("Ignored START superseded by pending BUSY barge-in", flush=True)
                    continue
                self.playback_pending += 1
                self.state = "PLAYING"
                self.playing_entered_at = now
                if self.session_active:
                    self.session_deadline = now + self.session_seconds
                self.clear()
            elif event == "DONE":
                if self.playback_pending <= 0:
                    print(f"Ignored stale/unsolicited DONE in state={self.state}", flush=True)
                    continue
                self.playback_pending = max(0, self.playback_pending - 1)
                if self.playback_pending == 0:
                    self.clear()
                    if self.session_active:
                        self.state = "SESSION"
                        self.session_deadline = now + self.session_seconds
                        self.notify("WHITE")
                        print(f"Voice session extended after {source}", flush=True)
                    else:
                        self.state = "FOLLOWUP"
                        self.deadline = now + 10.0
                        self.armed_at = now
                        self.notify("FOLLOWUP")
                        print(f"Follow-up window opened after {source}", flush=True)
            elif event == "ERROR":
                # Handles playback errors in PLAYING and intake-release drops when the
                # engine is BUSY (just-accepted command rejected/dropped) or ARMED.
                if self.state in {"PLAYING", "BUSY", "ARMED", "FOLLOWUP"}:
                    self.playback_pending = 0
                    self.clear()
                    if self.session_active:
                        self.state = "SESSION"
                        self.session_deadline = now + self.session_seconds
                        self.notify("WHITE")
                        print("Error/release returned engine to white SESSION", flush=True)
                    else:
                        self.session_active = False
                        self.state = "IDLE"
                        self.notify("IDLE")
                        print("Error/release returned engine to IDLE", flush=True)

    def transcribe(self, pcm: bytes) -> str:
        raw = np.frombuffer(pcm[: (len(pcm) // 2) * 2], dtype="<i2")
        self._last_window_words = []
        rms = float(np.sqrt(np.mean(raw.astype(np.float64) ** 2))) if len(raw) else 0.0
        if rms < self.silence_rms_threshold:
            return ""
        window_dur = len(pcm) / 32000.0
        samples = raw.astype(np.float32) / 32768.0
        if self.asr_preset in {"improved", "improved_prompt", "beam1_vad"}:
            kw = whisper_asr_kwargs(self.asr_preset, language=self.asr_language, prompt=self.asr_prompt_text)
            kw["word_timestamps"] = True
            segments, _ = self.whisper.transcribe(samples, **kw)
        else:
            bridge_kw = dict(
                language=self.asr_language,
                beam_size=1,
                vad_filter=False,
                condition_on_previous_text=False,
                initial_prompt=self.wake_prompt_hint,
                word_timestamps=True,
            )
            if self.endpoint_mode == "whisper_pure":
                # One greedy pass avoids the default temperature fallback ladder that
                # stalls noisy windows; hallucination_silence_threshold uses Whisper's
                # own word timestamps/probabilities (no extra model needed).
                bridge_kw.update(
                    temperature=0.0,
                    no_speech_threshold=0.6,
                    hallucination_silence_threshold=1.5,
                )
            segments, _ = self.whisper.transcribe(samples, **bridge_kw)
        segments = list(segments)
        wlist = []
        if self.endpoint_mode == "whisper_pure":
            texts = []
            for seg in segments:
                no_sp = float(getattr(seg, "no_speech_prob", 0.0) or 0.0)
                avg_lp = float(getattr(seg, "avg_logprob", -0.5) or -0.5)
                if no_sp > 0.6 and avg_lp < -1.0:
                    continue
                seg_words = list(getattr(seg, "words", None) or [])
                if seg_words:
                    sw = [
                        w for w in seg_words
                        if float(getattr(w, "probability", 1.0) if getattr(w, "probability", None) is not None else 1.0)
                        >= self.endpoint_word_min_prob
                    ]
                    parts = []
                    for w in sw:
                        wtxt = str(w.word)
                        wlist.append((wtxt, float(w.start), float(w.end)))
                        if wtxt.strip():
                            parts.append(wtxt.strip())
                    if parts:
                        texts.append(" ".join(parts))
                elif str(getattr(seg, "text", "")).strip() and no_sp <= 0.6:
                    s_start = float(getattr(seg, "start", 0.0) or 0.0)
                    s_end = float(getattr(seg, "end", window_dur) or window_dur)
                    wlist.append((str(seg.text).strip(), s_start, s_end))
                    texts.append(str(seg.text).strip())
            self._last_window_words = wlist
            return " ".join(texts).strip()
        for seg in segments:
            seg_words = list(getattr(seg, "words", None) or [])
            if seg_words:
                for w in seg_words:
                    wlist.append((str(w.word), float(w.start), float(w.end)))
            elif str(getattr(seg, "text", "")).strip():
                s_start = float(getattr(seg, "start", 0.0) or 0.0)
                s_end = float(getattr(seg, "end", window_dur) or window_dur)
                wlist.append((str(seg.text).strip(), s_start, s_end))
        self._last_window_words = wlist
        return "".join(str(getattr(segment, "text", "")) for segment in segments).strip()

    def handle_raven_wake(self) -> bool:
        now = self._now()
        with self.lock:
            if not self.raven_candidate or self.state not in {"IDLE", "SESSION"}:
                return False
            self.raven_candidate = False
            starting_command = self.state == "SESSION"
            if starting_command:
                self.state = "ARMED"
                self.deadline = now + 20.0
                self.armed_at = now
            else:
                self.session_active = True
                self.state = "SESSION"
                self.session_deadline = now + self.session_seconds
        self.clear()
        if starting_command:
            self.last_word_at = self._now()
            self.notify("CHIME1")
            print("KWS opened red command input", flush=True)
        else:
            self.notify("SESSION")
            print(f"KWS opened {self.session_seconds:g}-second white voice session", flush=True)
        return True

    def accept_pending_command(self, reason: str | None = None, trim_to_last_word: bool = False) -> bool:
        """Accept `pending_command` and hand FULL untrimmed command_audio to start_command.

        Lossless by default (`trim_to_last_word=False`): audio is captured from self.audio up
        to the acceptance moment (`now`), so speech spoken after the last Whisper snapshot —
        or in any transcription gap between windows — is NEVER discarded. Final full-utterance
        ASR in `speaker_audio_server.py` removes trailing silence downstream.

        `trim_to_last_word=True` is opt-in and may cut tail audio ONLY when the ENTIRE span
        `(last_word_end + margin, audio_end_mono]` is proven by continuous coverage intervals.
        """
        trim_info = None
        with self.lock:
            if not self.pending_command or self.state != "ARMED":
                return False
            command = self.pending_command
            command_audio = self._snapshot_locked(self.max_command_seconds)
            if trim_to_last_word and self.last_word_end_mono > 0 and self.audio_end_mono > 0:
                audio_len = len(self.audio)
                audio_dur = audio_len / 32000.0
                audio_start_mono = self.audio_end_mono - audio_dur
                target_end_mono = self.last_word_end_mono + self.endpoint_tail_margin_s
                verified_end = self._covered_until_for_locked(target_end_mono)
                fully_verified_tail = verified_end >= self.audio_end_mono - 1e-3
                keep_bytes = int((target_end_mono - audio_start_mono) * 32000.0)
                keep_bytes -= keep_bytes % 640  # whole 20 ms S16 frames
                dropped_s = (audio_len - keep_bytes) / 32000.0
                if fully_verified_tail and 32000 <= keep_bytes < audio_len and dropped_s > 0:
                    command_audio = bytes(self.audio[:keep_bytes])
                    trim_info = (audio_dur, keep_bytes / 32000.0, dropped_s)
            now = self._now()
            self.state = "BUSY"
            self.busy_entered_at = now
            self.session_deadline = now + self.session_seconds
        self.clear()
        self.notify("CHIME2")
        print(
            reason or f"Accepted command after {self.end_of_speech_seconds:g} seconds without a new word",
            flush=True,
        )
        if trim_info is not None:
            print(
                f"Verified-tail trim at last word + {self.endpoint_tail_margin_s:.2f}s: "
                f"kept {trim_info[1]:.2f}s of {trim_info[0]:.2f}s (dropped {trim_info[2]:.2f}s verified silence)",
                flush=True,
            )
        self.start_command(command, command_audio)
        return True

    def handle_raven_endpoint(self) -> bool:
        with self.lock:
            if not self.endpoint_candidate or self.state not in {"ARMED", "FOLLOWUP"}:
                return False
            self.endpoint_candidate = False
            pcm = self._snapshot_locked(self.max_command_seconds)
            fallback_command = self.pending_command
            self.state = "BUSY"
            self.busy_entered_at = self._now()
        if len(pcm) < 16000:
            with self.lock:
                if self.state == "BUSY":
                    self.state = "ARMED"
                    self.deadline = max(self.deadline, self._now() + 2.0)
            return False
        self.clear()
        if self.session_active:
            self.session_deadline = self._now() + self.session_seconds
        self.notify("CHIME2")
        print("Second wake word (KWS) cut command; transcribing full utterance", flush=True)
        self.start_command(fallback_command, pcm)
        return True

    def vad_guard_enabled(self) -> bool:
        return bool(self.endpoint_vad_guard and self.speech_tracker.enabled)

    def handle_barge_in(self) -> bool:
        """Wake word during BUSY (thinking) or opt-in PLAYING interrupts and opens ARMED."""
        now = self._now()
        with self.lock:
            if not self.barge_in_candidate:
                return False
            busy_ok = (
                self.state == "BUSY" and self.barge_in_busy
                and now - self.busy_entered_at >= self.barge_in_min_busy_seconds
            )
            playing_ok = (
                self.state == "PLAYING" and self.barge_in_playing
                and now - self.playing_entered_at >= 1.5
            )
            if not (busy_ok or playing_ok):
                if not (
                    self.state == "BUSY" and self.barge_in_busy
                    and now - self.busy_entered_at < self.barge_in_min_busy_seconds
                ):
                    self.barge_in_candidate = False
                return False
            old_state = self.state
            self.barge_in_candidate = False
            self.state = "ARMED"
            self.session_active = True
            self.session_deadline = now + self.session_seconds
            self.armed_at = now
            self.deadline = now + 20.0
            self.last_word_at = now
            self.playback_pending = 0
        self.clear()
        # Fast in-memory cancel callback (network /stop must be async in bridge).
        if self.on_barge_in is not None:
            try:
                self.on_barge_in()
            except Exception as exc:
                print(f"Barge-in callback failed: {type(exc).__name__}: {exc}", flush=True)
        self.notify("CHIME1")
        print(f"Barge-in wake word during {old_state}: interrupted current turn; red ARMED opened", flush=True)
        return True

    def worker(self):
        """Control loop: events, KWS wake/barge-in/endpoint and deadlines. Never runs Whisper."""
        while not self.stop_event.is_set():
            now = self._now()
            self.process_events(now)
            if self.handle_raven_wake():
                continue
            if self.handle_barge_in():
                continue
            if self.handle_raven_endpoint():
                continue
            if self.state == "BUSY" and self.max_busy_seconds > 0 and now - self.busy_entered_at >= self.max_busy_seconds:
                with self.lock:
                    if self.state != "BUSY":
                        continue
                    self.state = "SESSION" if self.session_active else "IDLE"
                    if self.session_active:
                        self.session_deadline = now + self.session_seconds
                    else:
                        self.session_active = False
                    target_state = self.state
                self.clear()
                self.notify("WHITE" if target_state == "SESSION" else "IDLE")
                print(f"BUSY watchdog fired after {self.max_busy_seconds:g}s without completion; state={target_state}", flush=True)
                continue
            if self.state == "ARMED" and self.endpoint_mode in {"whisper_last_word", "whisper_pure"}:
                hard_end = self.armed_at + self.max_command_seconds
                with self.lock:
                    pending_now = bool(self.pending_command)
                    last_word_end = self.last_word_end_mono
                    last_win_end = self.last_window_end_mono
                    covered_until = self.covered_until_mono
                tail_active, tail_ready, tail_quiet_age, tail_thr = (
                    self.speech_tracker.tail_speech(now, self.whisper_silence_seconds)
                    if self.vad_guard_enabled() else (False, False, 0.0, 0.0)
                )
                if pending_now:
                    recent_word = last_word_end > 0 and (now - last_word_end) < (self.whisper_silence_seconds + 5.0)
                    recent_vad = bool(self.vad_guard_enabled() and tail_active)
                    if recent_word or recent_vad:
                        self.deadline = min(hard_end, max(self.deadline, now + self.whisper_silence_seconds + 2.0))
                    if now - self._last_ep_dbg >= 2.0:
                        self._last_ep_dbg = now
                        print(
                            f"Endpoint status [ARMED]: since_word={now - last_word_end:.2f}s "
                            f"tail_speech={tail_active} quiet_age={tail_quiet_age:.2f}s thr={tail_thr:.0f} "
                            f"silence_threshold={self.whisper_silence_seconds:g}s",
                            flush=True,
                        )
                if now >= hard_end and pending_now:
                    if self.accept_pending_command(
                        f"Accepted command at {self.max_command_seconds:g}s ARMED maximum"
                    ):
                        continue
                if now >= hard_end:
                    self.clear()
                    if self.session_active and now < self.session_deadline:
                        self.state = "SESSION"
                        self.notify("WHITE")
                        print(f"ARMED {self.max_command_seconds:g}s maximum reached without command; white session remains active", flush=True)
                    else:
                        self.session_active = False
                        self.state = "IDLE"
                        self.notify("IDLE")
                        print(f"ARMED {self.max_command_seconds:g}s maximum reached without command; returning to IDLE", flush=True)
                    continue
                should_cut, reason = whisper_last_word_cut_decision(
                    now=now, has_command=pending_now,
                    last_word_end_mono=last_word_end, last_window_end_mono=last_win_end,
                    tail_speech_active=tail_active, tail_guard_ready=tail_ready,
                    vad_guard=self.vad_guard_enabled(), silence_s=self.whisper_silence_seconds,
                    min_verified_tail_s=self.endpoint_min_tail_s,
                    covered_until_mono=covered_until,
                )
                # Lossless handoff: full command_audio up to acceptance is always passed.
                if should_cut and self.accept_pending_command(reason, trim_to_last_word=False):
                    continue
            elif self.state == "ARMED" and self.session_active:
                hard_end = self.armed_at + self.max_command_seconds
                if self.pending_command:
                    self.deadline = min(
                        hard_end,
                        max(self.deadline, self.last_speech_at + self.end_of_speech_seconds),
                    )
                    speech_quiet = now - self.last_speech_at >= self.end_of_speech_seconds
                    asr_catching_up = self.asr_busy and self.asr_snap_at < self.last_speech_at - 0.25
                    if speech_quiet and not asr_catching_up:
                        if self.accept_pending_command(
                            f"Accepted command after {self.end_of_speech_seconds:g}s of acoustic silence"
                        ):
                            continue
                    if now >= hard_end:
                        if self.accept_pending_command(
                            f"Accepted command at {self.max_command_seconds:g}s ARMED maximum"
                        ):
                            continue
            if self.state == "SESSION" and now >= self.session_deadline:
                self.session_active = False
                self.state = "IDLE"
                self.clear()
                self.notify("IDLE")
                print("White voice session expired; audio discarded", flush=True)
            # Legacy ARMED deadline must NOT cut ARMED prematurely in Whisper endpoint
            # modes (those are governed by verified coverage + hard_end above).
            whisper_ep_armed = (
                self.state == "ARMED" and self.endpoint_mode in {"whisper_last_word", "whisper_pure"}
            )
            if self.state in {"ARMED", "FOLLOWUP"} and not whisper_ep_armed and now >= self.deadline:
                if self.state == "ARMED" and self.session_active and self.pending_command:
                    if self.accept_pending_command("Command accepted at ARMED deadline"):
                        continue
                if self.debug_path is not None:
                    timeout_audio = self.snapshot(10.0)
                    with wave.open(str(self.debug_path.with_name("last-armed-timeout.wav")), "wb") as wav:
                        wav.setnchannels(1)
                        wav.setsampwidth(2)
                        wav.setframerate(16000)
                        wav.writeframes(timeout_audio)
                self.clear()
                if self.session_active and now < self.session_deadline:
                    self.state = "SESSION"
                    self.notify("WHITE")
                    print("Command timed out; white session remains active", flush=True)
                else:
                    self.session_active = False
                    self.state = "IDLE"
                    self.notify("IDLE")
                    print("Voice interaction timed out; audio discarded", flush=True)
            self.stop_event.wait(0.05)

    def _clean(self, text: str) -> str:
        return _clean_with_res(text, self.leading_wake_re, self.trailing_wake_re)

    def _words(self, text: str) -> list[str]:
        return WORD_RE.findall(text.lower())

    def _session_endpoint_slice_locked(self, text: str, pcm: bytes):
        """Find an interior/second wake word inside ARMED and cut audio right after it.

        Generalized to self.wake_pattern / self.wake_words / self.asr_language so
        English "hey hermes" and custom wake words work alongside Polish forms.
        Returns (fallback_text, pcm_slice, pos_sec) or None. Must hold self.lock.
        """
        if not self.interior_wake_endpoint:
            return None
        matches = list(self.wake_pattern.finditer(text))
        ep_match = None
        for m in matches:
            before = text[:m.start()].strip(" \t,.?!;:")
            if before:
                ep_match = m
                break
        if ep_match is None or len(pcm) < 32000:
            return None
        window_dur = len(pcm) / 32000.0  # S16_LE 16 kHz mono = 32000 bytes/s
        m_end_sec = (ep_match.end() / max(1, len(text))) * window_dur
        m_start_sec = (ep_match.start() / max(1, len(text))) * window_dur
        # Align with word timestamps by closest relative wake-word position.
        wl = self._last_window_words
        rel_pos = ep_match.start() / max(1, len(text))
        cand_w = []
        for idx, w in enumerate(wl):
            toks = re.findall(rf"[{LETTER_CLASS_RE}]+", str(w[0]).lower())
            is_wake_tok = any(t in self.wake_words for t in toks)
            if is_wake_tok and 0.0 <= float(w[1]) <= float(w[2]) <= window_dur + 0.25:
                cand_w.append((abs((idx + 0.5) / max(1, len(wl)) - rel_pos), float(w[1]), float(w[2])))
        if cand_w:
            _, ws, we = min(cand_w, key=lambda t: t[0])
            m_start_sec, m_end_sec = max(0.0, ws), max(0.0, we)
        # Round to whole 20 ms frames (640 bytes = 320 samples S16) so PCM stays aligned.
        bytes_after_cut = int(max(0.0, (window_dur - min(window_dur, m_end_sec + 0.12)) * 32000.0) // 640.0) * 640
        snap_end = min(len(self.audio), int(self.asr_snap_bytes) // 640 * 640)
        ring_end_byte = max(0, min(snap_end, snap_end - int(bytes_after_cut)))
        audio_pos_sec = ring_end_byte / 32000.0
        if audio_pos_sec < 1.2:
            return None
        s0 = max(0, int(max(0.0, m_start_sec - 0.05) * 32000))
        s1 = min(len(pcm), max(s0 + 640, int(min(window_dur, m_end_sec + 0.08) * 32000)))
        seg_pcm = pcm[s0:s1]
        if seg_pcm:
            vals = np.frombuffer(seg_pcm[:len(seg_pcm) // 2 * 2], dtype="<i2").astype(np.float64)
            local_rms = float(np.sqrt(np.mean(vals * vals))) if len(vals) else 0.0
            if local_rms < 200.0:
                return None
        before_txt = self._clean(text[:ep_match.start()])
        cand_texts = [t for t in (before_txt, self.pending_command) if t]
        cand_words = {t: self._words(t) for t in cand_texts}
        fallback = max(cand_texts, key=lambda t: len(cand_words[t])) if cand_texts else ""
        if len(cand_words.get(fallback, [])) < 1:
            return None
        command_audio = bytes(self.audio[:ring_end_byte])
        return fallback, command_audio, audio_pos_sec

    def asr_worker(self):
        """Sliding-window Whisper worker; drops results from superseded state generations."""
        while not self.stop_event.is_set():
            snap_mono = 0.0
            with self.lock:
                state_at_snap = self.state
                gen = self.generation
                if state_at_snap in {"PLAYING", "BUSY"} or (
                    state_at_snap in {"IDLE", "SESSION"} and self.raven is not None
                ):
                    pcm = b""
                    candidate = False
                else:
                    candidate = self.raven_candidate
                    enough = candidate or self.new_audio >= 32000
                    now_snap = self._now()
                    seconds = 2.5 if state_at_snap in {"IDLE", "SESSION"} else 4.0
                    if state_at_snap == "ARMED" and self.endpoint_mode in {"whisper_last_word", "whisper_pure"}:
                        # Overlap-aware window sizing: window spans at least measured
                        # inference latency + silence_s (and snapshot cadence + silence_s)
                        # so consecutive windows overlap instead of leaving holes.
                        measured = max(self._asr_durations) if self._asr_durations else 2.0
                        cadence = (now_snap - self._last_snap_mono) if self._last_snap_mono > 0.0 else 0.0
                        need_span = max(0.0, measured, cadence)
                        desired = max(4.0, need_span + self.whisper_silence_seconds + 0.2)
                        cap_s = max(0.5, min(self.max_command_seconds, self.audio_cap_bytes / 32000.0))
                        seconds = min(cap_s, desired)
                    if enough:
                        pcm = self._snapshot_locked(seconds)
                        self.asr_snap_bytes = len(self.audio)
                        self.new_audio = 0
                        self.asr_busy = True
                        snap_mono = now_snap
                        self.asr_snap_at = snap_mono
                        self._last_snap_mono = snap_mono
                    else:
                        pcm = b""
            minimum = 16000 if candidate else 32000
            if len(pcm) < minimum:
                self.stop_event.wait(0.1)
                continue
            if candidate and state_at_snap == "IDLE":
                print("KWS candidate triggered Whisper confirmation", flush=True)
            started = self._now()
            if self.debug_path is not None:
                with wave.open(str(self.debug_path), "wb") as wav:
                    wav.setnchannels(1)
                    wav.setsampwidth(2)
                    wav.setframerate(16000)
                    wav.writeframes(pcm)
            try:
                text = self.transcribe(pcm)
            except Exception as exc:
                failed_elapsed = self._now() - started
                with self.lock:
                    self.asr_busy = False
                    self._asr_durations.append(failed_elapsed)
                print(f"Realtime Whisper failed: {type(exc).__name__}: {exc}", flush=True)
                # Failed windows verify NOTHING: do not record coverage for them.
                self.stop_event.wait(1)
                continue
            if self.stop_event.is_set():
                return
            elapsed = self._now() - started
            with self.lock:
                self.asr_busy = False
                self._asr_durations.append(elapsed)
                if gen != self.generation or self.state != state_at_snap or self.state in {"PLAYING", "BUSY"}:
                    print(
                        f"Discarded stale Whisper window ({elapsed:.2f}s) after state change",
                        flush=True,
                    )
                    continue
                state_now = self.state
                if snap_mono > 0:
                    # Capture-clock coverage [win_start_capture, snap_mono]: anchored to
                    # snapshot capture end and actual window duration. Even an <empty>
                    # window verifies absence of speech across that interval.
                    win_start_capture = snap_mono - len(pcm) / 32000.0
                    self._record_coverage_locked(win_start_capture, snap_mono)
                    if state_now == "ARMED":
                        self.last_window_end_mono = max(self.last_window_end_mono, snap_mono)
                    self._recompute_covered_until_locked()
                if not text:
                    if self.debug_path is not None:
                        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
                        rms = float(np.sqrt(np.mean(samples * samples))) if len(samples) else 0.0
                        print(
                            f"Realtime Whisper [{state_now}, {len(pcm) / 32000:.2f}s, "
                            f"{elapsed:.2f}s, RMS {rms:.0f}]: <empty>",
                            flush=True,
                        )
                    continue
                print(
                    f"Realtime Whisper [{state_now}, {len(pcm) / 32000:.2f}s, {elapsed:.2f}s]: {text}",
                    flush=True,
                )
                words = self._words(text)
                if state_now == "IDLE":
                    short_wake = bool(words) and words[-1] in self.wake_words and (
                        len(words) == 1 or (
                            len(words) == 2 and words[0] in self.wake_fillers
                        )
                    )
                    if short_wake:
                        self.state = "ARMED"
                        self.deadline = self._now() + 20.0
                        self.armed_at = self._now()
                        do_legacy_wake = True
                    else:
                        do_legacy_wake = False
                else:
                    do_legacy_wake = False

                start_job = None
                endpoint_job = None
                if do_legacy_wake:
                    pass
                elif state_now in {"ARMED", "FOLLOWUP"}:
                    if state_now == "ARMED":
                        ep = self._session_endpoint_slice_locked(text, pcm)
                        if ep is not None:
                            fallback_text, cut_audio, cut_pos = ep
                            self.state = "BUSY"
                            self.busy_entered_at = self._now()
                            if self.session_active:
                                self.session_deadline = self._now() + self.session_seconds
                            endpoint_job = (fallback_text, cut_audio, cut_pos)
                    if endpoint_job is not None:
                        command, explicit_end = "", False
                    elif state_now == "ARMED":
                        command = self._clean(text)
                        explicit_end = False
                    else:
                        extracted = _extract_with_pattern(text, self.wake_pattern)
                        if extracted is None:
                            command, explicit_end = "", False
                        else:
                            command, explicit_end = extracted
                    words_ok, word_reason = (
                        command_word_count_allowed(
                            command,
                            min_words=self.min_command_words,
                            single_words=self.single_word_commands,
                            language=self.language,
                        )
                        if command else (False, "empty command")
                    )
                    best_capture_end = None
                    best_winfo = ("", 0.0, None)
                    if command and state_now == "ARMED" and words_ok:
                        # Capture-clock position of last spoken word in this window,
                        # anchored to snapshot time minus remaining window duration.
                        window_dur = len(pcm) / 32000.0
                        wlist = self._last_window_words or []
                        for wtxt, ws, we in reversed(wlist):
                            if we <= 0 or ws < -0.05 or we > window_dur + 1.0:
                                continue
                            we_c = min(max(0.0, float(we)), window_dur)
                            ws_c = min(max(0.0, float(ws)), we_c)
                            if self.endpoint_word_min_rms > 0:
                                seg_b0 = int(max(0.0, ws_c - 0.05) * 32000) // 2 * 2
                                seg_b1 = int(min(window_dur, max(ws_c + 0.1, we_c + 0.05)) * 32000) // 2 * 2
                                seg_pcm = pcm[seg_b0:seg_b1]
                                vals = (
                                    np.frombuffer(seg_pcm[: (len(seg_pcm) // 2) * 2], dtype="<i2").astype(np.float64)
                                    if len(seg_pcm) >= 2 else np.empty(0, dtype=np.float64)
                                )
                                word_rms = float(np.sqrt(np.mean(vals * vals))) if len(vals) else 0.0
                                if word_rms < self.endpoint_word_min_rms:
                                    continue
                            else:
                                word_rms = None
                            cand = snap_mono - (window_dur - we_c)
                            if best_capture_end is None or cand > best_capture_end:
                                best_capture_end = cand
                                best_winfo = (wtxt, float(we), word_rms)
                    candidate_accepted = False
                    if command:
                        if not words_ok:
                            # Same word-count / single-word gate as command_allowed intake;
                            # rejected candidates move neither pending_command nor last_word_end_mono.
                            print(f"Ignored command candidate ({word_reason}): {command[:60]!r}", flush=True)
                        elif not explicit_end and self.session_active:
                            key = tuple(self._words(command))
                            if key != self.pending_key:
                                recent_rms = 1e9
                                if self.pending_key and self.endpoint_mode != "whisper_pure":
                                    recent = np.frombuffer(pcm[-32000:], dtype="<i2").astype(np.float64)
                                    recent_rms = float(np.sqrt(np.mean(recent * recent))) if len(recent) else 0.0
                                if self.pending_key and self.endpoint_mode != "whisper_pure" and recent_rms < self.activity_rms_threshold:
                                    print("Ignored post-speech session command candidate", flush=True)
                                else:
                                    self.pending_command = command
                                    self.pending_audio = self._snapshot_locked(self.max_command_seconds)
                                    self.pending_key = key
                                    self.last_words_key = key
                                    self.last_word_at = self._now()
                                    candidate_accepted = True
                                    print("Command candidate updated; waiting for last word", flush=True)
                            else:
                                # Overlapping window re-confirmed the existing pending candidate.
                                candidate_accepted = True
                        elif not explicit_end and state_now == "ARMED" and self.endpoint_mode in {"whisper_last_word", "whisper_pure"}:
                            # Non-session ARMED with Whisper endpoint modes: close on
                            # Whisper last word via worker() instead of quiet_samples.
                            self.pending_command = command
                            self.pending_audio = self._snapshot_locked(self.max_command_seconds)
                            self.pending_key = tuple(self._words(command))
                            candidate_accepted = True
                        else:
                            quiet_ok = True
                            if not explicit_end and not self.session_active:
                                quiet_ok = self.quiet_samples >= 9600
                            if quiet_ok:
                                if explicit_end:
                                    print("Second wake word accepted as explicit end of question", flush=True)
                                command_audio = self._snapshot_locked(self.max_command_seconds)
                                if self.session_active:
                                    self.session_deadline = self._now() + self.session_seconds
                                self.state = "BUSY"
                                self.busy_entered_at = self._now()
                                start_job = (command, command_audio)
                                candidate_accepted = True
                    if best_capture_end is not None and candidate_accepted:
                        # last_word_end_mono advances ONLY together with an accepted candidate.
                        advanced = best_capture_end > self.last_word_end_mono + 0.05
                        self.last_word_end_mono = max(self.last_word_end_mono, best_capture_end)
                        self._recompute_covered_until_locked()
                        if advanced and self.endpoint_mode in {"whisper_last_word", "whisper_pure"}:
                            age = max(0.0, self._now() - self.last_word_end_mono)
                            rms_part = f" rms={best_winfo[2]:.0f}" if best_winfo[2] is not None else ""
                            print(
                                f"Whisper last-word end advanced ('{best_winfo[0]}'{rms_part}); "
                                f"capture age {age:.2f}s (silence threshold {self.whisper_silence_seconds:g}s)",
                                flush=True,
                            )
            # lock released
            if do_legacy_wake:
                self.clear()
                self.notify("CHIME1")
                print("First wake word accepted by realtime Whisper", flush=True)
            elif endpoint_job is not None:
                fb, cut_audio, cut_pos = endpoint_job
                self.clear()
                self.notify("CHIME2")
                print(
                    f"Endpoint wake word closed recording (Whisper text at {cut_pos:.2f}s of ARMED audio)",
                    flush=True,
                )
                self.start_command(fb, cut_audio)
            elif start_job is not None:
                self.clear()
                self.notify("CHIME2")
                print("Confirmed voice command accepted by realtime Whisper", flush=True)
                self.start_command(*start_job)
