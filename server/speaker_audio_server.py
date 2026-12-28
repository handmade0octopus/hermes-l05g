#!/usr/bin/env python3
"""Hermes L05G audio bridge: wake word, Whisper ASR, Hermes Agent LLM, pluggable TTS.

Runs on a host with Python (GPU recommended for ASR/KWS, CPU supported). Connects
to the L05G speaker:
  - server listens on HTTP :8765 (healthz, results, say, query, volume proxy)
  - server listens on TCP :8766 for speaker microphone PCM stream (token-gated)
  - server connects to speaker TCP :8767 for notifications / control commands
  - speaker connects to server TCP :8768 for playback-done / error callbacks
    (source-IP checked and token-gated)

Voice commands flow through ONE bounded `COMMAND_QUEUE` (maxsize
`HERMES_SPEAKER_QUEUE_MAXSIZE`, default 1) with a single consumer worker, so at
most one LLM turn runs at a time. A wake-word barge-in during BUSY (enabled by
default; PLAYING barge-in is opt-in because L05G has no AEC) cancels the current
gateway `/v1/runs` run asynchronously via `/stop` and drops queued voice items
while keeping HTTP query items.

Gateway transport (`HERMES_SPEAKER_GATEWAY_TRANSPORT`, default `"runs"`):
  - `"runs"`: `POST /v1/runs` with `if_busy="interrupt"` on a dedicated API-owned
    session, polled via `GET /v1/runs/{run_id}`, stopped via `POST .../stop` on
    cancel/timeout. Falls back to chat transport only on HTTP 405.
  - `"chat"`: `POST /api/sessions/{sid}/chat`.

Safety default — NO silent CLI fallback on gateway failure:
  `ask_hermes` uses the gateway when `HERMES_SPEAKER_USE_GATEWAY` is `"1"` (default).
  If the gateway fails, it raises `RuntimeError` so the voice error chime plays,
  rather than spawning `hermes chat -c` CLI sessions that can conflict (HTTP 409)
  or talk to the wrong session. The CLI (`hermes chat -c`) is used ONLY when
  `HERMES_SPEAKER_USE_GATEWAY=0` or explicitly opted in with
  `HERMES_SPEAKER_ALLOW_CLI_FALLBACK=1`.

Volume API proxy on bridge HTTP (Bearer-protected with bridge `TOKEN`):
  - `GET /api/volumes` and `POST /api/volume` forward to `HERMES_MUSIC_HTTP_BASE`
    (default `http://127.0.0.1:8795`) with bridge `TOKEN`, timeout 4 s.
  - Music HTTP status and JSON body pass through. On connection failure (music
    service down/unreachable), both return HTTP 503 JSON
    `{"ok": false, "error": "music service unavailable"}`.

All network addresses, ports, paths and language defaults are configurable via
environment variables. Heavy models, token files and directories load/create only
in `init_runtime()`/`main()` (or on demand in state writes), never at import time.
"""

from __future__ import annotations

from collections import Counter
import inspect
import io
import json
import os
from pathlib import Path
import queue
import re
import socket
import subprocess
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np

from auto_volume import AutoVolumeEstimator
from bridge_config import (
    default_agent_instruction,
    default_asr_prompt,
    default_voice,
    hermes_cli_path,
    hermes_home,
    read_or_create_token,
    state_dir,
)
from realtime_whisper_wake import (
    RealtimeWhisperWake,
    clean_command_text,
    command_word_count_allowed,
)


LANGUAGE = (
    os.environ.get("HERMES_SPEAKER_WAKE_LANGUAGE")
    or os.environ.get("HERMES_SPEAKER_LANGUAGE")
    or "pl"
).lower()
ASR_LANGUAGE = os.environ.get("HERMES_SPEAKER_ASR_LANGUAGE", LANGUAGE)
TTS_LANG = os.environ.get("HERMES_SPEAKER_TTS_LANG", LANGUAGE)

SPEAKER_IP = os.environ.get("HERMES_SPEAKER_IP", "").strip()
SERVER_IP = os.environ.get("HERMES_SPEAKER_BIND", "0.0.0.0").strip()
HTTP_PORT = int(os.environ.get("HERMES_SPEAKER_HTTP_PORT", "8765"))
PCM_PORT = int(os.environ.get("HERMES_SPEAKER_PCM_PORT", "8766"))
NOTIFY_PORT = int(os.environ.get("HERMES_SPEAKER_NOTIFY_PORT", "8767"))
EVENT_PORT = int(os.environ.get("HERMES_SPEAKER_EVENT_PORT", "8768"))

# Pure path computation only — no mkdir, no file reads at import time.
CACHE = state_dir()
RESULTS = CACHE / "results"
SESSION = os.environ.get("HERMES_SPEAKER_SESSION", "hermes-speaker")
VOICE = os.environ.get("HERMES_SPEAKER_VOICE", default_voice(TTS_LANG))
GATEWAY_URL = os.environ.get("HERMES_SPEAKER_GATEWAY_URL", "http://127.0.0.1:8642").rstrip("/")
GW_SESSION_TITLE = os.environ.get("HERMES_SPEAKER_GATEWAY_SESSION", "hermes-speaker-api")
SESSION_STATE_FILE = None  # None -> derived dynamically from state_dir()

TOKEN = ""

HERMES_LOCK = threading.Lock()
TTS_LOCK = threading.Lock()
EVENTS = queue.Queue()
AUTO_VOLUME_QUEUE = queue.Queue(maxsize=1)
WAKE_CONN_LOCK = threading.Lock()
WAKE_GENERATION = 0

AUTO_VOLUME_REMOTE = os.environ.get("HERMES_AUTO_VOLUME_REMOTE", "0") == "1"
AUTO_VOLUME = AutoVolumeEstimator(
    minimum_volume=int(os.environ.get("HERMES_AUTO_VOLUME_MIN", "40")),
    maximum_volume=int(os.environ.get("HERMES_AUTO_VOLUME_MAX", "80")),
    floor_db=float(os.environ.get("HERMES_AUTO_VOLUME_FLOOR_DB", "-52")),
    ceil_db=float(os.environ.get("HERMES_AUTO_VOLUME_CEIL_DB", "-25")),
    update_interval=float(os.environ.get("HERMES_AUTO_VOLUME_INTERVAL", "2.5")),
    minimum_settle_seconds=float(os.environ.get("HERMES_AUTO_VOLUME_SETTLE_SECONDS", "4.0")),
)

WAKE_ENGINE = None
WAKE_KWS = None
LIVE_WHISPER = None
WHISPER = None
TTS = None
_TTS_BACKEND = None

LIVE_MODEL = os.environ.get("HERMES_SPEAKER_LIVE_MODEL", "large-v3-turbo")
LIVE_DEVICE = os.environ.get("HERMES_SPEAKER_LIVE_DEVICE", "cuda")
LIVE_COMPUTE = os.environ.get("HERMES_SPEAKER_LIVE_COMPUTE", "int8")

# Turn fencing, cancellation and single command queue state.
TURN_LOCK = threading.RLock()
VOICE_EPOCH = 0
ACTIVE_RUN_REF: dict[str, str | None] = {"run_id": None}
CURRENT_EXEC: dict[str, dict | None] = {"item": None}
COMMAND_META_LOCK = threading.Lock()
RECENT_ACCEPTED: dict[str, float] = {}
SESSION_STATE_LOCK = threading.RLock()
DEDUP_SECONDS = 60.0
MAX_COMMAND_WORDS = 30
COMMAND_QUEUE_MAXSIZE = max(1, int(os.environ.get("HERMES_SPEAKER_QUEUE_MAXSIZE", "1")))
COMMAND_QUEUE: queue.Queue = queue.Queue(maxsize=COMMAND_QUEUE_MAXSIZE)
TERMINAL_RUN_STATUSES = {"completed", "failed", "cancelled", "interrupted"}

# ASCII-normalized Whisper stock hallucination phrases (exact whole-utterance
# match after normalization) plus unambiguous prefix markers.
NOISE_PHRASES = {
    "thank you",
    "thank you very much",
    "thanks",
    "thanks a lot",
    "thanks for watching",
    "thank you for watching",
    "please subscribe",
    "please subscribe to my channel",
    "like and subscribe",
    "subscribe",
    "bye",
    "bye bye",
    "goodbye",
    "good night",
    "see you",
    "see you later",
    "subtitles",
    "captions",
}
NOISE_PREFIXES = (
    "subtitles by",
    "captions by",
    "transcribed by",
    "translated by",
    "thanks for watching",
    "thank you for watching",
)

_WORKER_THREADS_LOCK = threading.Lock()
_WORKER_THREADS: list[tuple[threading.Thread, threading.Event]] = []


class CommandBusy(Exception):
    """Command rejected by intake filter, deduplication, or queue backpressure."""


class CommandCancelled(Exception):
    """Turn superseded by barge-in or newer command; never emit stale TTS."""


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return float(default)
    try:
        return float(raw)
    except ValueError:
        return float(default)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return int(default)
    try:
        return int(raw)
    except ValueError:
        return int(default)


def _dedup_seconds() -> float:
    return max(0.0, _env_float("HERMES_SPEAKER_DEDUP_SECONDS", DEDUP_SECONDS))


def _max_command_words() -> int:
    return max(1, _env_int("HERMES_SPEAKER_MAX_COMMAND_WORDS", MAX_COMMAND_WORDS))


