#!/usr/bin/env python3
"""Generic secret scanner for repository files and CI (stdlib only).

Blocks common private keys, API tokens and credential material from being
committed. This checks generic secret formats only (no project-specific names).
Run from repo root: python3 tools/check_secrets.py [root]
"""

from __future__ import annotations

from pathlib import Path
import re
import sys

SKIP_DIRS = {".git", ".venv", "venv", "build", "dist", "__pycache__", "node_modules"}

PATTERNS: list[tuple[str, re.Pattern]] = [
    ("private-key-block", re.compile(rb"-----BEGIN (?:OPENSSH |RSA |EC |DSA |PGP )?PRIVATE KEY-----")),
    ("github-token", re.compile(rb"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("huggingface-token", re.compile(rb"\bhf_[A-Za-z0-9]{30,}\b")),
    ("openai-style-key", re.compile(rb"\bsk-[A-Za-z0-9_-]{32,}\b")),
    ("aws-access-key", re.compile(rb"\bAKIA[0-9A-Z]{16}\b")),
    ("password-crypt-hash", re.compile(rb"\$[156]\$[A-Za-z0-9./]{8,}\$[A-Za-z0-9./]{16,}")),
    ("android-didkey", re.compile(rb"didkey\s*[=:]\s*[A-Za-z0-9_-]{8,}", re.IGNORECASE)),
]


def main(argv: list[str]) -> int:
    root = Path(argv[1] if len(argv) > 1 else ".").resolve()
    findings = []
    scanned = 0
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        data = path.read_bytes()
        scanned += 1
        for name, pat in PATTERNS:
            m = pat.search(data)
            if m:
                line_no = data[: m.start()].count(b"\n") + 1
                findings.append(f"{rel}:{line_no}: possible {name} (redacted)")

    if findings:
        print("Potential secrets found:", file=sys.stderr)
        for f in findings:
            print(f"  {f}", file=sys.stderr)
        return 1
    print(f"OK: scanned {scanned} files, no generic secret patterns found.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
