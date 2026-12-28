#!/usr/bin/env python3
"""CLI for controlling Hermes L05G music playback and music volume over HTTP.

Talks to the local/remote music HTTP service (``music_server.py``) using only the
Python standard library. Music volume commands always use ``target: "music"``
and never change voice/speaker volume.

Environment:
  HERMES_MUSIC_HTTP_BASE    Base URL of the music HTTP API (default ``http://127.0.0.1:8795``).
  HERMES_MUSIC_TOKEN        Bearer token override (read lazily per call).
  HERMES_MUSIC_TOKEN_FILE   File containing bearer token (read lazily per call).
  (Fallback token: ``bridge_config.read_or_create_token(create=False)`` — reads
  ``HERMES_SPEAKER_TOKEN`` / ``HERMES_SPEAKER_TOKEN_FILE`` / ``state_dir()/token``
  WITHOUT ever creating a token file.)

Examples:
  music.py play --source radio "radio zet"
  music.py play "Maryla Rodowicz Malgoska" --count 5
  music.py play --source url https://example.org/stream.mp3
  music.py stop | pause | resume | skip | skip prev | status
  music.py volume 30 | volume up | volume down | volume status
  (Add ``--json`` before or after the subcommand to print raw JSON responses.)
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import urllib.error
import urllib.request

try:
    import bridge_config
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import bridge_config


DEFAULT_HTTP_BASE = "http://127.0.0.1:8795"


class MusicCliError(RuntimeError):
    """User-facing CLI failure (HTTP error status or unreachable service)."""


def _base_url() -> str:
    return (os.environ.get("HERMES_MUSIC_HTTP_BASE", "").strip() or DEFAULT_HTTP_BASE).rstrip("/")


def _token() -> str:
    """Resolve bearer token lazily (never called at import time, never creates files)."""
    env_tok = os.environ.get("HERMES_MUSIC_TOKEN", "").strip()
    if env_tok:
        return env_tok
    tf = os.environ.get("HERMES_MUSIC_TOKEN_FILE", "").strip()
    if tf:
        path = Path(tf).expanduser()
        try:
            tok = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise MusicCliError(f"Cannot read token file {path}: {exc}") from exc
        if tok:
            return tok
    try:
        return bridge_config.read_or_create_token(create=False)
    except OSError as exc:
        raise MusicCliError(
            f"Bearer token not found ({exc}). Set HERMES_MUSIC_TOKEN or HERMES_MUSIC_TOKEN_FILE."
        ) from exc


def call(method: str, path: str, body: dict | None = None, timeout: float = 60.0) -> dict:
    """Perform an authenticated JSON request against the music HTTP service."""
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        _base_url() + path,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {_token()}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        try:
            with exc:
                detail_raw = exc.read().decode("utf-8", errors="replace")
        except Exception:
            detail_raw = ""
        detail = detail_raw.strip()
        try:
            parsed = json.loads(detail_raw)
            if isinstance(parsed, dict) and parsed.get("error"):
                detail = str(parsed["error"])
        except Exception:
            pass
        raise MusicCliError(f"HTTP {exc.code}: {detail or exc.reason}") from exc
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        reason = getattr(exc, "reason", exc)
        raise MusicCliError(f"music service unreachable at {_base_url()}: {reason}") from exc

    if not raw:
        return {}
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MusicCliError("music service returned non-JSON response") from exc
    return parsed if isinstance(parsed, dict) else {"result": parsed}


def _print_volume_summary(res: dict) -> None:
    print(f"Music volume: {res.get('music_volume')}")
    voice_mode = res.get("voice_mode", "AUTO")
    if voice_mode == "AUTO":
        print(f"Voice volume: AUTO (target {res.get('auto_target')}, manual {res.get('manual_volume')})")
    else:
        print(f"Voice volume: manual {res.get('voice_volume')}")
    print(
        f"Active source: {res.get('source') or 'unknown'}, "
        f"DAC: {res.get('dac')}, music state: {res.get('music_state')}"
    )
    if not res.get("speaker_online", True):
        print("Speaker: offline (last known or default volume shown)")
    if res.get("note"):
        print(str(res["note"]))
    if res.get("warning"):
        print(f"Warning: {res['warning']}")


def _print_status(res: dict) -> None:
    state = res.get("state", "unknown")
    track = res.get("track")
    if track:
        extra = f", position {track.get('position')}s" if track.get("kind") != "radio" else " (live)"
        print(
            f"State: {state}, track/station: {track.get('title')}{extra}, "
            f"queue: {res.get('queue_length')}, "
            f"speaker stream connected: {bool(res.get('speaker_client_connected'))}, "
            f"paused by voice: {bool(res.get('paused_by_voice'))}"
        )
    else:
        print(f"State: {state}, queue empty")


def _detect_source(query: str) -> str:
    q = (query or "").strip()
    if q.startswith(("http://", "https://")):
        return "url"
    try:
        from music_server import match_preset_radio
        if match_preset_radio(q) is not None:
            return "radio"
    except Exception:
        pass
    return "youtube"


def _build_play(source: str, query: str, count: int) -> tuple[dict, float]:
    q = (query or "").strip()
    if not q:
        raise MusicCliError("play query must not be empty")
    src = (source or "auto").strip().lower()
    if src in ("yt", "youtube"):
        resolved = "youtube"
    elif src in ("radio", "url"):
        resolved = src
    elif src == "auto":
        resolved = _detect_source(q)
    else:
        raise MusicCliError(f"unknown source '{source}': use radio, youtube or url")

    if resolved == "youtube":
        if count < 1:
            raise MusicCliError("--count must be a positive integer")
        return {"source": "youtube", "query": q, "count": count}, 90.0
    if resolved == "radio":
        return {"source": "radio", "query": q}, 60.0
    return {"source": "url", "query": q}, 60.0


def _build_parser() -> argparse.ArgumentParser:
    epilog = (
        "Examples:\n"
        "  music.py play --source radio radio zet\n"
        "  music.py play 'lofi hip hop' --count 5\n"
        "  music.py volume 30\n"
        "  music.py --json status\n"
    )
    parser = argparse.ArgumentParser(
        description="Control Hermes L05G music playback and music volume",
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--json", action="store_true", default=False, help="Print raw JSON responses")
    sub = parser.add_subparsers(dest="cmd", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Print raw JSON response")

    s = sub.add_parser("play", parents=[common], help="Play radio, YouTube or stream URL")
    s.add_argument("query", nargs="+", help="Search phrase, station name or stream URL")
    s.add_argument(
        "--source", choices=("auto", "radio", "youtube", "yt", "url"), default="auto",
        help="Source type (default: auto-detect from query)",
    )
    s.add_argument("--count", type=int, default=5, help="Number of YouTube tracks to queue (default 5)")

    for name, helptext in (
        ("yt", "Shorthand for play --source youtube"),
        ("youtube", "Alias for yt"),
        ("radio", "Shorthand for play --source radio"),
        ("url", "Shorthand for play --source url"),
    ):
        s = sub.add_parser(name, parents=[common], help=helptext)
        s.add_argument("query", nargs="+", help="Search phrase, station name or URL")
        if name in ("yt", "youtube"):
            s.add_argument("--count", type=int, default=5, help="Number of tracks to queue (default 5)")

    for name in ("stop", "pause", "resume", "status"):
        sub.add_parser(name, parents=[common], help=f"{name.capitalize()} music on speaker")

    for name in ("next", "prev"):
        sub.add_parser(name, parents=[common], help=f"Skip to {'next' if name == 'next' else 'previous'} track")

    s = sub.add_parser("skip", parents=[common], help="Skip track(s): next (default), prev, +/-N")
    s.add_argument("direction", nargs="?", default="next", help="next, prev, +1, -1, 2, -2, ...")

    s = sub.add_parser("volume", parents=[common], help="Music volume only: 0..100, up, down or status (default status)")
    s.add_argument("value", nargs="?", default="status", help="0..100, up, down or status")

    sub.add_parser("radios", parents=[common], help="List built-in radio station presets (local, offline)")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else (0 if code is None else 2)

    as_json = bool(getattr(args, "json", False))
    cmd = args.cmd
    try:
        res: dict | None = None
        if cmd == "play":
            query = " ".join(args.query)
            body, timeout = _build_play(args.source, query, args.count)
            res = call("POST", "/api/play", body, timeout=timeout)
        elif cmd in ("yt", "youtube", "radio", "url"):
            query = " ".join(args.query)
            src = "youtube" if cmd in ("yt", "youtube") else cmd
            body, timeout = _build_play(src, query, getattr(args, "count", 5))
            res = call("POST", "/api/play", body, timeout=timeout)
        elif cmd in ("stop", "pause", "resume"):
            res = call("POST", f"/api/{cmd}", {}, timeout=30.0)
        elif cmd == "next":
            res = call("POST", "/api/next", {}, timeout=60.0)
        elif cmd == "prev":
            res = call("POST", "/api/prev", {}, timeout=60.0)
        elif cmd == "skip":
            d = str(args.direction).strip().lower()
            if d in ("next", "+", "+1", "1"):
                res = call("POST", "/api/next", {}, timeout=60.0)
            elif d in ("prev", "previous", "-", "-1"):
                res = call("POST", "/api/prev", {}, timeout=60.0)
            else:
                try:
                    n = int(d)
                except ValueError:
                    print("Error: skip direction must be next, prev or an integer offset.", file=sys.stderr)
                    return 2
                if n == 0:
                    res = call("POST", "/api/status", {}, timeout=10.0)
                else:
                    res = call("POST", "/api/skip", {"delta": n}, timeout=60.0)
        elif cmd == "status":
            res = call("GET", "/api/status", None, timeout=10.0)
        elif cmd == "radios":
            from music_server import RADIO_PRESETS
            names = [name for name, _, _ in RADIO_PRESETS]
            if as_json:
                print(json.dumps({"stations": names}, ensure_ascii=False))
            else:
                for name in names:
                    print(name)
            return 0
        elif cmd == "volume":
            raw = str(args.value).strip().lower()
            if raw in ("status", "get", ""):
                res = call("GET", "/api/volumes", None, timeout=10.0)
                if as_json:
                    print(json.dumps(res, ensure_ascii=False))
                else:
                    _print_volume_summary(res)
                return 0
            if raw in ("up", "down"):
                res = call("POST", "/api/volume", {"target": "music", "action": raw}, timeout=10.0)
            elif raw.isdigit() and 0 <= int(raw) <= 100:
                res = call("POST", "/api/volume", {"target": "music", "value": int(raw)}, timeout=10.0)
            else:
                print("Error: use music.py volume <0..100|up|down|status> (music volume 0..100).", file=sys.stderr)
                return 2
        else:  # pragma: no cover - argparse requires a valid subcommand
            print(f"Error: unsupported subcommand {cmd!r}.", file=sys.stderr)
            return 2
    except MusicCliError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if as_json:
        print(json.dumps(res, ensure_ascii=False))
    elif cmd == "status":
        _print_status(res or {})
    else:
        msg = (res or {}).get("message")
        if msg:
            print(str(msg))
        elif res:
            print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