def _session_max_age_seconds() -> float:
    return max(0.0, _env_float("HERMES_SPEAKER_SESSION_MAX_AGE_SECONDS", 86400.0))


def _llm_timeout_seconds() -> float:
    return _env_float("HERMES_SPEAKER_LLM_TIMEOUT", 120.0)


def say_script_path() -> Path:
    return Path(__file__).resolve().parent / "say.py"


def local_bridge_url() -> str:
    custom = os.environ.get("HERMES_SPEAKER_BRIDGE_URL", "").strip()
    return custom if custom else f"http://127.0.0.1:{HTTP_PORT}"


def notify_speaker(command: str, attempts: int = 8, quiet: bool = False) -> bool:
    if not SPEAKER_IP or not TOKEN:
        if not quiet:
            print("Speaker notify skipped: HERMES_SPEAKER_IP or token not configured", flush=True)
        return False
    payload = f"{TOKEN} {command}\n".encode("utf-8")
    for attempt in range(attempts):
        try:
            with socket.create_connection((SPEAKER_IP, NOTIFY_PORT), timeout=5) as conn:
                conn.sendall(payload)
            return True
        except OSError:
            if attempt + 1 < attempts:
                time.sleep(0.25)
    if not quiet:
        print(f"Speaker notification failed: {command.split()[0]}", flush=True)
    return False


def queue_auto_volume(target: int):
    try:
        AUTO_VOLUME_QUEUE.put_nowait(target)
    except queue.Full:
        try:
            AUTO_VOLUME_QUEUE.get_nowait()
            AUTO_VOLUME_QUEUE.task_done()
        except queue.Empty:
            pass
        try:
            AUTO_VOLUME_QUEUE.put_nowait(target)
        except queue.Full:
            pass


def auto_volume_worker(stop_event: threading.Event | None = None):
    while True:
        if stop_event is not None and stop_event.is_set():
            return
        try:
            target = AUTO_VOLUME_QUEUE.get(timeout=0.5)
        except queue.Empty:
            continue
        try:
            if not notify_speaker(f"VOLUME {target}", attempts=3, quiet=True):
                print(f"AUTO volume notify failed: target={target}", flush=True)
        finally:
            AUTO_VOLUME_QUEUE.task_done()


def whisper_asr_kwargs(preset: str | None = None, language: str | None = None, prompt: str | None = None) -> dict:
    preset = preset or os.environ.get("HERMES_SPEAKER_ASR_PRESET", "bridge")
    lang = language or ASR_LANGUAGE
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
            kw["initial_prompt"] = prompt or os.environ.get("HERMES_SPEAKER_ASR_PROMPT") or default_asr_prompt(lang)
        return kw
    return dict(language=lang, beam_size=1, vad_filter=False, condition_on_previous_text=False)


