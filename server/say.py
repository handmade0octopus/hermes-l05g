#!/usr/bin/env python3
"""Let the Hermes agent speak a short status message through the speaker.

Used by the bridge's LLM instruction wrapper as a terminal command during long
tasks, and usable manually from any shell. Reads the bridge URL and token from
environment variables (defaults match the bridge's own defaults).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import urllib.error
import urllib.request

from bridge_config import read_or_create_token, token_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Speak a short status message via the Hermes L05G bridge.")
    parser.add_argument("text", nargs="+", help="Short status text (1-300 characters)")
    parser.add_argument(
        "--url",
        default=None,
        help="Bridge HTTP base URL (default: HERMES_SPEAKER_BRIDGE_URL or http://127.0.0.1:<port>)",
    )
    parser.add_argument("--token-file", default=None, help="Path to bridge token file")
    args = parser.parse_args(argv)

    text = " ".join(args.text).strip()
    if not text:
        print("Empty message", file=sys.stderr)
        return 2
    if len(text) > 300:
        print(f"Message too long ({len(text)} chars; maximum is 300)", file=sys.stderr)
        return 2

    import os
    default_base = os.environ.get("HERMES_SPEAKER_BRIDGE_URL", "").strip()
    if not default_base:
        port = os.environ.get("HERMES_SPEAKER_HTTP_PORT", "8765")
        default_base = f"http://127.0.0.1:{port}"
    base = (args.url or default_base).rstrip("/")

    if args.token_file:
        try:
            token = Path(args.token_file).expanduser().read_text(encoding="utf-8").strip()
        except OSError as exc:
            print(f"Cannot read token file: {exc}", file=sys.stderr)
            return 1
    else:
        token = read_or_create_token(create=False)

    request = urllib.request.Request(
        f"{base}/v1/audio/say",
        data=json.dumps({"text": text}, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            print(response.read().decode("utf-8").strip())
        return 0
    except urllib.error.HTTPError as exc:
        print(f"Bridge HTTP error {exc.code}: {exc.reason}", file=sys.stderr)
        return 1
    except urllib.error.URLError as exc:
        print(f"Cannot reach bridge at {base}: {exc.reason}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
