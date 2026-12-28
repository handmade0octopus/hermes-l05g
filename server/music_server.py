#!/usr/bin/env python3
"""Local music/radio streaming and separate music/voice volume HTTP API for L05G.

Purpose
-------
Optional companion service for an unlocked Xiaomi L05G speaker. It streams
internet radio presets, custom stream URLs or YouTube audio (resolved with the
external ``yt-dlp`` CLI and decoded by the external ``ffmpeg`` CLI to raw 48 kHz
stereo S16_LE PCM) to the speaker, and exposes an HTTP API for music playback
control and for music-volume vs voice-volume control arbitrated by the speaker's
C++ control daemon. Audio output is delegated to the speaker's own
``music-stream-run.sh`` (``nc | aplay -q -D hw:0,2 -t raw -f S16_LE -r 48000 -c 2``);
this Python process never opens an audio device itself.

HTTP endpoints (ALL require ``Authorization: Bearer <token>`` — no exceptions)
-----------------------------------------------------------------------------
Every route below returns ``401`` JSON ``{"ok": false, "error": "unauthorized"}``
without a valid bearer token (including ``/healthz`` and unknown paths).

Method | Path(s)                                                            | Success | Error codes
-------+--------------------------------------------------------------------+---------+--------------------------
GET    | ``/healthz``                                                       | 200     | 401
GET    | ``/status``, ``/api/status``, ``/api/music/status``                | 200     | 401
POST   | ``/api/status``                                                    | 200     | 401, 400, 413
GET    | ``/api/volumes``, ``/api/volume``                                  | 200     | 401
POST   | ``/api/volume`` (JSON ``target`` + one of ``value``/``action``)     | 200     | 400, 401, 413, 503
POST   | ``/api/play``, ``/api/music/play``                                 | 200     | 400, 401, 413, 500
POST   | ``/api/stop``, ``/api/music/stop``                                 | 200     | 401, 400, 413
POST   | ``/api/pause``, ``/api/music/pause``                               | 200     | 401, 400, 413
POST   | ``/api/resume``, ``/api/music/resume``                             | 200     | 400, 401, 413
POST   | ``/api/next`` (``SERVICE.skip(1)``)                                | 200     | 400, 401, 413
POST   | ``/api/prev`` (``SERVICE.skip(-1)``)                               | 200     | 400, 401, 413
POST   | ``/api/skip``, ``/api/music/skip`` (optional JSON ``delta`` int)    | 200     | 400, 401, 413
POST   | ``/api/voice/pause`` -> ``SERVICE.voice_pause()``                  | 200     | 401, 400, 413
POST   | ``/api/voice/resume`` -> ``SERVICE.voice_resume()``                | 200     | 401, 400, 413

Unknown routes (after auth) return ``404`` ``{"ok": false, "error": "not found"}``.
``POST`` bodies are capped at 64 KiB (``65536`` bytes); larger bodies get ``413``.
Endpoints expecting JSON (``/api/volume``, ``/api/play``) return ``400`` on missing,
malformed or non-object JSON. Other POST routes tolerate an empty body or ``{}``.

Volume API details
------------------
- ``GET /api/volumes`` (and ``GET /api/volume``) is strictly read-only: it never
  changes speaker volume. It reads ``speaker_cmd("STATUS")`` and, when needed for
  voice volume fields, ``speaker_cmd("VOLSTATUS")`` (both via ``music-control.sh``
  on speaker TCP port ``HERMES_MUSIC_CTRL_PORT``, default ``8770``).
  When the speaker is offline it still returns HTTP ``200`` JSON with
  ``speaker_online: false`` and the last known/cached volume values plus a
  read-only ``warning`` string.
- ``POST /api/volume`` accepts ``target`` ``"music"`` or ``"voice"`` and exactly one
  of:
    * ``"value"``: an ``int`` in ``0..100`` (booleans, floats, strings such as
      ``"20"`` and out-of-range numbers are rejected with ``400``). For voice,
      the literal string ``"auto"`` is also accepted (equivalent to ``action``
      ``"auto"``).
    * ``"action"``: ``"up"``, ``"down"``, ``"status"`` or ``"auto"`` (``"auto"`` is
      valid only for ``target: "voice"``). ``"status"`` is read-only.
  Invalid payloads get HTTP ``400`` and send ZERO speaker commands. Valid
  mutating commands send ``MVOL SET n`` / ``MVOL UP`` / ``MVOL DOWN`` for music
  and ``VVOL SET n`` / ``VVOL UP`` / ``VVOL DOWN`` / ``VVOL AUTO`` for voice via
  ``speaker_cmd`` (never writing voice ``manual-volume`` for music, and never
  vice versa). If the speaker is offline or returns an ``error:``/``ERR``
  failure on a mutating command, the response is HTTP ``503`` JSON
  ``{"ok": false, "error": "..."}``.
  Response keys on ``/api/volumes`` and ``/api/volume`` include ``ok``,
  ``speaker_online``, ``source``, ``active_source``, ``music_volume``,
  ``music_active``, ``voice_volume``, ``voice_mode`` (``"AUTO"``/``"MANUAL"``),
  ``voice_auto``, ``manual_volume``, ``auto_target``, ``mode``, ``volume_mode``,
  ``volume_state``, ``voice``, ``muted``, ``dac``, ``music_state``,
  ``paused_by_voice`` (plus ``target``/``message``/``note``/``warning`` where
  applicable).

Speaker TCP control wire format (``speaker_cmd``)
------------------------------------------------
``speaker_cmd(cmd: str, timeout: float = 5.0) -> str`` connects over TCP to
``(_speaker_ip(), _music_ctrl_port())`` (env ``HERMES_SPEAKER_IP`` and
``HERMES_MUSIC_CTRL_PORT``, default port ``8770``). It sends one line
``<token> <cmd>\n`` (e.g. ``"<token> START 20\n"``), then reads the reply until
EOF (or a 0.5 s idle timeout after the first byte, or after the first newline),
and returns the decoded stripped reply string. On socket error/timeout it returns
a string starting with ``"error: "`` (specifically ``"error: <ExceptionClass>"``);
it never raises socket errors to callers and never logs or returns the bearer
token. Calls are serialized with a module lock so concurrent requests cannot
interleave on the speaker's ``nc -l -e music-control.sh`` listener.

PCM protocol and allowlist
--------------------------
Raw little-endian signed 16-bit stereo PCM at 48,000 Hz (S16_LE, 2 channels,
192,000 bytes/second, no framing or header). The speaker runs ``music-stream-run.sh``
which connects via TCP to ``HERMES_MUSIC_PCM_PORT`` (default ``8794``). Only ONE
active PCM client is kept in ``client_sock``: a new allowed client replaces and
closes the previous one cleanly (two sources never interleave PCM). Source IP
allowlist in ``_accept_loop`` (evaluated dynamically per connection):
  * If ``HERMES_SPEAKER_IP`` is non-empty: only connections whose peer IP equals
    ``HERMES_SPEAKER_IP`` are accepted; any other source IP is immediately closed
    with a one-line English warning log and never becomes ``client_sock``.
  * If ``HERMES_SPEAKER_IP`` is empty: only ``127.0.0.1`` is allowed, and a startup
    warning advises setting ``HERMES_SPEAKER_IP``.

Configuration environment variables (all read dynamically at call time)
----------------------------------------------------------------------
``HERMES_MUSIC_HOST``              Bind host for HTTP and PCM (default ``0.0.0.0``).
``HERMES_MUSIC_HTTP_PORT``         HTTP API port (default ``8795``).
``HERMES_MUSIC_PCM_PORT``          PCM TCP listener port (default ``8794``).
``HERMES_SPEAKER_IP``              Speaker IP for TCP control and PCM allowlist (no default).
``HERMES_MUSIC_CTRL_PORT``         Speaker ``music-control.sh`` TCP port (default ``8770``).
``HERMES_MUSIC_TOKEN``             Music HTTP bearer token override (in-memory env).
``HERMES_MUSIC_TOKEN_FILE``        Path to file containing music bearer token.
``HERMES_SPEAKER_TOKEN``           Shared bridge token env (used by ``bridge_config`` fallback).
``HERMES_SPEAKER_TOKEN_FILE``      Shared bridge token file (used by ``bridge_config`` fallback).
``HERMES_SPEAKER_STATE_DIR``       State dir for default token (``<state_dir>/token``).
``HERMES_YTDLP_BIN``              ``yt-dlp`` executable path/name (default ``yt-dlp``).
``HERMES_FFMPEG_BIN``             ``ffmpeg`` executable path/name (default ``ffmpeg``).
``HERMES_NODE_BIN_DIR``           Optional directory with ``node`` added to ``PATH`` for ``yt-dlp``.
``HERMES_MUSIC_DEFERRED_RETRY_SECONDS``  Rate-limit seconds for deferred ``START`` retry (default ``2.0``).
``HERMES_MUSIC_CACHE_DIR``        Optional music cache dir reported by ``audio_cache_dir()``.

Token resolution order (``_token()``)
-------------------------------------
1. Module global ``TOKEN`` if non-empty (tests may ``monkeypatch.setattr(ms, "TOKEN", ...)``).
2. ``HERMES_MUSIC_TOKEN`` environment variable if non-empty (stripped).
3. ``HERMES_MUSIC_TOKEN_FILE`` file content (stripped) if that file exists and is non-empty.
4. ``bridge_config.read_or_create_token(create=True)`` (shared bridge token:
   ``HERMES_SPEAKER_TOKEN``, then ``HERMES_SPEAKER_TOKEN_FILE``, then
   ``state_dir()/token`` auto-created with mode ``0600``).
File and bridge tokens are cached in memory after a non-empty read; env token and
``TOKEN`` are checked first on every call. Nothing is read from disk and no token
file is created at import time.

Security model
--------------
- Every HTTP endpoint requires ``Authorization: Bearer <token>`` compared with
  ``secrets.compare_digest``. The token and full ``Authorization`` header are
  never logged. HTTP request logs contain client IP and request line only.
- PCM TCP port only accepts connections from the configured speaker IP (or
  loopback when unset).
- ``yt-dlp`` and ``ffmpeg`` are executed as subprocess argument lists without a
  shell (``shell=False``), with explicit timeouts on metadata/stream resolution.
- External tool licences and content terms: ``yt-dlp`` is licensed under The
  Unlicense; ``ffmpeg`` is licensed under LGPL or GPL depending on build options.
  Neither tool is bundled with this repository — they are invoked as external
  system executables. Users are solely responsible for respecting the terms of
  service and copyright rules of streaming services for content they choose to play.

Lifecycle and import safety
---------------------------
Importing ``music_server`` binds ZERO sockets, starts ZERO threads, spawns ZERO
subprocesses and reads/writes ZERO token files. ``SERVICE`` is ``None`` until
``main()`` runs (or tests assign it). Create isolated instances with
``MusicService(host="127.0.0.1", port=0)`` and release them with ``close()``,
which sets ``_stop_event``, kills child ``ffmpeg``, closes the current PCM client
socket and listening socket, and joins worker/accept threads with a timeout.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import bridge_config
except ImportError:  # Direct execution or import when server/ is not yet on sys.path
    _HERE = str(Path(__file__).resolve().parent)
    if _HERE not in sys.path:
        sys.path.insert(0, _HERE)
    import bridge_config


TOKEN: str = ""
_TOKEN_CACHE: dict[str, str] = {}
SERVICE: MusicService | None = None

_SPEAKER_CMD_LOCK = threading.Lock()

MAX_BODY_BYTES = 64 * 1024  # 64 KiB
PCM_BYTES_PER_SEC = 48000 * 2 * 2  # 48 kHz, stereo, 16-bit = 192000 B/s
PAUSE_COMPENSATION_SEC = 1.0
URL_TTL_SEC = 4 * 3600 - 300


# ---------------------------------------------------------------------------
# Dynamic environment helpers (never frozen at import time)
# ---------------------------------------------------------------------------

def _http_bind_host() -> str:
    return os.environ.get("HERMES_MUSIC_HOST", "0.0.0.0")


def _server_bind_host() -> str:
    return _http_bind_host()


def _http_port() -> int:
    return int(os.environ.get("HERMES_MUSIC_HTTP_PORT", "8795"))


def _pcm_port() -> int:
    return int(os.environ.get("HERMES_MUSIC_PCM_PORT", "8794"))


def _speaker_ip() -> str:
    return os.environ.get("HERMES_SPEAKER_IP", "").strip()


def _music_ctrl_port() -> int:
    return int(os.environ.get("HERMES_MUSIC_CTRL_PORT", "8770"))


def ytdlp_bin() -> str:
    return os.environ.get("HERMES_YTDLP_BIN", "").strip() or "yt-dlp"


def ffmpeg_bin() -> str:
    return os.environ.get("HERMES_FFMPEG_BIN", "").strip() or "ffmpeg"


def ytdlp_env() -> dict[str, str]:
    """Fresh copy of ``os.environ`` with optional HERMES_NODE_BIN_DIR on PATH."""
    env = dict(os.environ)
    node_dir = os.environ.get("HERMES_NODE_BIN_DIR", "").strip()
    if node_dir:
        env["PATH"] = node_dir + os.pathsep + env.get("PATH", "")
    return env


def audio_cache_dir() -> Path:
    """Optional cache directory (lazy, never created on import)."""
    custom = (
        os.environ.get("HERMES_MUSIC_CACHE_DIR", "").strip()
        or os.environ.get("HERMES_AUDIO_DIR", "").strip()
    )
    if custom:
        return Path(custom).expanduser()
    return bridge_config.state_dir() / "music-cache"


def _token() -> str:
    """Resolve bearer token lazily. Order documented in module docstring.

    ``TOKEN`` global (monkeypatchable in tests) and ``HERMES_MUSIC_TOKEN`` env are
    checked on every call; non-empty file/bridge tokens are cached in memory.
    """
    if TOKEN:
        return TOKEN
    env_tok = os.environ.get("HERMES_MUSIC_TOKEN", "").strip()
    if env_tok:
        return env_tok
    tf = os.environ.get("HERMES_MUSIC_TOKEN_FILE", "").strip()
    if tf:
        path = Path(tf).expanduser()
        key = f"file:{path}"
        if key not in _TOKEN_CACHE:
            try:
                val = path.read_text(encoding="utf-8").strip()
            except OSError:
                val = ""
            if val:
                _TOKEN_CACHE[key] = val
        if key in _TOKEN_CACHE:
            return _TOKEN_CACHE[key]
    if "bridge" not in _TOKEN_CACHE:
        val = bridge_config.read_or_create_token(create=True)
        if val:
            _TOKEN_CACHE["bridge"] = val
    return _TOKEN_CACHE.get("bridge", "")


def _redact(text: str) -> str:
    """Ensure the active bearer token never appears in logs or error strings."""
    try:
        tok = _token()
    except Exception:
        tok = ""
    if tok and text and tok in text:
        return text.replace(tok, "<redacted>")
    return text or ""


def speaker_cmd(cmd: str, timeout: float = 5.0) -> str:
    """Send ``<token> <cmd>\\n`` to speaker ``music-control.sh`` over TCP.

    Returns the stripped reply string, or ``"error: <ExceptionClass>"`` on socket
    error/timeout/empty response. Never logs the token and never raises OSError.
    """
    host = _speaker_ip()
    if not host:
        return "error: speaker IP is not configured (set HERMES_SPEAKER_IP)"
    try:
        port = _music_ctrl_port()
    except ValueError:
        return "error: invalid HERMES_MUSIC_CTRL_PORT"
    with _SPEAKER_CMD_LOCK:
        try:
            with socket.create_connection((host, port), timeout=timeout) as sock:
                sock.settimeout(timeout)
                sock.sendall(f"{_token()} {cmd}\n".encode("utf-8"))
                buf = bytearray()
                while True:
                    try:
                        chunk = sock.recv(4096)
                    except socket.timeout:
                        if buf:
                            break  # short read timeout after first byte: return what arrived
                        raise
                    if not chunk:
                        break  # EOF: music-control.sh exited and closed nc socket
                    buf.extend(chunk)
                    if b"\n" in buf:
                        break
                    # Got first byte(s): subsequent reads use short 0.5s idle timeout.
                    sock.settimeout(min(0.5, max(0.05, float(timeout))))
                text = bytes(buf).decode("utf-8", errors="replace").strip()
                if not text:
                    return "error: empty reply from speaker"
                return _redact(text)
        except OSError as exc:
            print(f"Speaker control command {cmd!r} failed: {type(exc).__name__}", flush=True)
            return f"error: {type(exc).__name__}"


# ---------------------------------------------------------------------------
# Radio presets and lookup (brand names and spoken aliases kept as voice data)
# ---------------------------------------------------------------------------

RADIO_PRESETS = [
    ("Radio ZET", ["radio zet", "zet", "zetka"], "https://r.dcs.redcdn.pl/sc/o2/Eurozet/live/audio.livx?audio=5"),
    ("Radio 357", ["radio 357", "357", "trzysta piecdziesiat siedem", "trzysta 57", "three fifty seven"], "https://stream.radio357.pl/"),
    ("RMF FM", ["rmf", "rmf fm", "radio rmf"], "http://31.192.216.8/rmf_fm"),
    ("RMF Classic", ["rmf classic", "klasyk rmf"], "http://31.192.216.8/RMFCLASSIC48"),
    ("Radio Jedynka", ["jedynka", "jedynkę", "jedynke", "radio jedynka", "pr1", "polskie radio jedynka", "pierwszy program", "polish radio 1"], "http://stream3.polskieradio.pl:8080/;.mp3"),
    ("Radio Trójka", ["trojka", "trójka", "trójkę", "trojke", "radio trojka", "radio trójka", "pr3", "polskie radio trójka", "trzy", "polish radio 3"], "https://stream13.polskieradio.pl/pr3/pr3.sdp/playlist.m3u8"),
    ("Radio Czwórka", ["czworka", "czwórka", "czwórke", "czworke", "radio czworka", "radio czwórka", "pr4", "polskie radio czwórka", "polish radio 4"], "https://stream14.polskieradio.pl/pr4/pr4.sdp/playlist.m3u8"),
    ("Radio Nowy Świat", ["nowy swiat", "nowy świat", "radio nowy swiat", "radio nowy świat"], "https://stream.nowyswiat.online/mp3"),
    ("Radio Eska", ["eska", "eska fm", "radio eska"], "https://waw.ic.smcdn.pl/2380-1.mp3"),
    ("Radio Eska Rock", ["eska rock", "radio eska rock"], "http://n05-eu2.rcs.revma.com/1nnezw8qz7zuv"),
    ("Złote Przeboje", ["zlote przeboje", "złote przeboje", "radio zlote przeboje", "radio złote przeboje"], "https://radiostream.pl/tuba9-1.mp3"),
    ("Meloradio", ["meloradio", "melo radio"], "https://r.dcs.redcdn.pl/sc/o2/Eurozet/live/meloradio.livx?audio=5"),
    ("Radio Wnet", ["wnet", "radio wnet", "radio wnęt", "wnęt"], "http://audio.radiownet.pl:8000/stream"),
    ("Antyradio", ["antyradio", "antyradio fm"], "https://n-4-4.dcs.redcdn.pl/sc/o2/Eurozet/live/antyradio.livx"),
    ("Radio Plus", ["radio plus", "plus fm"], "https://pl02.cdn.eurozet.pl/plu-waw.mp3?redirected=02"),
    ("VOX FM", ["vox", "vox fm", "radio vox"], "http://ic1.smcdn.pl/3990-1.mp3"),
    ("Polskie Radio 24", ["radio 24", "polskie radio 24", "pr24", "polish radio 24"], "http://stream3.polskieradio.pl:8080/;.mp3"),
]


def norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", (text or "").lower())
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def match_preset_radio(query: str) -> tuple[str, str] | None:
    """Local-only preset match (never performs network requests)."""
    nq = norm(query)
    if not nq:
        return None
    best = None
    for name, aliases, url in RADIO_PRESETS:
        for alias in aliases:
            na = norm(alias)
            if not na:
                continue
            if nq == na:
                return name, url
            if na in nq and (best is None or len(na) > len(best[0])):
                best = (na, name, url)
    if best:
        return best[1], best[2]
    return None


def find_radio(query: str) -> tuple[str, str] | None:
    """Find a radio station by preset alias or via radio-browser.info fallback."""
    hit = match_preset_radio(query)
    if hit is not None:
        return hit
    if not (query or "").strip():
        return None
    try:
        params = urllib.parse.urlencode({
            "name": query, "countrycode": "PL", "order": "votes",
            "reverse": "true", "limit": 1, "hidebroken": "true",
        })
        req = urllib.request.Request(
            "https://de1.api.radio-browser.info/json/stations/search?" + params,
            headers={"User-Agent": "hermes-l05g-music/1.0"},
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if data and data[0].get("url_resolved"):
            return data[0].get("name") or query, data[0]["url_resolved"]
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# Volume and speaker status parsing helpers
# ---------------------------------------------------------------------------

class SpeakerUnavailableError(RuntimeError):
    """Speaker did not accept a volume command (offline, timeout or ERR)."""


def parse_daemon_status(line: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for tok in (line or "").split():
        if "=" in tok:
            key, val = tok.split("=", 1)
            if key:
                out[key] = val
    return out


def _is_speaker_error(resp: str | None) -> bool:
    s = (resp or "").strip()
    if not s:
        return True
    low = s.lower()
    return low.startswith("error:") or low.startswith("err ") or low == "err"


def _to_int(value, default):
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _to_flag(value, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


# ---------------------------------------------------------------------------
# External tool subprocess helpers (yt-dlp CLI, ffmpeg CLI)
# ---------------------------------------------------------------------------

def ytdlp_json(target: str, timeout: float = 50.0) -> dict:
    cmd = [
        ytdlp_bin(), "--no-warnings", "--no-progress", "--js-runtimes", "node",
        "--flat-playlist", "-J", target,
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout,
            env=ytdlp_env(), check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("yt-dlp metadata request timed out") from exc
    except OSError as exc:
        raise RuntimeError(f"Could not run yt-dlp ({ytdlp_bin()}): {exc}") from exc
    if proc.returncode != 0:
        detail = _redact((proc.stderr or "").strip()[-400:])
        raise RuntimeError(f"yt-dlp failed (exit {proc.returncode}): {detail}")
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("yt-dlp returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise RuntimeError("yt-dlp returned unexpected metadata format")
    return data


def resolve_youtube_stream(track: dict, timeout: float = 40.0) -> str:
    now = time.time()
    if track.get("stream_url") and now - track.get("stream_exp", 0) < URL_TTL_SEC:
        return track["stream_url"]
    url = track.get("url") or f"https://www.youtube.com/watch?v={track['video_id']}"
    cmd = [
        ytdlp_bin(), "--no-warnings", "--no-progress", "--js-runtimes", "node",
        "--no-playlist", "-f", "bestaudio/best", "--print", "urls", url,
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout,
            env=ytdlp_env(), check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("yt-dlp stream URL resolution timed out") from exc
    except OSError as exc:
        raise RuntimeError(f"Could not run yt-dlp ({ytdlp_bin()}): {exc}") from exc
    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    if proc.returncode != 0 or not lines:
        detail = _redact((proc.stderr or "").strip()[-300:])
        raise RuntimeError(f"Could not resolve YouTube audio stream: {detail or 'no stream URL returned'}")
    track["stream_url"] = lines[-1]
    track["stream_exp"] = now
    return track["stream_url"]


# ---------------------------------------------------------------------------
# Music streaming service
# ---------------------------------------------------------------------------

def _default_deferred_retry() -> float:
    raw = os.environ.get("HERMES_MUSIC_DEFERRED_RETRY_SECONDS", "2.0")
    try:
        val = float(raw)
        return val if val >= 0 else 2.0
    except ValueError:
        return 2.0


class MusicService:
    """Music streaming and volume arbitration service.

    Binds the PCM listener on ``host``/``port`` (defaults from ``HERMES_MUSIC_HOST``
    and ``HERMES_MUSIC_PCM_PORT``), starts daemon ``_accept_loop`` and ``_worker_loop``
    threads, and stops cleanly via ``close()``.
    """

    def __init__(self, host: str | None = None, port: int | None = None):
        self.lock = threading.RLock()
        self.state = "stopped"  # stopped | playing | paused
        self.queue: list[dict] = []
        self.queue_idx = 0
        self.position = 0.0
        self.generation = 0
        self.paused_by_voice = False
        self.paused_gen = -1
        # Deferred START ("ok deferred voice=1 ...") is pending until voice ends;
        # distinct from paused_by_voice (which blocks worker retries).
        self.deferred_start = False
        self.deferred_retry_interval = _default_deferred_retry()
        self._last_deferred_retry = 0.0
        self._stop_event = threading.Event()
        self._close_lock = threading.Lock()
        self._closed = False
        self.session_id = ""
        self.proc: subprocess.Popen | None = None
        self.client_sock: socket.socket | None = None
        self.last_error = ""
        self.started_at = time.monotonic()
        self.host = _http_bind_host() if host is None else host
        self.port = _pcm_port() if port is None else port
        self.volume_cache: dict = {
            "music_volume": 20,
            "voice_volume": None,
            "manual_volume": None,
            "auto_target": None,
            "voice_mode": None,
        }

        self.pcm_server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self.pcm_server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.pcm_server.bind((self.host, self.port))
            self.pcm_server.listen(4)
            self.pcm_server.settimeout(0.5)
            self.pcm_port = self.pcm_server.getsockname()[1]
        except BaseException:
            self.pcm_server.close()
            raise

        self._accept_thread = threading.Thread(
            target=self._accept_loop, name="hermes-music-accept", daemon=True,
        )
        self._worker_thread = threading.Thread(
            target=self._worker_loop, name="hermes-music-worker", daemon=True,
        )
        self._threads = (self._accept_thread, self._worker_thread)
        self._accept_thread.start()
        self._worker_thread.start()
        if not _speaker_ip():
            print(
                "WARNING: HERMES_SPEAKER_IP is not set; PCM connections are restricted to 127.0.0.1 only. "
                "Set HERMES_SPEAKER_IP to your speaker's IP address.",
                flush=True,
            )

    def close(self) -> None:
        """Stop threads, kill ffmpeg and close sockets. Idempotent and thread-safe."""
        with self._close_lock:
            if self._closed:
                # Still best-effort join in case a previous close timed out.
                self._stop_event.set()
                threads = self._threads
            else:
                self._closed = True
                self._stop_event.set()
                self._kill_proc()
                self._close_client()
                try:
                    self.pcm_server.close()
                except OSError:
                    pass
                threads = self._threads
        for t in threads:
            if t is not threading.current_thread():
                t.join(timeout=2.0)

    def _note_start_response(
        self, resp: str, session_id: str | None = None, generation: int | None = None,
    ) -> bool:
        """Track ``ok deferred ...`` vs normal/error ``START`` replies safely.

        Returns True when ``resp`` is a deferred start acknowledgement. Ignores
        replies whose ``session_id``/``generation`` no longer match current session
        (so a late reply after ``stop()``/``pause()``/new ``play()`` never corrupts
        state). ``"ok deferred"`` sets ``deferred_start=True`` and keeps
        ``paused_by_voice=False`` so worker retries continue; other non-error
        non-empty replies clear ``deferred_start``; ``error:`` replies leave the
        deferred flag unchanged.
        """
        resp = (resp or "").strip()
        is_deferred = resp.lower().startswith("ok deferred")
        with self.lock:
            if session_id is not None and session_id != self.session_id:
                return is_deferred
            if generation is not None and generation != self.generation:
                return is_deferred
            if is_deferred:
                self.deferred_start = True
                self.paused_by_voice = False
            elif resp and not _is_speaker_error(resp):
                self.deferred_start = False
        if is_deferred:
            print(f"Speaker music START deferred until voice ends: {_redact(resp)[:120]}", flush=True)
        return is_deferred

    # --- PCM client socket management ---
    def _pcm_peer_allowed(self, peer_ip: str) -> bool:
        speaker_ip = _speaker_ip()
        if speaker_ip:
            return peer_ip == speaker_ip
        return peer_ip == "127.0.0.1"

    def _accept_loop(self):
        while not self._stop_event.is_set():
            try:
                conn, addr = self.pcm_server.accept()
            except socket.timeout:
                continue
            except OSError:
                if self._stop_event.is_set():
                    return
                self._stop_event.wait(0.1)
                continue
            if self._stop_event.is_set():
                try:
                    conn.close()
                except OSError:
                    pass
                return
            peer_ip = addr[0] if addr else ""
            if not self._pcm_peer_allowed(peer_ip):
                expected = _speaker_ip() or "127.0.0.1"
                print(f"Rejected PCM connection from {peer_ip} (allowed source IP: {expected})", flush=True)
                try:
                    conn.close()
                except OSError:
                    pass
                continue
            try:
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                conn.settimeout(15.0)
            except OSError:
                pass
            old = None
            with self.lock:
                if self._stop_event.is_set():
                    try:
                        conn.close()
                    except OSError:
                        pass
                    return
                old = self.client_sock
                self.client_sock = conn
                if self.state == "playing":
                    # Real stream socket attached: state flags are consistent now.
                    self.paused_by_voice = False
                    self.deferred_start = False
            if old is not None and old is not conn:
                try:
                    old.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    old.close()
                except OSError:
                    pass
            print(f"Speaker PCM client connected from {peer_ip}", flush=True)

    def _close_client(self, expected_sock: socket.socket | None = None):
        with self.lock:
            c = self.client_sock
            if expected_sock is not None and c is not expected_sock:
                return
            self.client_sock = None
        if c is not None:
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                c.close()
            except OSError:
                pass

    @staticmethod
    def _terminate_popen(p: subprocess.Popen | None) -> None:
        if p is None:
            return
        try:
            if p.poll() is None:
                p.terminate()
        except Exception:
            pass
        try:
            p.wait(timeout=1.5)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
            try:
                p.wait(timeout=2.0)
            except Exception:
                pass
        for name in ("stdout", "stderr"):
            stream = getattr(p, name, None)
            if stream is not None and hasattr(stream, "close"):
                try:
                    stream.close()
                except Exception:
                    pass

    def _kill_proc(self, expected_proc: subprocess.Popen | None = None):
        with self.lock:
            p = self.proc
            if expected_proc is not None and p is not expected_proc:
                return
            self.proc = None
        self._terminate_popen(p)

    def _stop_output(self, hard_stop_speaker: bool = True, speaker_stop: str = "STOP"):
        self._kill_proc()
        self._close_client()
        if hard_stop_speaker:
            speaker_cmd(speaker_stop)

    # --- ffmpeg worker ---
    def _current_track(self) -> dict | None:
        with self.lock:
            if not self.queue or not (0 <= self.queue_idx < len(self.queue)):
                return None
            return self.queue[self.queue_idx]

    def _spawn_ffmpeg(self, track: dict, offset: float) -> subprocess.Popen:
        if self._stop_event.is_set():
            raise RuntimeError("Music service is shutting down")
        kind = track["kind"]
        if kind == "youtube":
            stream = resolve_youtube_stream(track)
        else:
            stream = track["url"]
        cmd = [
            ffmpeg_bin(), "-nostdin", "-hide_banner", "-loglevel", "error",
            "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
        ]
        if kind != "radio" and not track.get("is_live") and offset > 0.5:
            cmd += ["-ss", f"{offset:.3f}"]
        cmd += [
            "-i", stream, "-vn", "-f", "s16le", "-acodec", "pcm_s16le",
            "-ar", "48000", "-ac", "2", "pipe:1",
        ]
        # stderr -> DEVNULL so a chatty network stream can never fill a pipe and stall ffmpeg.
        return subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, bufsize=0,
        )

    def _worker_loop(self):
        while not self._stop_event.is_set():
            do_start_retry = False
            retry_sid = ""
            retry_gen = -1
            with self.lock:
                ready = self.state == "playing" and self.client_sock is not None and self._current_track() is not None
                sid = self.session_id
                gen = self.generation
                if not ready:
                    now_m = time.monotonic()
                    if (
                        self.state == "playing"
                        and self.client_sock is None
                        and not self.paused_by_voice
                        and self._current_track() is not None
                        and now_m - self._last_deferred_retry >= self.deferred_retry_interval
                    ):
                        self._last_deferred_retry = now_m
                        do_start_retry = True
                        retry_sid = self.session_id
                        retry_gen = self.generation
            if self._stop_event.is_set():
                break
            if not ready:
                if do_start_retry and not self._stop_event.is_set():
                    # Rate-limited deferred/unconnected START retry (resilient to lost
                    # responses or local resume races). Session/generation-checked on reply.
                    resp = speaker_cmd("START")
                    self._note_start_response(resp, retry_sid, retry_gen)
                self._stop_event.wait(0.1)
                continue

            track = self._current_track()
            if track is None:
                self._stop_event.wait(0.2)
                continue
            offset = self.position if (track["kind"] != "radio" and not track.get("is_live")) else 0.0
            if self._stop_event.is_set():
                break
            try:
                proc = self._spawn_ffmpeg(track, offset)
            except Exception as exc:
                with self.lock:
                    self.last_error = _redact(str(exc))
                print(f"ffmpeg start error: {_redact(str(exc))}", flush=True)
                self._stop_event.wait(2.0)
                continue

            with self.lock:
                if self._stop_event.is_set() or self.session_id != sid or self.state != "playing":
                    stale_proc = proc
                    self.proc = None
                    proc = None
                else:
                    self.proc = proc
                    stale_proc = None
            if stale_proc is not None:
                self._terminate_popen(stale_proc)
                continue

            print(f"Playing [{track['kind']}]: {track['title']} (offset {offset:.1f}s)", flush=True)

            natural_end = False
            broken_client = False
            last_sock: socket.socket | None = None
            try:
                out = proc.stdout
                assert out is not None
                # Stop pumping on voice_pause too: voice_pause keeps state='playing' and the
                # same session_id and only sets paused_by_voice=True (while calling _stop_output
                # outside the lock). Without checking paused_by_voice the pump kept draining
                # buffered chunks and advancing position after pause compensation.
                while not self._stop_event.is_set() and not self.paused_by_voice:
                    chunk = out.read(8192)
                    if self._stop_event.is_set() or self.paused_by_voice:
                        break
                    if not chunk:
                        natural_end = True
                        break
                    with self.lock:
                        if (self.session_id != sid or self.state != "playing"
                                or self.paused_by_voice or self._stop_event.is_set()):
                            break
                        sock = self.client_sock
                    last_sock = sock
                    if sock is None:
                        broken_client = True
                        break
                    try:
                        sock.sendall(chunk)
                    except OSError:
                        broken_client = True
                        break
                    if track["kind"] != "radio" and not track.get("is_live"):
                        with self.lock:
                            if (self.session_id == sid and self.state == "playing"
                                    and not self.paused_by_voice):
                                self.position += len(chunk) / PCM_BYTES_PER_SEC
            except Exception as exc:
                print(f"Stream pump exception: {_redact(str(exc))}", flush=True)
            finally:
                self._kill_proc(expected_proc=proc)

            if self._stop_event.is_set():
                break

            if broken_client:
                if last_sock is not None:
                    self._close_client(last_sock)
                # Keep state="playing"; if speaker did not start a new connection
                # itself (and pause was not voice-triggered), start it again.
                with self.lock:
                    still_wanted = self.state == "playing" and self.session_id == sid and self.client_sock is None
                    by_voice = self.paused_by_voice
                if still_wanted and not by_voice:
                    self._stop_event.wait(1.0)
                    with self.lock:
                        reconnect = (
                            not self._stop_event.is_set()
                            and self.state == "playing" and self.session_id == sid
                            and self.client_sock is None and not self.paused_by_voice
                        )
                    if reconnect:
                        resp = speaker_cmd("START")
                        self._note_start_response(resp, sid, gen)
                continue

            with self.lock:
                still_current = self.session_id == sid and self.state == "playing"
                by_voice = self.paused_by_voice
            if not still_current:
                continue
            if by_voice:
                # voice_pause killed our ffmpeg while keeping state="playing" and
                # the same session_id: pipe EOF is a voice interruption, not natural
                # end. Never advance queue_idx or reset position here.
                continue

            if natural_end:
                kind = track["kind"]
                if kind == "radio" or track.get("is_live"):
                    print(f"Live stream ended ({track['title']}); reconnecting in 2s", flush=True)
                    self._stop_event.wait(2.0)
                else:
                    with self.lock:
                        if self.queue and self.session_id == sid and self.state == "playing":
                            self.queue_idx = (self.queue_idx + 1) % len(self.queue)
                            self.position = 0.0
                            nxt = self.queue[self.queue_idx]
                        else:
                            nxt = None
                    print(f"Track ended; advancing to {(nxt or {}).get('title')}", flush=True)
            else:
                print(f"ffmpeg ended early for {track['title']}; retrying after 2s", flush=True)
                track.pop("stream_url", None)
                self._stop_event.wait(2.0)

    # --- public playback actions ---
    def status(self) -> dict:
        with self.lock:
            cur = self._current_track()
            return {
                "ok": True,
                "state": self.state,
                "track": ({"title": cur["title"], "kind": cur["kind"], "position": round(self.position, 1),
                           "duration": cur.get("duration")} if cur else None),
                "queue_length": len(self.queue),
                "queue_index": self.queue_idx,
                "queue_titles": [t["title"] for t in self.queue[:10]],
                "paused_by_voice": self.paused_by_voice,
                "deferred_start": self.deferred_start,
                "speaker_client_connected": self.client_sock is not None,
                "generation": self.generation,
                "session_id": self.session_id,
                "last_error": self.last_error,
            }

    def play(self, source: str, query: str, count: int = 5) -> dict:
        if not isinstance(source, str):
            raise ValueError("source must be a string: 'radio', 'youtube' or 'url'")
        if not isinstance(query, str):
            raise ValueError("query must be a string")
        if isinstance(count, bool) or not isinstance(count, int):
            raise ValueError("count must be an integer")
        source = source.lower().strip()
        query = query.strip()
        if not query:
            raise ValueError("query must not be empty")
        if source == "auto":
            if query.startswith(("http://", "https://")):
                source = "url"
            elif match_preset_radio(query) is not None:
                source = "radio"
            else:
                source = "youtube"

        tracks: list[dict] = []
        if source == "radio":
            hit = find_radio(query)
            if not hit:
                raise ValueError(f"Radio station not found for '{query}'. Try another station name or a stream URL.")
            name, url = hit
            tracks = [{"kind": "radio", "title": name, "url": url, "is_live": True}]
            count = 1
        elif source == "url":
            if not query.startswith(("http://", "https://")):
                raise ValueError("Stream URL must start with http:// or https://")
            tracks = [{"kind": "url", "title": query, "url": query, "is_live": False}]
            count = 1
        elif source in ("youtube", "yt"):
            source = "youtube"
            is_url = query.startswith(("http://", "https://"))
            search_n = max(1, min(count, 15))
            target = query if is_url else f"ytsearch{search_n}:{query}"
            data = ytdlp_json(target, timeout=50)
            entries = data.get("entries")
            if entries is None:
                entries = [data]
            for e in entries:
                if not e or not isinstance(e, dict):
                    continue
                vid = e.get("id")
                u = e.get("url")
                if u and str(u).startswith("http"):
                    page_url = str(u)
                    vid = vid or ""
                elif vid:
                    page_url = f"https://www.youtube.com/watch?v={vid}"
                else:
                    continue
                if e.get("live_status") in ("is_upcoming", "post_live"):
                    continue
                tracks.append({
                    "kind": "youtube",
                    "title": e.get("title") or vid or "YouTube",
                    "video_id": vid or "",
                    "url": page_url,
                    "duration": e.get("duration"),
                    "is_live": e.get("live_status") == "is_live",
                })
            if not tracks:
                raise ValueError(f"No YouTube tracks found for '{query}'.")
            # Resolve first track stream before reporting success.
            resolve_youtube_stream(tracks[0])
            count = len(tracks)
        else:
            raise ValueError(f"Unknown source '{source}': use 'youtube', 'radio' or 'url'.")

        self._kill_proc()
        with self.lock:
            fresh_from_stopped = self.state == "stopped"
            self.queue = tracks
            self.queue_idx = 0
            self.position = 0.0
            self.state = "playing"
            self.paused_by_voice = False
            self.deferred_start = False
            self.generation += 1
            self.session_id = uuid.uuid4().hex
            sid_new, gen_new = self.session_id, self.generation
            self.last_error = ""
        # Fresh session from stopped always starts quietly at safe level 20;
        # switching source mid-session keeps the music level chosen by the user.
        resp = speaker_cmd("START 20" if fresh_from_stopped else "START")
        self._note_start_response(resp, sid_new, gen_new)
        if resp.startswith("error:"):
            self.last_error = _redact(resp)
            self._close_client()
            # Worker will keep retrying START (rate-limited) once speaker is reachable.
        first = tracks[0]["title"]
        if source == "youtube" and len(tracks) > 1:
            msg = f"Playing on speaker: {first} (queue of {len(tracks)} YouTube tracks)"
        else:
            msg = f"Playing on speaker: {first}"
        out = self.status()
        out["message"] = msg
        return out

    def stop(self) -> dict:
        # Mark stopped and invalidate session/generation BEFORE speaking to speaker
        # so no concurrent voice_resume or worker retry can resurrect playback.
        with self.lock:
            self.state = "stopped"
            self.queue = []
            self.queue_idx = 0
            self.position = 0.0
            self.paused_by_voice = False
            self.deferred_start = False
            self.generation += 1
            self.session_id = uuid.uuid4().hex
        self._stop_output(hard_stop_speaker=True, speaker_stop="STOP")
        out = self.status()
        out["message"] = "Music stopped on speaker"
        return out

    def pause(self) -> dict:
        with self.lock:
            cur = self._current_track()
            if self.state == "playing" and cur and cur["kind"] != "radio" and not cur.get("is_live"):
                self.position = max(0.0, self.position - PAUSE_COMPENSATION_SEC)
            self.state = "paused"
            self.paused_by_voice = False
            self.deferred_start = False
            self.generation += 1
            self.session_id = uuid.uuid4().hex
        self._stop_output(hard_stop_speaker=True, speaker_stop="STOP")
        out = self.status()
        out["message"] = "Music paused"
        return out

    def resume(self) -> dict:
        with self.lock:
            if not self.queue:
                raise ValueError("There is no paused track to resume.")
            self.state = "playing"
            self.paused_by_voice = False
            self.deferred_start = False
            self.generation += 1
            self.session_id = uuid.uuid4().hex
            sid, gen = self.session_id, self.generation
        resp = speaker_cmd("START")
        self._note_start_response(resp, sid, gen)
        out = self.status()
        title = out["track"]["title"] if out["track"] else "music"
        out["message"] = f"Resuming: {title}"
        return out

    def skip(self, delta: int = 1) -> dict:
        if isinstance(delta, bool) or not isinstance(delta, int):
            raise ValueError("delta must be an integer")
        with self.lock:
            if not self.queue:
                raise ValueError("Playback queue is empty.")
            self.queue_idx = (self.queue_idx + delta) % len(self.queue)
            self.position = 0.0
            self.state = "playing"
            self.paused_by_voice = False
            self.deferred_start = False
            self.generation += 1
            self.session_id = uuid.uuid4().hex
            sid, gen = self.session_id, self.generation
            t = self.queue[self.queue_idx]
        try:
            if t["kind"] == "youtube":
                resolve_youtube_stream(t)
        except Exception as exc:
            raise ValueError(f"Could not play next track: {_redact(str(exc))}") from exc
        with self.lock:
            has_client = self.client_sock is not None
        self._kill_proc()
        if not has_client:
            resp = speaker_cmd("START")
            self._note_start_response(resp, sid, gen)
        out = self.status()
        out["message"] = f"Now playing: {t['title']}"
        return out

    def voice_pause(self) -> dict:
        should_act = False
        with self.lock:
            if self.state == "playing":
                if not self.paused_by_voice:
                    self.paused_by_voice = True
                    self.paused_gen = self.generation
                    cur = self._current_track()
                    if cur and cur["kind"] != "radio" and not cur.get("is_live"):
                        self.position = max(0.0, self.position - PAUSE_COMPENSATION_SEC)
                should_act = True
        if should_act:
            # VOICE_STOP kills the speaker's music stream without clearing
            # music_active/music-volume in the daemon and without clearing the
            # speaker's deferred marker.
            self._stop_output(hard_stop_speaker=True, speaker_stop="VOICE_STOP")
        return {"ok": True, "paused_for_voice": should_act, "state": self.state}

    def voice_resume(self) -> dict:
        should_start = False
        was_deferred = False
        sid, gen = "", -1
        with self.lock:
            if self.state == "playing" and self.queue:
                was_deferred = self.deferred_start
                if self.paused_by_voice and self.generation == self.paused_gen:
                    self.paused_by_voice = False
                    should_start = True
                elif self.deferred_start or (self.client_sock is None and not self.paused_by_voice):
                    # Deferred start (or playing session with no stream socket yet):
                    # ensure START is sent once voice ended, without relying solely
                    # on paused_by_voice. START on speaker is idempotent.
                    self.paused_by_voice = False
                    should_start = True
                sid, gen = self.session_id, self.generation
        if should_start:
            resp = speaker_cmd("START")
            self._note_start_response(resp, sid, gen)
        return {
            "ok": True,
            "resumed_after_voice": should_start,
            "was_deferred": was_deferred,
            "deferred_start": self.deferred_start,
            "state": self.state,
        }

    # --- volume API (music volume vs voice volume arbitrated on speaker) ---
    def _volumes_payload(self, st: dict, online: bool) -> dict:
        mode_raw = st.get("mode", st.get("volume_state", "AUTO"))
        mode = "AUTO" if str(mode_raw).strip().upper() == "AUTO" else str(mode_raw)
        vm_raw = str(st.get("voice_mode") or "").strip().upper()
        if vm_raw not in ("AUTO", "MANUAL"):
            vm_raw = "AUTO" if mode == "AUTO" else "MANUAL"
        voice_mode = vm_raw
        voice_auto = voice_mode == "AUTO"
        auto_target = _to_int(st.get("auto_target"), 50)
        manual_volume = _to_int(st.get("manual_volume"), 60)
        voice_volume = _to_int(st.get("voice_volume"), auto_target if voice_auto else manual_volume)
        music_volume = _to_int(st.get("music_volume"), 20)
        music_active = _to_flag(st.get("music_active"), self.state == "playing" and not self.paused_by_voice)
        source = st.get("source") or ("VOICE" if _to_flag(st.get("voice")) else ("MUSIC" if music_active else "IDLE"))
        with self.lock:
            return {
                "ok": True,
                "speaker_online": bool(online),
                "source": source,
                "active_source": source,
                "music_volume": music_volume,
                "music_active": music_active,
                "voice_volume": voice_volume,
                "voice_mode": voice_mode,
                "voice_auto": voice_auto,
                "manual_volume": manual_volume,
                "auto_target": auto_target,
                "mode": mode,
                "volume_mode": voice_mode,
                "volume_state": mode,
                "voice": _to_flag(st.get("voice")),
                "muted": _to_flag(st.get("muted")),
                "dac": _to_int(st.get("dac"), None),
                "music_state": self.state,
                "paused_by_voice": self.paused_by_voice,
            }

    def _remember_volumes(self, payload: dict):
        if not payload.get("speaker_online"):
            return
        self.volume_cache = {
            "music_volume": payload.get("music_volume"),
            "voice_volume": payload.get("voice_volume"),
            "manual_volume": payload.get("manual_volume"),
            "auto_target": payload.get("auto_target"),
            "voice_mode": payload.get("voice_mode"),
        }

    def _offline_volumes_payload(self) -> dict:
        with self.lock:
            cached = dict(self.volume_cache)
            music_playing = self.state == "playing" and not self.paused_by_voice
        vmode = cached["voice_mode"] or "AUTO"
        mvol_manual = cached["manual_volume"] if cached["manual_volume"] is not None else 60
        atarget = cached["auto_target"] if cached["auto_target"] is not None else 50
        st = {
            "mode": "AUTO" if vmode == "AUTO" else str(mvol_manual),
            "voice_mode": vmode,
            "music_volume": cached["music_volume"] if cached["music_volume"] is not None else 20,
            "voice_volume": cached["voice_volume"] if cached["voice_volume"] is not None else (atarget if vmode == "AUTO" else mvol_manual),
            "manual_volume": mvol_manual,
            "auto_target": atarget,
            "source": "MUSIC" if music_playing else "IDLE",
            "music_active": "1" if music_playing else "0",
            "voice": "0",
        }
        payload = self._volumes_payload(st, online=False)
        payload["music_active"] = music_playing
        payload["voice"] = False
        payload["source"] = "MUSIC" if music_playing else "IDLE"
        payload["active_source"] = payload["source"]
        payload["warning"] = "Speaker is offline; showing last known or default volume levels."
        return payload

    def get_volumes(self) -> dict:
        """Read-only volume status. Never changes speaker volume."""
        st: dict[str, str] = {}
        online = False
        raw_status = speaker_cmd("STATUS")
        if not _is_speaker_error(raw_status):
            st = parse_daemon_status(raw_status)
            online = True
            if "voice_mode" not in st and "manual_volume" not in st and "voice_volume" not in st:
                # music-control.sh STATUS has music_volume/source/voice/aplay_alive;
                # enrich voice/manual/AUTO fields from daemon VOLSTATUS when available.
                raw_vs = speaker_cmd("VOLSTATUS")
                if not _is_speaker_error(raw_vs):
                    daemon_st = parse_daemon_status(raw_vs)
                    merged = dict(daemon_st)
                    merged.update(st)
                    if "mode" in daemon_st and "mode" not in st:
                        merged["mode"] = daemon_st["mode"]
                    st = merged
        else:
            raw_vs = speaker_cmd("VOLSTATUS")
            if not _is_speaker_error(raw_vs):
                st = parse_daemon_status(raw_vs)
                online = True

        if not online:
            return self._offline_volumes_payload()
        payload = self._volumes_payload(st, online=True)
        self._remember_volumes(payload)
        return payload

    @staticmethod
    def _parse_volume_value(value, target: str) -> int | str:
        if isinstance(value, str):
            if value.strip().lower() == "auto" and target == "voice":
                return "auto"
            raise ValueError("'value' must be an integer from 0 to 100 (not a string).")
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("'value' must be an integer from 0 to 100.")
        if value < 0 or value > 100:
            raise ValueError("'value' must be in the range 0..100.")
        return value

    def set_volume(self, body: dict) -> dict:
        if not isinstance(body, dict):
            raise ValueError("Request body must be a JSON object.")
        raw_target = body.get("target")
        if not isinstance(raw_target, str):
            raise ValueError("Provide 'target': 'music' or 'voice'.")
        target = raw_target.strip().lower()
        if target not in ("music", "voice"):
            raise ValueError("Unknown target: use 'music' or 'voice'.")

        has_value = "value" in body
        has_action = "action" in body
        if has_value and has_action:
            raise ValueError("Provide only one of 'value' or 'action', not both.")
        if not has_value and not has_action:
            raise ValueError("Provide 'value' (0..100) or 'action' ('up', 'down', 'status').")

        if has_action:
            act_raw = body["action"]
            if not isinstance(act_raw, str):
                raise ValueError("'action' must be a string: 'up', 'down', 'status' or 'auto'.")
            action = act_raw.strip().lower()
            if action not in ("up", "down", "status", "auto"):
                raise ValueError("Unknown action: use 'up', 'down', 'status' or 'auto'.")
            if action == "auto" and target != "voice":
                raise ValueError("AUTO mode applies only to voice volume ('voice'), not music volume.")
            op = ("action", action)
        else:
            op = ("value", self._parse_volume_value(body["value"], target))

        if op[0] == "action" and op[1] == "status":
            out = self.get_volumes()
            out["target"] = target
            out["message"] = "Read current volume settings."
            return out

        kind, val = op
        if target == "music":
            if kind == "value":
                cmd_8770 = f"MVOL SET {int(val)}"
            elif val == "up":
                cmd_8770 = "MVOL UP"
            else:
                cmd_8770 = "MVOL DOWN"
        else:
            if (kind == "value" and val == "auto") or (kind == "action" and val == "auto"):
                cmd_8770 = "VVOL AUTO"
            elif kind == "value":
                cmd_8770 = f"VVOL SET {int(val)}"
            elif val == "up":
                cmd_8770 = "VVOL UP"
            else:
                cmd_8770 = "VVOL DOWN"

        raw = speaker_cmd(cmd_8770)
        if _is_speaker_error(raw):
            raise SpeakerUnavailableError("Speaker is offline or unavailable; volume was not changed.")

        st = parse_daemon_status(raw)
        if "music_volume" not in st or "source" not in st:
            raw_st = speaker_cmd("STATUS")
            if not _is_speaker_error(raw_st):
                st.update(parse_daemon_status(raw_st))
            if "voice_mode" not in st and "manual_volume" not in st and "voice_volume" not in st:
                raw_vs = speaker_cmd("VOLSTATUS")
                if not _is_speaker_error(raw_vs):
                    vs_st = parse_daemon_status(raw_vs)
                    vs_st.update(st)
                    st = vs_st

        out = self._volumes_payload(st, online=True)
        self._remember_volumes(out)
        out["target"] = target
        if target == "music":
            out["message"] = f"Music volume set to {out['music_volume']}"
            if out["source"] == "VOICE":
                out["note"] = "Voice audio is currently active; music will return at this volume after speech finishes."
        else:
            if out["voice_mode"] == "AUTO":
                out["message"] = f"Voice volume switched to AUTO (target {out['auto_target']})"
            else:
                out["message"] = f"Voice volume set to {out['voice_volume']}"
            if out["source"] == "MUSIC":
                out["note"] = "Music keeps playing at its own volume; voice volume applies during speech and after music stops."
        return out


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------

class _BodyTooLarge(Exception):
    pass


class Handler(BaseHTTPRequestHandler):
    server_version = "HermesMusic/1.0"
    protocol_version = "HTTP/1.0"

    def setup(self):
        super().setup()
        try:
            self.connection.settimeout(15.0)
        except OSError:
            pass

    def log_message(self, fmt, *args):
        # BaseHTTPRequestHandler formats request line + status only; never logs headers.
        msg = _redact(f"{fmt % args}")
        print(f"HTTP {self.client_address[0]} {msg}", flush=True)

    def _send_json(self, code: int, data: dict):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True

    def _token_ok_str(self) -> str:
        try:
            return _token()
        except Exception:
            return ""

    def _authorized(self) -> bool:
        tok = self._token_ok_str()
        if not tok:
            return False
        supplied = self.headers.get("Authorization", "") or ""
        expected = f"Bearer {tok}"
        return secrets.compare_digest(
            supplied.encode("utf-8", "replace"), expected.encode("utf-8"),
        )

    # Alias matching bridge naming style for external callers/tests.
    authorized = _authorized

    def _read_json(self, required: bool = False) -> dict:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            length = 0
        else:
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise ValueError("Invalid Content-Length header.") from exc
        if length > MAX_BODY_BYTES:
            raise _BodyTooLarge()
        if length < 0:
            raise ValueError("Content-Length must be non-negative.")
        if length == 0:
            if required:
                raise ValueError("Request body must be a JSON object (empty body received).")
            return {}
        try:
            raw = self.rfile.read(length)
        except (OSError, socket.timeout) as exc:
            self.close_connection = True
            raise ValueError("Timed out reading request body.") from exc
        try:
            text = raw.decode("utf-8")
            data = json.loads(text)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ValueError("Invalid JSON in request body.") from exc
        if not isinstance(data, dict):
            raise ValueError("Request body must be a JSON object.")
        return data

    def _get_service(self):
        svc = getattr(self.server, "service", None)
        if svc is None:
            svc = SERVICE
        return svc

    def _path(self) -> str:
        p = self.path.split("?", 1)[0]
        if len(p) > 1:
            p = p.rstrip("/")
        return p

    def do_GET(self):
        if not self._authorized():
            self.close_connection = True
            self._send_json(401, {"ok": False, "error": "unauthorized"})
            return
        path = self._path()
        svc = self._get_service()
        try:
            if path == "/healthz":
                self._send_json(200, {"ok": True})
            elif path in ("/status", "/api/status", "/api/music/status"):
                if svc is None:
                    self._send_json(503, {"ok": False, "error": "music service not initialized"})
                    return
                self._send_json(200, svc.status())
            elif path in ("/api/volumes", "/api/volume"):
                if svc is None:
                    self._send_json(503, {"ok": False, "error": "music service not initialized"})
                    return
                self._send_json(200, svc.get_volumes())
            else:
                self.close_connection = True
                self._send_json(404, {"ok": False, "error": "not found"})
        except Exception as exc:
            self._send_json(500, {"ok": False, "error": _redact(f"{type(exc).__name__}: {exc}")})

    def do_POST(self):
        if not self._authorized():
            self.close_connection = True
            self._send_json(401, {"ok": False, "error": "unauthorized"})
            return
        path = self._path()
        svc = self._get_service()
        known_routes = {
            "/api/play", "/api/music/play",
            "/api/stop", "/api/music/stop",
            "/api/pause", "/api/music/pause",
            "/api/resume", "/api/music/resume",
            "/api/next", "/api/prev",
            "/api/skip", "/api/music/skip",
            "/api/voice/pause", "/api/voice/resume",
            "/api/status", "/api/music/status",
            "/api/volume",
        }
        if path not in known_routes:
            self.close_connection = True
            self._send_json(404, {"ok": False, "error": "not found"})
            return
        if svc is None:
            self.close_connection = True
            self._send_json(503, {"ok": False, "error": "music service not initialized"})
            return
        try:
            body = self._read_json(required=path in ("/api/volume", "/api/play", "/api/music/play"))
            if path in ("/api/play", "/api/music/play"):
                source = body.get("source", "youtube")
                query = body.get("query", "")
                count = body.get("count", 5)
                if not isinstance(source, str):
                    raise ValueError("'source' must be a string ('radio', 'youtube' or 'url').")
                if not isinstance(query, str):
                    raise ValueError("'query' must be a string.")
                if isinstance(count, bool) or not isinstance(count, int):
                    raise ValueError("'count' must be an integer.")
                self._send_json(200, svc.play(source, query, count))
            elif path in ("/api/stop", "/api/music/stop"):
                self._send_json(200, svc.stop())
            elif path in ("/api/pause", "/api/music/pause"):
                self._send_json(200, svc.pause())
            elif path in ("/api/resume", "/api/music/resume"):
                self._send_json(200, svc.resume())
            elif path == "/api/next":
                self._send_json(200, svc.skip(1))
            elif path == "/api/prev":
                self._send_json(200, svc.skip(-1))
            elif path in ("/api/skip", "/api/music/skip"):
                delta = body.get("delta", 1)
                if isinstance(delta, bool) or not isinstance(delta, int):
                    raise ValueError("'delta' must be an integer.")
                self._send_json(200, svc.skip(delta))
            elif path == "/api/voice/pause":
                self._send_json(200, svc.voice_pause())
            elif path == "/api/voice/resume":
                self._send_json(200, svc.voice_resume())
            elif path in ("/api/status", "/api/music/status"):
                self._send_json(200, svc.status())
            elif path == "/api/volume":
                self._send_json(200, svc.set_volume(body))
            else:  # pragma: no cover - guarded by known_routes
                self._send_json(404, {"ok": False, "error": "not found"})
        except _BodyTooLarge:
            self.close_connection = True
            self._send_json(413, {"ok": False, "error": "Request body exceeds the 64 KiB limit."})
        except ValueError as exc:
            self.close_connection = True
            self._send_json(400, {"ok": False, "error": _redact(str(exc))})
        except SpeakerUnavailableError as exc:
            self.close_connection = True
            self._send_json(503, {"ok": False, "error": _redact(str(exc))})
        except Exception as exc:
            self.close_connection = True
            self._send_json(500, {"ok": False, "error": _redact(f"{type(exc).__name__}: {exc}")})


class MusicHTTPServer(ThreadingHTTPServer):
    request_queue_size = 64
    daemon_threads = True
    allow_reuse_address = True


# Optional alias matching bridge HTTP server naming convention.
_ThreadingHTTPServer = MusicHTTPServer


def main() -> int:
    global SERVICE
    bind_host = _http_bind_host()
    http_port = _http_port()
    service = MusicService(host=bind_host, port=_pcm_port())
    SERVICE = service
    httpd = MusicHTTPServer((bind_host, http_port), Handler)
    httpd.service = service
    httpd.daemon_threads = True

    def _stop_signal(signum, frame):
        raise KeyboardInterrupt

    if threading.current_thread() is threading.main_thread():
        try:
            signal.signal(signal.SIGTERM, _stop_signal)
            signal.signal(signal.SIGINT, _stop_signal)
        except ValueError:
            pass

    print(
        f"Hermes music service listening on HTTP {bind_host}:{httpd.server_address[1]} "
        f"and PCM {bind_host}:{service.pcm_port}",
        flush=True,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            httpd.shutdown()
        except Exception:
            pass
        httpd.server_close()
        service.close()
        if SERVICE is service:
            SERVICE = None
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