def decode_wav_float32_mono(path: str, target_sr: int = 16000) -> np.ndarray:
    """Decode a PCM WAV to 16 kHz mono float32 numpy samples using stdlib wave.

    Bypasses faster-whisper's PyAV `decode_audio(path)` path entirely and never
    averages non-phase-aligned L05G PDM stereo channels (selects one channel).
    """
    with wave.open(path, "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        framerate = wf.getframerate()
        nframes = wf.getnframes()
        raw = wf.readframes(nframes)
    if channels < 1 or nframes == 0 or not raw:
        return np.empty(0, dtype=np.float32)
    if sampwidth == 2:
        data = np.frombuffer(raw[: (len(raw) // 2) * 2], dtype="<i2").astype(np.float32) / 32768.0
    elif sampwidth == 4:
        data = np.frombuffer(raw[: (len(raw) // 4) * 4], dtype="<i4").astype(np.float64) / 2147483648.0
        data = data.astype(np.float32)
    elif sampwidth == 1:
        data = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    else:
        raise ValueError(f"Unsupported WAV sample width {sampwidth} bytes (expected 8/16/32-bit PCM)")
    if channels > 1:
        usable = (len(data) // channels) * channels
        framed = data[:usable].reshape(-1, channels)
        sel = int(os.environ.get("HERMES_MIC_CHANNEL", "0"))
        if sel < 0 or sel >= channels:
            sel = 0
        data = framed[:, sel].copy()
    if framerate != target_sr and len(data) > 1:
        duration = len(data) / float(framerate)
        new_n = max(1, int(round(duration * target_sr)))
        old_t = np.arange(len(data), dtype=np.float64) / float(framerate)
        new_t = np.linspace(0.0, max(0.0, duration - 1.0 / framerate), num=new_n, dtype=np.float64)
        data = np.interp(new_t, old_t, data).astype(np.float32)
    return np.ascontiguousarray(data, dtype=np.float32)


def transcribe(path: str) -> str:
    samples = decode_wav_float32_mono(path)
    if len(samples) == 0:
        return ""
    kw = whisper_asr_kwargs(os.environ.get("HERMES_SPEAKER_ASR_PRESET", "bridge"))
    # Always pass float32 numpy samples (16 kHz mono) — never a file path string (PyAV).
    segments, _ = WHISPER.transcribe(samples, **kw)
    return "".join(str(getattr(segment, "text", "")) for segment in segments).strip()


def transcribe_command_audio(pcm: bytes) -> str:
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / "last-command.wav"
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(pcm)
    raw = np.frombuffer(pcm[: (len(pcm) // 2) * 2], dtype="<i2")
    samples = np.ascontiguousarray(raw.astype(np.float32) / 32768.0)
    if len(samples) == 0:
        return ""
    kw = whisper_asr_kwargs(os.environ.get("HERMES_SPEAKER_ASR_PRESET", "bridge"))
    segments, _ = WHISPER.transcribe(samples, **kw)
    return "".join(str(getattr(segment, "text", "")) for segment in segments).strip()


# ---------------------------------------------------------------------------
# Gateway session state and transports
# ---------------------------------------------------------------------------

_GW_SESSION_ID = None
_GW_KEY = None


def gateway_api_key() -> str:
    global _GW_KEY
    if _GW_KEY:
        return _GW_KEY
    direct = os.environ.get("HERMES_SPEAKER_GATEWAY_KEY", "").strip() or os.environ.get("API_SERVER_KEY", "").strip()
    if direct:
        _GW_KEY = direct
        return _GW_KEY
    env_path = Path(os.environ.get("HERMES_SPEAKER_GATEWAY_ENV_FILE", str(hermes_home() / ".env"))).expanduser()
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise RuntimeError(
            f"Cannot read gateway env file {env_path}: {exc}. "
            "Set HERMES_SPEAKER_GATEWAY_KEY, API_SERVER_KEY, or HERMES_SPEAKER_GATEWAY_ENV_FILE."
        ) from exc
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("export "):
            stripped = stripped[len("export "):].strip()
        if stripped.startswith("API_SERVER_KEY="):
            _GW_KEY = stripped.split("=", 1)[1].strip().strip('"').strip("'")
            return _GW_KEY
    raise RuntimeError(f"API_SERVER_KEY missing in {env_path} (or set HERMES_SPEAKER_GATEWAY_KEY)")


def gateway_request(method: str, path: str, payload: dict | None = None, timeout: float = 150.0):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        GATEWAY_URL + path, data=data, method=method,
        headers={
            "Authorization": f"Bearer {gateway_api_key()}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw.strip() else {}


def _session_state_path() -> Path:
    return Path(SESSION_STATE_FILE) if SESSION_STATE_FILE is not None else (state_dir() / "session-state.json")


def _load_session_state() -> dict:
    try:
        data = json.loads(_session_state_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_session_state(state: dict) -> None:
    try:
        p = _session_state_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        os.replace(tmp, p)
    except OSError as exc:
        print(f"Could not save gateway session state file: {type(exc).__name__}", flush=True)


def _session_state_fresh(state: dict, now: float) -> bool:
    sid = str(state.get("session_id") or "")
    if not sid:
        return False
    if state.get("title") not in (None, GW_SESSION_TITLE):
        return False
    max_age = _session_max_age_seconds()
    if max_age <= 0:
        return True
    created_at = float(state.get("created_at") or 0.0)
    return created_at > 0 and (now - created_at) < max_age


def _lookup_or_create_session() -> str:
    """Dedicated API-owned gateway session (never `local`), looked up by title."""
    data = gateway_request("GET", "/api/sessions?limit=200", timeout=15)
    items = data.get("data", []) if isinstance(data, dict) else []
    matches = [
        s for s in items
        if s.get("title") == GW_SESSION_TITLE and not s.get("archived") and s.get("source") != "local"
    ]
    if not matches:
        matches = [
            s for s in items
            if s.get("title") == GW_SESSION_TITLE and not s.get("archived")
        ]
    if matches:
        return str(matches[0]["id"])
    created = gateway_request(
        "POST", "/api/sessions", {"title": GW_SESSION_TITLE, "source": "api_server"}, timeout=15
    )
    sid = str(((created or {}).get("session") or {}).get("id") or "")
    if not sid:
        raise RuntimeError(f"Could not create gateway session {GW_SESSION_TITLE!r}")
    return sid


def _rotate_fresh_session(old_sid: str) -> str:
    """Create a brand-new API-owned session for 24h rotation and archive the old one."""
    titles = [GW_SESSION_TITLE, f"{GW_SESSION_TITLE}-{time.strftime('%Y%m%d-%H%M%S')}"]
    created = None
    last_err = None
    for idx, title in enumerate(titles):
        try:
            created = gateway_request(
                "POST", "/api/sessions", {"title": title, "source": "api_server"}, timeout=15
            )
            break
        except urllib.error.HTTPError as exc:
            last_err = exc
            if exc.code == 400 and idx + 1 < len(titles):
                continue
            raise
    if created is None:
        raise RuntimeError(f"Could not rotate gateway session: {last_err}")
    sid = str(((created or {}).get("session") or {}).get("id") or "")
    if not sid:
        raise RuntimeError(f"Could not create rotated gateway session {GW_SESSION_TITLE!r}")
    if old_sid and old_sid != sid:
        try:
            gateway_request("PATCH", f"/api/sessions/{old_sid}", {"archived": True}, timeout=10)
        except Exception as exc:
            print(f"Could not archive old gateway session: {type(exc).__name__}: {exc}", flush=True)
    return sid


def gateway_session_id(force_refresh: bool = False) -> str:
    """Dedicated API-owned gateway session with optional durable state & 24h rotation.

    Uses `GW_SESSION_TITLE` with `source == "api_server"` (never `local`) and keeps
    `_GW_SESSION_ID` consistent whether resolved from cache, state file, or the
    gateway `/api/sessions` listing. Never mixes with CLI `-c` session ownership.
    """
    global _GW_SESSION_ID
    with SESSION_STATE_LOCK:
        now = time.time()
        state = _load_session_state()
        if _GW_SESSION_ID and not force_refresh:
            # Rotate only when we positively know creation time and it aged out.
            if (
                state.get("session_id") == _GW_SESSION_ID
                and _session_max_age_seconds() > 0
                and float(state.get("created_at") or 0.0) > 0
                and (now - float(state.get("created_at") or 0.0)) >= _session_max_age_seconds()
            ):
                new_sid = _rotate_fresh_session(_GW_SESSION_ID)
                _GW_SESSION_ID = new_sid
                _save_session_state({"session_id": new_sid, "created_at": now, "title": GW_SESSION_TITLE})
                print(f"Gateway session rotated (max age reached): {new_sid}", flush=True)
            return _GW_SESSION_ID
        if not force_refresh and _session_state_fresh(state, now):
            sid = str(state["session_id"])
            _GW_SESSION_ID = sid
            return sid
        old_sid = str(state.get("session_id") or "")
        if force_refresh and old_sid and _session_state_fresh(state, now):
            sid = _rotate_fresh_session(old_sid)
        else:
            sid = _lookup_or_create_session()
        _GW_SESSION_ID = sid
        _save_session_state({"session_id": sid, "created_at": now, "title": GW_SESSION_TITLE})
        return sid


def _current_voice_epoch() -> int:
    with TURN_LOCK:
        return VOICE_EPOCH


def _raise_if_turn_cancelled(cancel_event, epoch) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise CommandCancelled("Cancelled by barge-in or newer command")
    if epoch is not None and epoch != _current_voice_epoch():
        raise CommandCancelled(f"Voice epoch {epoch} superseded by {_current_voice_epoch()}")


def raise_if_turn_cancelled(cancel_event=None, epoch=None) -> None:
    """Public helper checking turn cancellation and voice epoch fencing."""
    _raise_if_turn_cancelled(cancel_event, epoch)


def _interruptible_sleep(seconds: float, cancel_event) -> None:
    if cancel_event is not None:
        cancel_event.wait(timeout=seconds)
    else:
        time.sleep(seconds)


def _http_detail(exc: urllib.error.HTTPError) -> str:
    try:
        return exc.read().decode("utf-8", "replace")[:300]
    except Exception:
        return ""


def _session_truly_missing(sid: str) -> bool:
    try:
        gateway_request("GET", f"/api/sessions/{sid}", timeout=10)
        return False
    except urllib.error.HTTPError as check_exc:
        return check_exc.code == 404
    except Exception:
        return False


def stop_gateway_run(run_id: str) -> bool:
    """Best-effort interrupt of one `/v1/runs` turn (keeps durable session alive)."""
    if not run_id:
        return False
    try:
        gateway_request("POST", f"/v1/runs/{run_id}/stop", {}, timeout=5.0)
        return True
    except Exception as exc:
        print(f"Gateway run stop failed ({str(run_id)[:12]}...): {type(exc).__name__}", flush=True)
        return False


def _stop_gateway_run_async(run_id: str | None) -> None:
    if run_id:
        threading.Thread(target=stop_gateway_run, args=(run_id,), daemon=True).start()


def ask_hermes_gateway_chat(prompt: str, cancel_event=None, epoch=None) -> str:
    """Chat transport via `/api/sessions/{sid}/chat` with interruptible retries."""
    global _GW_SESSION_ID
    timeout_s = _llm_timeout_seconds()
    for attempt in (0, 1, 2):
        _raise_if_turn_cancelled(cancel_event, epoch)
        sid = gateway_session_id(force_refresh=False)
        try:
            ans = gateway_request(
                "POST", f"/api/sessions/{sid}/chat", {"message": prompt},
                timeout=timeout_s,
            )
            # Follow gateway compression continuations of the same conversation.
            eff_sid = str((ans or {}).get("session_id") or "")
            if eff_sid and eff_sid != sid:
                with SESSION_STATE_LOCK:
                    st = _load_session_state()
                    if st.get("session_id") in (None, sid, eff_sid):
                        _save_session_state({
                            "session_id": eff_sid,
                            "created_at": float(st.get("created_at") or time.time()),
                            "title": GW_SESSION_TITLE,
                        })
                _GW_SESSION_ID = eff_sid
        except urllib.error.HTTPError as exc:
            detail = _http_detail(exc)
            if exc.code == 404 and attempt == 0:
                if not _session_truly_missing(sid):
                    _interruptible_sleep(2.0, cancel_event)
                    continue
                with SESSION_STATE_LOCK:
                    _GW_SESSION_ID = None
                gateway_session_id(force_refresh=True)
                continue
            if exc.code == 409 and attempt < 2:
                print(f"Gateway chat 409 ({detail}); retrying in 2s (attempt {attempt + 1})", flush=True)
                _interruptible_sleep(2.0, cancel_event)
                continue
            raise RuntimeError(f"Gateway HTTP {exc.code}: {detail or exc.reason}") from exc
        _raise_if_turn_cancelled(cancel_event, epoch)
        text = str((ans.get("message") or {}).get("content") or "").strip()
        if ans.get("status") != "completed" or not text:
            raise RuntimeError(f"Gateway chat status={ans.get('status')!r} empty={not text}")
        return text
    raise RuntimeError("Gateway session lookup failed")


def ask_hermes_gateway_runs(prompt: str, cancel_event=None, epoch=None) -> str:
    """Run one turn via `POST /v1/runs` on the single API-owned gateway session.

    Contract assumptions of the gateway:
      - `POST /v1/runs` accepts `{"input": prompt, "session_id": sid, "if_busy": "interrupt"}`
        and returns HTTP 202 with `{"run_id": ..., "status": ...}`; `if_busy="interrupt"`
        avoids HTTP 409 active-turn conflicts by interrupting an in-session head.
      - `GET /v1/runs/{run_id}` returns `{"status": ..., "output": ...}` where terminal
        statuses are `completed`, `cancelled`, `interrupted`, `failed` (`output` holds
        the assistant text on `completed`).
      - `POST /v1/runs/{run_id}/stop` requests interruption of that run without
        deleting or recreating the session.
      - A gateway without `/v1/runs` answers HTTP 405 on POST -> fall back to chat.
    """
    timeout_s = _llm_timeout_seconds()
    poll_interval = max(0.02, _env_float("HERMES_SPEAKER_RUN_POLL_SECONDS", 0.4))
    for attempt in (0, 1, 2):
        _raise_if_turn_cancelled(cancel_event, epoch)
        sid = gateway_session_id(force_refresh=False)
        try:
            accepted = gateway_request(
                "POST", "/v1/runs",
                {"input": prompt, "session_id": sid, "if_busy": "interrupt"},
                timeout=20.0,
            )
        except urllib.error.HTTPError as exc:
            detail = _http_detail(exc)
            if exc.code == 405 and attempt == 0:
                print("Gateway has no /v1/runs (405); falling back to chat transport", flush=True)
                return ask_hermes_gateway_chat(prompt, cancel_event=cancel_event, epoch=epoch)
            if exc.code == 404:
                truly_missing = _session_truly_missing(sid)
                if not truly_missing:
                    _interruptible_sleep(2.0, cancel_event)
                    continue
                global _GW_SESSION_ID
                with SESSION_STATE_LOCK:
                    _GW_SESSION_ID = None
                gateway_session_id(force_refresh=True)
                continue
            if exc.code == 409 and attempt < 2:
                print(f"Gateway /v1/runs 409 ({detail}); retrying in 1.5s", flush=True)
                _interruptible_sleep(1.5, cancel_event)
                continue
            raise RuntimeError(f"Gateway /v1/runs HTTP {exc.code}: {detail or exc.reason}") from exc
        run_id = str((accepted or {}).get("run_id") or "")
        if not run_id:
            raise RuntimeError(f"Gateway /v1/runs returned no run_id: {accepted!r}")
        with TURN_LOCK:
            cancelled_now = (
                (cancel_event is not None and cancel_event.is_set())
                or (epoch is not None and epoch != VOICE_EPOCH)
            )
            if not cancelled_now:
                ACTIVE_RUN_REF["run_id"] = run_id
        if cancelled_now:
            _stop_gateway_run_async(run_id)
            raise CommandCancelled("Cancelled right after run admission")
        delivery = (accepted or {}).get("delivery")
        if delivery:
            print(f"Gateway run {run_id[:12]} admitted with delivery={delivery}", flush=True)
        deadline = time.monotonic() + timeout_s
        try:
            while True:
                try:
                    _raise_if_turn_cancelled(cancel_event, epoch)
                except CommandCancelled:
                    _stop_gateway_run_async(run_id)
                    raise
                if time.monotonic() > deadline:
                    _stop_gateway_run_async(run_id)
                    raise TimeoutError(f"Gateway run timed out after {timeout_s:g}s")
                try:
                    st_obj = gateway_request("GET", f"/v1/runs/{run_id}", timeout=10.0)
                except urllib.error.HTTPError as exc:
                    detail = _http_detail(exc)
                    if exc.code == 404 and time.monotonic() + 5.0 < deadline:
                        _interruptible_sleep(0.5, cancel_event)
                        continue
                    raise RuntimeError(f"Gateway run poll HTTP {exc.code}: {detail or exc.reason}") from exc
                except (TimeoutError, OSError):
                    # Transient local socket timeout/reset: retry until turn deadline.
                    _interruptible_sleep(0.3, cancel_event)
                    continue
                st = str((st_obj or {}).get("status") or "")
                if st in TERMINAL_RUN_STATUSES:
                    if st == "completed":
                        text = str((st_obj or {}).get("output") or "").strip()
                        if not text:
                            raise RuntimeError("Gateway run completed with empty output")
                        return text
                    locally_cancelled = (
                        (cancel_event is not None and cancel_event.is_set())
                        or (epoch is not None and epoch != _current_voice_epoch())
                    )
                    if st in {"cancelled", "interrupted"} and locally_cancelled:
                        raise CommandCancelled(f"Gateway run ended with {st} after local cancel")
                    if st in {"cancelled", "interrupted"}:
                        raise RuntimeError(f"Gateway run ended with status={st} (external interrupt)")
                    raise RuntimeError(f"Gateway run failed: {str((st_obj or {}).get('error') or '')[:200]}")
                _interruptible_sleep(poll_interval, cancel_event)
        finally:
            with TURN_LOCK:
                if ACTIVE_RUN_REF["run_id"] == run_id:
                    ACTIVE_RUN_REF["run_id"] = None
    raise RuntimeError("Gateway /v1/runs admission failed after retries")


def ask_hermes_gateway(prompt: str, cancel_event=None, epoch=None) -> str:
    transport = os.environ.get("HERMES_SPEAKER_GATEWAY_TRANSPORT", "runs").strip().lower()
    if transport == "runs":
        return ask_hermes_gateway_runs(prompt, cancel_event=cancel_event, epoch=epoch)
    return ask_hermes_gateway_chat(prompt, cancel_event=cancel_event, epoch=epoch)


def _invoke_turn_callable(fn, arg, cancel_event, epoch):
    """Call fn(arg, cancel_event=..., epoch=...) when supported, else fn(arg).

    Keeps monkeypatched 1-argument test doubles compatible with cancellable turns.
    """
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(arg, cancel_event=cancel_event, epoch=epoch)
    params = sig.parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    kw = {}
    if has_var_kw or "cancel_event" in params:
        kw["cancel_event"] = cancel_event
    if has_var_kw or "epoch" in params:
        kw["epoch"] = epoch
    return fn(arg, **kw)


def build_agent_prompt(transcript: str) -> str:
    bridge_url = local_bridge_url()
    template_file = os.environ.get("HERMES_SPEAKER_AGENT_PROMPT_FILE", "").strip()
    if template_file:
        template = Path(template_file).expanduser().read_text(encoding="utf-8")
        return template.replace("{transcript}", transcript).replace("{say_script}", str(say_script_path())).replace("{bridge_url}", bridge_url)
    return default_agent_instruction(LANGUAGE, transcript, say_script_path(), bridge_url)


def ask_hermes(transcript: str, cancel_event=None, epoch=None) -> str:
    """Resolve a transcript to assistant text via gateway (default) or opted-in CLI.

    By default there is NO CLI fallback when the gateway fails: raising RuntimeError
    lets the voice bridge play the error cue instead of spawning conflicting CLI
    sessions. CLI runs only if `HERMES_SPEAKER_USE_GATEWAY=0` or
    `HERMES_SPEAKER_ALLOW_CLI_FALLBACK=1` is explicitly set.
    """
    _raise_if_turn_cancelled(cancel_event, epoch)
    prompt = build_agent_prompt(transcript)
    use_gateway = os.environ.get("HERMES_SPEAKER_USE_GATEWAY", "1") == "1"
    allow_cli_fallback = os.environ.get("HERMES_SPEAKER_ALLOW_CLI_FALLBACK", "0") == "1"
    if use_gateway:
        t0 = time.monotonic()
        try:
            text = _invoke_turn_callable(ask_hermes_gateway, prompt, cancel_event, epoch)
            _raise_if_turn_cancelled(cancel_event, epoch)
            print(f"LLM answered in {time.monotonic() - t0:.2f}s via gateway", flush=True)
            return text
        except CommandCancelled:
            raise
        except Exception as exc:
            if not allow_cli_fallback:
                if isinstance(exc, RuntimeError):
                    raise
                raise RuntimeError(f"Gateway request failed: {type(exc).__name__}: {exc}") from exc
            print(
                f"Gateway failed ({type(exc).__name__}: {exc}); HERMES_SPEAKER_ALLOW_CLI_FALLBACK=1 allows CLI fallback",
                flush=True,
            )
    t0 = time.monotonic()
    cwd_home = hermes_home()
    cwd = str(cwd_home) if cwd_home.is_dir() else str(Path.home())
    result = subprocess.run(
        [str(hermes_cli_path()), "chat", "-c", SESSION, "--create-if-missing", "-q", prompt, "--oneshot", "-Q"],
        cwd=cwd, capture_output=True, text=True, timeout=180, check=True,
    )
    _raise_if_turn_cancelled(cancel_event, epoch)
    print(f"LLM answered in {time.monotonic() - t0:.2f}s via CLI", flush=True)
    lines = [
        line for line in result.stdout.splitlines()
        if not line.startswith("Session ") and not line.startswith("session_id:")
    ]
    return "\n".join(lines).strip()


def synthesize(text: str) -> bytes:
    # Pluggable TTS backend (`wilga` recommended default, `command` or `http`).
    if _TTS_BACKEND is not None:
        return _TTS_BACKEND.synthesize(text)
    # Fallback path used when tests inject a raw Wilga-like object into global TTS:
    from tts_backends import WilgaTtsBackend
    return WilgaTtsBackend(tts_obj=TTS, voice=VOICE).synthesize(text)


def publish_result(audio: bytes) -> str:
    RESULTS.mkdir(parents=True, exist_ok=True)
    result_id = uuid.uuid4().hex
    path = RESULTS / f"{result_id}.wav"
    path.write_bytes(audio)
    return result_id


def process_voice_command(command: str, cancel_event=None, epoch=None) -> tuple[str, str, float]:
    _raise_if_turn_cancelled(cancel_event, epoch)
    with HERMES_LOCK:
        _raise_if_turn_cancelled(cancel_event, epoch)
        response_text = _invoke_turn_callable(ask_hermes, command, cancel_event, epoch)
    _raise_if_turn_cancelled(cancel_event, epoch)
    t0 = time.monotonic()
    with TTS_LOCK:
        _raise_if_turn_cancelled(cancel_event, epoch)
        response_audio = synthesize(response_text)
    _raise_if_turn_cancelled(cancel_event, epoch)
    print(f"TTS synthesized in {time.monotonic() - t0:.2f}s", flush=True)
    result_id = publish_result(response_audio)
    duration = max(0.0, (len(response_audio) - 44) / (48000 * 2 * 2))
    return response_text, result_id, duration


# ---------------------------------------------------------------------------
# Intake filter, single command queue, and barge-in
# ---------------------------------------------------------------------------

def normalized_words(text: str) -> list[str]:
    return re.findall(r"[a-ząćęłńóśźż0-9]+", text.lower())


def _plain_words(text: str) -> list[str]:
    s = str(text).replace("ł", "l").replace("Ł", "L")
    plain = unicodedata.normalize("NFKD", s.lower()).encode("ascii", "ignore").decode("ascii")
    return re.findall(r"[a-z0-9]+", plain)


def command_allowed(text: str) -> tuple[bool, str]:
    pwords = _plain_words(text)
    ok_words, reason_w = command_word_count_allowed(text, language=LANGUAGE)
    if not ok_words:
        return False, reason_w
    max_words = _max_command_words()
    if len(pwords) > max_words:
        return False, f"too long ({len(pwords)} words > {max_words})"
    joined = " ".join(pwords)
    if joined in NOISE_PHRASES or any(joined.startswith(p) for p in NOISE_PREFIXES):
        return False, "known noise phrase"
    if len(pwords) >= 3 and Counter(pwords).most_common(1)[0][1] >= 3:
        return False, "repetitive hallucination"
    return True, "ok"


def _release_wake_state():
    # Wake engine is BUSY (or ARMED) before invoking the submit callback; release
    # it on intake drop so it does not stay stuck until max_busy_seconds.
    EVENTS.put(("ERROR", ""))


def init_command_queue(maxsize=None) -> queue.Queue:
    """Create a fresh bounded `COMMAND_QUEUE` (used by main() and test fixtures)."""
    global COMMAND_QUEUE, COMMAND_QUEUE_MAXSIZE
    if maxsize is None:
        maxsize = _env_int("HERMES_SPEAKER_QUEUE_MAXSIZE", 1)
    mq = max(1, int(maxsize))
    with COMMAND_META_LOCK:
        COMMAND_QUEUE = queue.Queue(maxsize=mq)
        COMMAND_QUEUE_MAXSIZE = mq
        RECENT_ACCEPTED.clear()
    return COMMAND_QUEUE


def on_voice_barge_in() -> None:
    """Fast non-blocking hook on 'Hermes' wake during BUSY (or opt-in PLAYING).

    Increments `VOICE_EPOCH`, cancels current executing turn, cancels queued voice
    items, preserves queued HTTP items (with exact `task_done()` accounting and
    explicit `CommandBusy` failure on requeue overflow — never `break`), clears
    dedup history so the user can immediately repeat, and stops any in-flight
    gateway run asynchronously. Never emits `EVENTS` (engine already opened ARMED).
    """
    global VOICE_EPOCH
    with TURN_LOCK:
        VOICE_EPOCH += 1
        new_epoch = VOICE_EPOCH
        cur = CURRENT_EXEC["item"]
        if cur is not None and cur.get("cancel_event") is not None:
            cur["cancel_event"].set()
        run_id = ACTIVE_RUN_REF.get("run_id")
    dropped = 0
    kept_http = []
    q = COMMAND_QUEUE
    while True:
        try:
            old = q.get_nowait()
        except queue.Empty:
            break
        # Pair every successful get_nowait() with EXACTLY ONE task_done() now.
        # put_nowait() below adds a fresh single task count per re-queued item;
        # a failed put_nowait() adds NO unfinished task, so no task_done() is owed.
        q.task_done()
        if old.get("http"):
            kept_http.append(old)
            continue
        if old.get("cancel_event") is not None:
            old["cancel_event"].set()
        old.setdefault("box", {})["error"] = CommandCancelled("Superseded by barge-in")
        old["event"].set()
        dropped += 1
    for old in kept_http:
        try:
            q.put_nowait(old)
        except queue.Full:
            # Never abandon an HTTP item: fail ALL of them explicitly and keep looping.
            if old.get("cancel_event") is not None:
                old["cancel_event"].set()
            old.setdefault("box", {})["error"] = CommandBusy("Speaker queue full during barge-in requeue")
            old["event"].set()
    with COMMAND_META_LOCK:
        RECENT_ACCEPTED.clear()
    if run_id:
        _stop_gateway_run_async(run_id)
    print(
        f"Barge-in cancel applied: epoch={new_epoch}, stopped_run={bool(run_id)}, "
        f"dropped_queued={dropped}, interrupted_exec={cur is not None}",
        flush=True,
    )


def _fail_queued_item(old: dict, exc: Exception) -> None:
    if old.get("cancel_event") is not None:
        old["cancel_event"].set()
    old.setdefault("box", {})["error"] = exc
    old["event"].set()


def submit_voice_command(command: str, command_audio: bytes | None = None, http: bool = False):
    """Non-blocking intake to the ONE command queue.

    Rejects filtered/duplicate commands, drops stale voice backlog when full, and
    releases wake state via EVENTS whenever a voice submission does not enqueue.
    """
    ok, reason = command_allowed(command)
    if not ok:
        print(f"Command rejected at intake ({reason}): {command[:80]!r}", flush=True)
        if not http:
            _release_wake_state()
        return None

    pkey = " ".join(_plain_words(command))
    now = time.monotonic()
    dedup_s = _dedup_seconds()

    def _try_put(item: dict) -> bool:
        q = COMMAND_QUEUE
        try:
            q.put_nowait(item)
            return True
        except queue.Full:
            pass
        # Queue is full: pop oldest item and pair its get with task_done() once.
        try:
            old = q.get_nowait()
        except queue.Empty:
            old = None
        if old is not None:
            try:
                # Reject dropping an older HTTP item for a newer voice item:
                # put the HTTP item back and drop the new voice submission instead.
                if old.get("http") and not item.get("http"):
                    try:
                        q.put_nowait(old)
                        requeued_old = True
                    except queue.Full:
                        requeued_old = False
                    if requeued_old:
                        _release_wake_state()
                        return False
                    _fail_queued_item(old, CommandBusy("Dropped during full speaker queue race"))
                    return False
                _fail_queued_item(old, CommandBusy("Dropped from full speaker queue"))
            finally:
                q.task_done()
        try:
            q.put_nowait(item)
            return True
        except queue.Full:
            return False

    item = {
        "command": command,
        "audio": command_audio,
        "http": http,
        "event": threading.Event(),
        "box": {},
        "epoch": _current_voice_epoch() if not http else None,
        "cancel_event": threading.Event(),
    }

    with COMMAND_META_LOCK:
        if not http and dedup_s > 0:
            last = RECENT_ACCEPTED.get(pkey, 0.0)
            if now - last < dedup_s:
                print(f"Duplicate command dropped ({now - last:.0f}s since last): {command[:60]!r}", flush=True)
                _release_wake_state()
                return None
        if _try_put(item):
            if not http:
                RECENT_ACCEPTED[pkey] = now
                for k, t in list(RECENT_ACCEPTED.items()):
                    if now - t > max(dedup_s, 1.0) * 2:
                        RECENT_ACCEPTED.pop(k, None)
            return item

    print("Speaker queue full: could not enqueue command", flush=True)
    item["box"]["error"] = CommandBusy("Speaker queue full")
    item["event"].set()
    if not http:
        _release_wake_state()
    return None


def command_queue_worker(stop_event: threading.Event | None = None):
    """Single consumer of `COMMAND_QUEUE` — at most one LLM turn runs at a time."""
    while True:
        if stop_event is not None and stop_event.is_set():
            return
        q = COMMAND_QUEUE
        try:
            item = q.get(timeout=0.1)
        except queue.Empty:
            continue
        is_http = bool(item.get("http"))
        epoch = item.get("epoch")
        cancel_event = item.get("cancel_event")
        published_result_id = None
        try:
            with TURN_LOCK:
                stale = (
                    (not is_http and epoch is not None and epoch != VOICE_EPOCH)
                    or (cancel_event is not None and cancel_event.is_set())
                )
                if not stale:
                    CURRENT_EXEC["item"] = item
            if stale:
                raise CommandCancelled("Superseded before start")
            _raise_if_turn_cancelled(cancel_event, epoch)

            command = item["command"]
            if item.get("audio") is not None:
                try:
                    whisper_text = transcribe_command_audio(item["audio"])
                    _raise_if_turn_cancelled(cancel_event, epoch)
                    whisper_command = clean_command_text(whisper_text, LANGUAGE)
                    if normalized_words(whisper_command):
                        command = whisper_command
                        print("Command transcribed by Whisper", flush=True)
                except CommandCancelled:
                    raise
                except Exception as exc:
                    print(
                        f"Whisper command transcription failed; using detected command: {type(exc).__name__}: {exc}",
                        flush=True,
                    )
            raise_if_turn_cancelled(cancel_event, epoch)
            ok, reason = command_allowed(command)
            if not ok:
                raise CommandBusy(f"Command filtered after transcription ({reason})")
            CACHE.mkdir(parents=True, exist_ok=True)
            (CACHE / "last-transcript.txt").write_text(command, encoding="utf-8")
            print(f"Final command for agent ({len(command)} chars): {command}", flush=True)

            response_text, result_id, _ = _invoke_turn_callable(
                process_voice_command, command, cancel_event, epoch
            )
            published_result_id = result_id
            (CACHE / "last-response.txt").write_text(response_text, encoding="utf-8")
            if is_http:
                result_path = RESULTS / f"{result_id}.wav"
                audio_bytes = result_path.read_bytes()
                result_path.unlink(missing_ok=True)
                item.setdefault("box", {})["audio"] = audio_bytes
            else:
                with TURN_LOCK:
                    if (epoch is not None and epoch != VOICE_EPOCH) or (
                        cancel_event is not None and cancel_event.is_set()
                    ):
                        raise CommandCancelled("Superseded right before PLAY intent")
                    EVENTS.put(("START", "PLAY"))
                raise_if_turn_cancelled(cancel_event, epoch)
                notify_speaker(f"PLAY {result_id}")
        except CommandCancelled as exc:
            # Engine already moved to newer ARMED/BUSY via barge-in: never emit ERROR or TTS.
            print(f"Voice turn cancelled cleanly ({exc}); stale TTS suppressed", flush=True)
            item.setdefault("box", {})["error"] = exc
            if published_result_id and not is_http:
                (RESULTS / f"{published_result_id}.wav").unlink(missing_ok=True)
        except Exception as exc:
            still_current = is_http or (
                (epoch is None or epoch == VOICE_EPOCH)
                and not (cancel_event is not None and cancel_event.is_set())
            )
            print(f"Voice command failed: {type(exc).__name__}: {exc}", flush=True)
            item.setdefault("box", {})["error"] = exc
            if not is_http and still_current:
                EVENTS.put(("ERROR", ""))
        finally:
            with TURN_LOCK:
                if CURRENT_EXEC["item"] is item:
                    CURRENT_EXEC["item"] = None
            item["event"].set()
            q.task_done()


def submit_http_command(transcript: str) -> bytes:
    item = submit_voice_command(transcript, None, http=True)
    if item is None:
        raise CommandBusy("Command rejected by queue filter")
    timeout = _llm_timeout_seconds() + 60.0
    if not item["event"].wait(timeout=timeout):
        raise TimeoutError("Speaker queue wait timed out")
    if "error" in item["box"]:
        raise item["box"]["error"]
    return item["box"]["audio"]


def start_command_workers(count: int = 1, stop_event: threading.Event | None = None) -> list[threading.Thread]:
    """Start queue worker thread(s) with an optional external stop_event (for tests)."""
    if stop_event is None:
        stop_event = threading.Event()
    threads = []
    for i in range(max(1, int(count))):
        t = threading.Thread(
            target=command_queue_worker,
            args=(stop_event,),
            name=f"speaker-command-queue-{i}",
            daemon=True,
        )
        with _WORKER_THREADS_LOCK:
            _WORKER_THREADS.append((t, stop_event))
        t.start()
        threads.append(t)
    return threads


def ensure_worker_threads() -> None:
    """Idempotently ensure at least one default queue worker is alive."""
    with _WORKER_THREADS_LOCK:
        _WORKER_THREADS[:] = [(t, ev) for (t, ev) in _WORKER_THREADS if t.is_alive()]
        if _WORKER_THREADS:
            return
        stop_ev = threading.Event()
        t = threading.Thread(
            target=command_queue_worker,
            args=(stop_ev,),
            name="speaker-command-queue-default",
            daemon=True,
        )
        _WORKER_THREADS.append((t, stop_ev))
        t.start()


def run_voice_command(command: str, command_audio: bytes):
    """Synchronous legacy helper retained for direct callers and unit tests.

    Production `main()` wires wake-engine `start_command` to non-blocking
    `submit_voice_command` so `command_queue_worker` handles concurrency.
    """
    requires_full_command = not normalized_words(command)
    try:
        try:
            whisper_text = transcribe_command_audio(command_audio)
            whisper_command = clean_command_text(whisper_text, LANGUAGE)
            if normalized_words(whisper_command):
                command = whisper_command
                print("Command transcribed by Whisper", flush=True)
        except Exception as exc:
            print(f"Whisper command transcription failed; using detected command: {exc}", flush=True)
        if not normalized_words(command) or (
            requires_full_command and len(normalized_words(command)) < 2
        ):
            raise ValueError("No intelligible multi-word command after confirmed endpoint")
        CACHE.mkdir(parents=True, exist_ok=True)
        (CACHE / "last-transcript.txt").write_text(command, encoding="utf-8")
        response_text, result_id, _ = process_voice_command(command)
        (CACHE / "last-response.txt").write_text(response_text, encoding="utf-8")
        EVENTS.put(("START", "PLAY"))
        notify_speaker(f"PLAY {result_id}")
    except Exception as exc:
        print(f"Voice command failed: {type(exc).__name__}: {exc}", flush=True)
        EVENTS.put(("ERROR", ""))


def handle_wake_connection(conn: socket.socket, address):
    engine = WAKE_ENGINE
    pending = b""
    level_window = []
    level_pending = np.empty((0, 2), dtype=np.int32)
    last_level_log = time.monotonic()
    flatline_warned = False
    last_flatline_warn = 0.0
    my_generation = None
    mic_processor = None
    reader = conn.makefile("rb")
    try:
        # Bounded token line read prevents unbounded line buffering.
        if reader.readline(1024).strip().decode(errors="replace") != TOKEN:
            return
        if engine is None:
            return
        if os.environ.get("HERMES_MIC_PROCESSING") == "1":
            from mic_processing import WebRTCMicProcessor
            mic_processor = WebRTCMicProcessor(
                ns_level=int(os.environ.get("HERMES_MIC_NS_LEVEL", "1")),
                agc_max_gain_db=int(os.environ.get("HERMES_MIC_AGC_MAX_GAIN", "24")),
            )
        auto_volume = AUTO_VOLUME
        channel = int(os.environ.get("HERMES_MIC_CHANNEL", "0"))
        if channel not in (0, 1):
            print(f"Invalid HERMES_MIC_CHANNEL={channel}; falling back to 0", flush=True)
            channel = 0
        global WAKE_GENERATION
        with WAKE_CONN_LOCK:
            WAKE_GENERATION += 1
            my_generation = WAKE_GENERATION
            engine.clear()
            auto_volume.reset_window()
        print(f"Wake microphone connected: {address[0]}", flush=True)
        while True:
            data = reader.read1(65536)
            if not data:
                break
            now = time.monotonic()
            if my_generation != WAKE_GENERATION:
                break
            data = pending + data
            usable = len(data) - (len(data) % 8)
            pending = data[usable:]
            if not usable:
                continue
            stereo = np.frombuffer(data[:usable], dtype="<i4").reshape(-1, 2)
            level_pending = np.concatenate((level_pending, stereo), axis=0)
            nf = len(level_pending) // 3200  # 3200 samples at 16 kHz = 0.2 s
            if nf:
                blocks = level_pending[:nf * 3200].reshape(nf, 3200, 2).astype(np.float64) / 65536.0
                level_pending = level_pending[nf * 3200:]
                rms_b = np.sqrt(np.mean(blocks * blocks, axis=1))
                db_b = 20.0 * np.log10(np.maximum(rms_b, 1.0) / 32768.0)
                for k in range(nf):
                    ts = now - (nf - k - 1) * 0.2
                    level_window.append((ts, float(db_b[k, 0]), float(db_b[k, 1]), bool(rms_b[k, 0] < 5.0)))
            cutoff = now - 10.0
            while level_window and level_window[0][0] < cutoff:
                level_window.pop(0)
            if now - last_level_log >= 10.0 and level_window:
                c0 = np.array([r[1] for r in level_window])
                c1 = np.array([r[2] for r in level_window])
                gate_pct = 100.0 * sum(1 for r in level_window if r[3]) / len(level_window)
                print(
                    f"Mic levels 10s: ch0 p50={np.median(c0):.1f} p90={np.percentile(c0, 90):.1f}dB "
                    f"gate={gate_pct:.0f}% | ch1 p50={np.median(c1):.1f} p90={np.percentile(c1, 90):.1f}dB "
                    f"| state={engine.state}",
                    flush=True,
                )
                last_level_log = now
                if gate_pct >= 99.0 or (AUTO_VOLUME_REMOTE and auto_volume.flatline_suspected):
                    if not flatline_warned or now - last_flatline_warn >= 300.0:
                        print(
                            f"WARNING: Mic flatline suspected (10s zero-frames={gate_pct:.0f}%) "
                            "- PDM data line not delivering acoustic signal",
                            flush=True,
                        )
                        flatline_warned = True
                        last_flatline_warn = now
                elif flatline_warned:
                    print("Mic acoustic signal recovered", flush=True)
                    flatline_warned = False
            if AUTO_VOLUME_REMOTE:
                auto_channel = np.clip(stereo[:, 0] / 65536.0, -32768, 32767).astype("<i2")
                target = auto_volume.observe(
                    auto_channel,
                    now=now,
                    background=engine.state in {"IDLE", "SESSION"},
                )
                if target is not None:
                    target = max(0, min(100, ((int(target) + 5) // 10) * 10))
                    queue_auto_volume(target)
                    print(
                        f"AUTO volume target={target} background_RMS={auto_volume.last_noise_rms:.0f} "
                        f"({auto_volume.last_db:.1f} dBFS, gate={auto_volume.gate_fraction:.2f})",
                        flush=True,
                    )
            # Channels are not phase-aligned; pick one channel, never average stereo.
            mono = np.clip(stereo[:, channel] / 65536.0, -32768, 32767).astype("<i2")
            if mic_processor is not None:
                mono = mic_processor.process(mono)
                if not len(mono):
                    continue
            engine.push(mono)
    except (ConnectionError, OSError):
        pass
    finally:
        with WAKE_CONN_LOCK:
            current = my_generation is not None and my_generation == WAKE_GENERATION
            if current and engine is not None:
                engine.clear()
        reader.close()
        conn.close()
        if current:
            print("Wake microphone disconnected", flush=True)
        else:
            print("Superseded wake connection closed", flush=True)


def _playback_peer_allowed(address) -> bool:
    return not SPEAKER_IP or address[0] == SPEAKER_IP


def run_playback_event_listener(server: socket.socket, stop_event: threading.Event | None = None):
    server.settimeout(0.2)
    while True:
        if stop_event is not None and stop_event.is_set():
            return
        try:
            conn, address = server.accept()
        except TimeoutError:
            continue
        except OSError:
            if stop_event is not None and stop_event.is_set():
                return
            continue
        try:
            if not _playback_peer_allowed(address):
                continue
            line = conn.makefile("rb").readline(1024).decode(errors="replace").split()
            if len(line) == 2 and line[0] == TOKEN and line[1] in {"PLAY", "STATUS", "ERROR"}:
                if line[1] == "ERROR":
                    EVENTS.put(("ERROR", ""))
                else:
                    EVENTS.put(("DONE", line[1]))
        except OSError:
            pass
        finally:
            conn.close()


def playback_done_server():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((SERVER_IP, EVENT_PORT))
        server.listen(4)
        run_playback_event_listener(server)


def wake_server(stop_event: threading.Event | None = None):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((SERVER_IP, PCM_PORT))
        server.listen(2)
        server.settimeout(0.2)
        while True:
            if stop_event is not None and stop_event.is_set():
                return
            try:
                conn, address = server.accept()
            except TimeoutError:
                continue
            except OSError:
                if stop_event is not None and stop_event.is_set():
                    return
                continue
            if SPEAKER_IP and address[0] != SPEAKER_IP:
                conn.close()
                continue
            threading.Thread(target=handle_wake_connection, args=(conn, address), daemon=True).start()


def health_status() -> tuple[bool, str]:
    if WAKE_KWS is not None and not getattr(WAKE_KWS, "healthy", True):
        return False, "kws_unhealthy"
    if WAKE_ENGINE is not None and not getattr(WAKE_ENGINE, "kws_healthy", True):
        return False, "kws_feed_unhealthy"
    return True, "ok"


class _ThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _music_http_base() -> str:
    raw = os.environ.get("HERMES_MUSIC_HTTP_BASE", "").strip() or "http://127.0.0.1:8795"
    return raw.rstrip("/")


def _send_json(handler: BaseHTTPRequestHandler, obj: dict, status: int = 200) -> None:
    data = json.dumps(obj).encode("utf-8") + b"\n"
    handler.send_bytes(data, "application/json", status)


def _proxy_music_to_bridge(handler: BaseHTTPRequestHandler, method: str, body: bytes | None = None) -> None:
    base = _music_http_base()
    headers = {
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/json",
    }
    if method == "POST":
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + handler.path, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=4.0) as resp:
            status = int(getattr(resp, "status", 200))
            payload = resp.read(1024 * 1024)
            if not payload:
                payload = b'{"ok": true}'
            handler.send_bytes(payload, "application/json", status)
    except urllib.error.HTTPError as exc:
        try:
            payload = exc.read(1024 * 1024) or b'{"ok": false, "error": "music service error"}'
        finally:
            exc.close()
        handler.send_bytes(payload, "application/json", status=int(exc.code))
    except (urllib.error.URLError, OSError):
        _send_json(handler, {"ok": False, "error": "music service unavailable"}, 503)


class Handler(BaseHTTPRequestHandler):
    server_version = "HermesSpeakerAudio/2.0"

    def log_message(self, fmt, *args):
        print(f"{self.client_address[0]} {fmt % args}", flush=True)

    def authorized(self) -> bool:
        return bool(TOKEN) and self.headers.get("Authorization") == f"Bearer {TOKEN}"

    def send_bytes(self, data: bytes, content_type="application/octet-stream", status: int = 200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/healthz":
            ok, reason = health_status()
            if ok:
                self.send_bytes(b"ok\n", "text/plain", 200)
            else:
                self.send_bytes(f"degraded: {reason}\n".encode(), "text/plain", 503)
            return
        if self.path == "/api/volumes":
            if not self.authorized():
                self.send_error(401)
                return
            _proxy_music_to_bridge(self, "GET")
            return
        match = re.fullmatch(r"/v1/audio/result/([0-9a-f]{32})", self.path)
        if match:
            if not self.authorized():
                self.send_error(401)
                return
            path = RESULTS / f"{match.group(1)}.wav"
            # Claim the one-shot result atomically BEFORE sending any response bytes:
            # open the inode first, then unlink it from the directory immediately. While the
            # open fd stays valid for reading, path.exists() is already False when the client
            # receives our response and any concurrent GET already sees FileNotFoundError.
            try:
                fd = os.open(path, os.O_RDONLY)
            except FileNotFoundError:
                self.send_error(404)
                return
            try:
                os.unlink(path)
            except OSError:
                os.close(fd)
                self.send_error(404)
                return
            with os.fdopen(fd, "rb") as fh:
                data = fh.read()
            self.send_bytes(data, "audio/wav")
            return
        self.send_error(404)

    def do_POST(self):
        if self.path == "/v1/audio/say":
            if not self.authorized():
                self.send_error(401)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 1 or length > 4096:
                    self.send_error(413)
                    return
                payload = json.loads(self.rfile.read(length))
                text = str(payload.get("text", "")).strip()
                if not text or len(text) > 300:
                    self.send_error(400)
                    return
                with TTS_LOCK:
                    audio = synthesize(text)
                result_id = publish_result(audio)
                EVENTS.put(("START", "STATUS"))
                notify_speaker(f"STATUS {result_id}")
                self.send_bytes(b'{"ok":true}\n', "application/json")
            except (ValueError, json.JSONDecodeError):
                self.send_error(400)
            return
        if self.path == "/api/volume":
            if not self.authorized():
                self.send_error(401)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                _send_json(self, {"ok": False, "error": "invalid Content-Length"}, 400)
                return
            if length > 4096:
                self.send_error(413)
                return
            if length < 1:
                _send_json(self, {"ok": False, "error": "empty JSON body"}, 400)
                return
            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw)
            except (ValueError, json.JSONDecodeError):
                _send_json(self, {"ok": False, "error": "invalid JSON body"}, 400)
                return
            if not isinstance(payload, dict):
                _send_json(self, {"ok": False, "error": "JSON body must be an object"}, 400)
                return
            _proxy_music_to_bridge(self, "POST", body=raw)
            return
        if self.path != "/v1/audio/query":
            self.send_error(404)
            return
        if not self.authorized():
            self.send_error(401)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_error(400)
            return
        if length < 44 or length > 20 * 1024 * 1024:
            self.send_error(413)
            return
        audio = self.rfile.read(length)
        temp_name = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as temp:
                temp.write(audio)
                temp_name = temp.name
            transcript = transcribe(temp_name)
            if not transcript:
                self.send_response(204)
                self.end_headers()
                return
            ensure_worker_threads()
            response_audio = submit_http_command(transcript)
            self.send_bytes(response_audio, "audio/wav")
        except (CommandBusy, CommandCancelled) as exc:
            print(f"HTTP query skipped ({type(exc).__name__}): {exc}", flush=True)
            _send_json(self, {"ok": False, "error": str(exc) or "speaker busy"}, 503)
        except TimeoutError as exc:
            print(f"HTTP query timed out: {exc}", flush=True)
            _send_json(self, {"ok": False, "error": "command queue timed out"}, 504)
        except Exception as exc:
            print(f"HTTP request failed: {type(exc).__name__}: {exc}", flush=True)
            _send_json(self, {"ok": False, "error": f"command failed: {type(exc).__name__}"}, 502)
        finally:
            if temp_name:
                Path(temp_name).unlink(missing_ok=True)


def _resolve_onnx_path(raw_onnx: str, cfg_path: Path | None) -> str:
    p = Path(raw_onnx).expanduser()
    if not p.is_absolute() and cfg_path is not None:
        p = cfg_path.resolve().parent / p
    return str(p)


def build_kws_engine():
    """Construct the configured KWS backend (or None for ASR-only wake).

    Backends:
      whisper_win     - project's Polish Whisper-encoder linear-probe KWS (GPU)
      pyopen_wakeword - TFLite model via pyopen-wakeword (CPU, e.g. hey_hermes.tflite)
      raven           - legacy template matching (rhasspy-wake-raven, user's WAV templates)
      none / unset    - no separate KWS engine (Whisper ASR wake words)
    """
    backend = os.environ.get("HERMES_SPEAKER_KWS_BACKEND", "").strip().lower()
    if backend in ("pyopen-wakeword", "tflite", "hey_hermes"):
        backend = "pyopen_wakeword"
    if backend in ("", "none", "off"):
        if os.environ.get("HERMES_SPEAKER_RAVEN_GATE") == "1":
            backend = "raven"
        else:
            return None

    if backend == "whisper_win":
        from whisper_win_kws_wake import WhisperWinKwsWake
        cfg = {}
        cfg_file = os.environ.get("HERMES_SPEAKER_KWS_CONFIG", "").strip()
        cfg_path = Path(cfg_file).expanduser() if cfg_file else None
        if cfg_path is not None:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        onnx_raw = os.environ.get("HERMES_SPEAKER_KWS_ONNX") or cfg.get("onnx")
        if not onnx_raw:
            raise RuntimeError("whisper_win KWS needs 'onnx' in KWS_CONFIG or HERMES_SPEAKER_KWS_ONNX")
        onnx_p = _resolve_onnx_path(onnx_raw, cfg_path if cfg_path and cfg_path.exists() else None)
        th_raw = os.environ.get("HERMES_SPEAKER_KWS_THRESHOLD") or cfg.get("threshold")
        if th_raw is None:
            raise RuntimeError("whisper_win KWS needs 'threshold' in KWS_CONFIG or HERMES_SPEAKER_KWS_THRESHOLD")
        th_p = float(th_raw)
        wh_p = (
            os.environ.get("HERMES_SPEAKER_KWS_WHISPER")
            or cfg.get("whisper_model_path")
            or "mobiuslabsgmbh/faster-whisper-large-v3-turbo"
        )
        offs_default = ",".join(str(o) for o in cfg.get("offs", [-4, -3, -2, -1, 0, 1, 2]))
        offs = tuple(int(x) for x in os.environ.get("HERMES_SPEAKER_KWS_OFFS", offs_default).split(",") if x.strip())
        encode_bs = int(os.environ.get("HERMES_SPEAKER_KWS_ENCODE_BS") or cfg.get("encode_bs", 8))
        cooldown_frames = int(os.environ.get("HERMES_SPEAKER_KWS_COOLDOWN_FRAMES") or cfg.get("cooldown_frames", 9))
        if cooldown_frames != 9:
            print(
                f"WARNING: cooldown_frames={cooldown_frames} differs from calibrated cooldown_frames=9 (2.16 s); "
                "reported frozen false-alarm metrics assumed cooldown 9.",
                flush=True,
            )
        if encode_bs != 8:
            print(
                f"WARNING: HERMES_SPEAKER_KWS encode_bs={encode_bs} differs from calibrated encode_bs=8; "
                "threshold parity with the released model is NOT guaranteed.",
                flush=True,
            )
        engine = WhisperWinKwsWake(
            onnx_p,
            threshold=th_p,
            whisper_model_path=str(wh_p),
            device=os.environ.get("HERMES_SPEAKER_KWS_DEVICE", "cuda"),
            compute_type=os.environ.get("HERMES_SPEAKER_KWS_COMPUTE", "int8"),
            offs=offs,
            cooldown_frames=cooldown_frames,
            async_feed=True,
            encode_bs=encode_bs,
        )
        print(
            f"WhisperWinKws KWS enabled: threshold={engine.threshold} offs={engine.offs} "
            f"async_feed=True encode_bs={encode_bs} cooldown_frames={cooldown_frames}",
            flush=True,
        )
        return engine

    if backend == "pyopen_wakeword":
        from pyopen_kws_wake import PyOpenWakeKws
        model_ref = os.environ.get("HERMES_SPEAKER_TFLITE_MODEL", "").strip()
        if not model_ref or model_ref.lower() in {"hey_hermes", "bundled", "default"}:
            model_path = Path(__file__).resolve().parent / "models" / "hey_hermes.tflite"
        else:
            model_path = Path(model_ref).expanduser()
        if not model_path.is_file():
            raise FileNotFoundError(
                f"TFLite model not found at {model_path}. Set HERMES_SPEAKER_TFLITE_MODEL to a .tflite file."
            )
        threshold = float(os.environ.get("HERMES_SPEAKER_KWS_THRESHOLD", "0.6"))
        confirm = int(os.environ.get("HERMES_SPEAKER_KWS_CONFIRM_FRAMES", "3"))
        engine = PyOpenWakeKws(
            model_path=model_path,
            threshold=threshold,
            confirmation_frames=confirm,
            label=os.environ.get("HERMES_SPEAKER_KWS_LABEL", "hey_hermes"),
        )
        print(
            f"pyopen-wakeword KWS enabled: model={model_path.name} threshold={threshold} "
            f"confirm_frames={confirm}",
            flush=True,
        )
        return engine

    if backend == "raven":
        from raven_wake import RavenWake
        template_dir = Path(
            os.environ.get("HERMES_SPEAKER_WAKE_TEMPLATES", str(state_dir() / "wake-templates"))
        ).expanduser()
        engine = RavenWake(
            template_dir,
            probability_threshold=float(os.environ.get("HERMES_SPEAKER_RAVEN_THRESHOLD", "0.5")),
            debug=os.environ.get("HERMES_SPEAKER_AUDIO_DEBUG") == "1",
        )
        print(f"Raven template KWS enabled with {len(engine.templates)} templates", flush=True)
        return engine

    raise RuntimeError(
        f"Unknown HERMES_SPEAKER_KWS_BACKEND={backend!r}; expected whisper_win, pyopen_wakeword, raven or none."
    )


def init_runtime() -> None:
    global TOKEN, LIVE_WHISPER, WHISPER, TTS, _TTS_BACKEND, CACHE, RESULTS
    TOKEN = read_or_create_token(create=True)
    CACHE = state_dir()
    RESULTS = CACHE / "results"
    RESULTS.mkdir(parents=True, exist_ok=True)

    from faster_whisper import WhisperModel
    from tts_backends import build_tts_backend

    print(f"Loading Whisper {LIVE_MODEL} on {LIVE_DEVICE}/{LIVE_COMPUTE}...", flush=True)
    LIVE_WHISPER = WhisperModel(
        LIVE_MODEL,
        device=LIVE_DEVICE,
        compute_type=LIVE_COMPUTE,
        cpu_threads=2,
    )
    WHISPER = LIVE_WHISPER
    tts_kind = (os.environ.get("HERMES_SPEAKER_TTS_BACKEND") or "wilga").strip().lower()
    print(f"Initializing TTS backend: {tts_kind} (recommended default: wilga)...", flush=True)
    _TTS_BACKEND = build_tts_backend()
    TTS = _TTS_BACKEND
    print(f"Speaker audio bridge models ready (HTTP {HTTP_PORT}, wake PCM {PCM_PORT}, TTS={tts_kind})", flush=True)


def main(argv: list[str] | None = None) -> int:
    global WAKE_ENGINE, WAKE_KWS
    import argparse
    parser = argparse.ArgumentParser(description="Hermes L05G speaker audio bridge")
    parser.add_argument("--check-config", action="store_true", help="Print non-secret config summary and exit")
    args = parser.parse_args(argv)

    summary = {
        "bind": SERVER_IP,
        "http_port": HTTP_PORT,
        "pcm_port": PCM_PORT,
        "speaker_notify_port": NOTIFY_PORT,
        "playback_event_port": EVENT_PORT,
        "speaker_ip_set": bool(SPEAKER_IP),
        "state_dir": str(state_dir()),
        "language": LANGUAGE,
        "asr_language": ASR_LANGUAGE,
        "tts_lang": TTS_LANG,
        "voice": VOICE,
        "asr_model": LIVE_MODEL,
        "asr_device": LIVE_DEVICE,
        "asr_compute": LIVE_COMPUTE,
        "tts_backend": (os.environ.get("HERMES_SPEAKER_TTS_BACKEND") or "wilga").strip().lower(),
        "kws_backend": os.environ.get("HERMES_SPEAKER_KWS_BACKEND", "none"),
        "gateway_url": GATEWAY_URL,
        "gateway_session": GW_SESSION_TITLE,
        "gateway_transport": os.environ.get("HERMES_SPEAKER_GATEWAY_TRANSPORT", "runs"),
        "endpoint_mode": os.environ.get("HERMES_SPEAKER_ENDPOINT_MODE", "whisper_last_word"),
        "barge_in_busy": os.environ.get("HERMES_SPEAKER_BARGE_IN_BUSY", "1") != "0",
        "queue_maxsize": max(1, _env_int("HERMES_SPEAKER_QUEUE_MAXSIZE", 1)),
        "cli_session": SESSION,
    }
    if args.check_config:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0

    os.umask(0o077)
    if not SPEAKER_IP:
        print("WARNING: HERMES_SPEAKER_IP is not set; speaker notifications and peer checks are limited.", flush=True)

    init_runtime()
    init_command_queue()
    service_stop = threading.Event()
    start_command_workers(count=1, stop_event=service_stop)
    WAKE_KWS = build_kws_engine()
    WAKE_ENGINE = RealtimeWhisperWake(
        LIVE_WHISPER,
        EVENTS,
        notify_speaker,
        lambda command, audio: submit_voice_command(command, audio, http=False),
        debug_path=(
            CACHE / "realtime-last-window.wav"
            if os.environ.get("HERMES_SPEAKER_AUDIO_DEBUG") == "1"
            else None
        ),
        raven=WAKE_KWS,
        session_seconds=float(os.environ.get("HERMES_SPEAKER_SESSION_SECONDS", "600")),
        end_of_speech_seconds=float(os.environ.get("HERMES_SPEAKER_END_OF_SPEECH_SECONDS", "4")),
        endpoint_mode=os.environ.get("HERMES_SPEAKER_ENDPOINT_MODE") or None,
        language=LANGUAGE,
        on_barge_in=on_voice_barge_in,
    )
    print(
        f"Voice options active: endpoint_mode={WAKE_ENGINE.endpoint_mode} "
        f"silence_ms={int(round(WAKE_ENGINE.whisper_silence_seconds * 1000))} "
        f"vad_guard={WAKE_ENGINE.vad_guard_enabled()} barge_in_busy={WAKE_ENGINE.barge_in_busy} "
        f"barge_in_playing={WAKE_ENGINE.barge_in_playing} "
        f"gateway_transport={os.environ.get('HERMES_SPEAKER_GATEWAY_TRANSPORT', 'runs')} "
        f"min_command_words={WAKE_ENGINE.min_command_words} "
        f"single_word_allowlist={len(WAKE_ENGINE.single_word_commands)}",
        flush=True,
    )
    notify_speaker("IDLE")
    if AUTO_VOLUME_REMOTE:
        threading.Thread(target=auto_volume_worker, args=(service_stop,), daemon=True).start()
    threading.Thread(target=wake_server, args=(service_stop,), daemon=True).start()
    threading.Thread(target=playback_done_server, daemon=True).start()
    print(f"HTTP listening on {SERVER_IP}:{HTTP_PORT}, PCM on {SERVER_IP}:{PCM_PORT}, events on {SERVER_IP}:{EVENT_PORT}", flush=True)
    try:
        _ThreadingHTTPServer((SERVER_IP, HTTP_PORT), Handler).serve_forever()
    except KeyboardInterrupt:
        print("Shutting down bridge", flush=True)
    finally:
        service_stop.set()
        if WAKE_ENGINE is not None:
            WAKE_ENGINE.close()
        if WAKE_KWS is not None and hasattr(WAKE_KWS, "close"):
            WAKE_KWS.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
