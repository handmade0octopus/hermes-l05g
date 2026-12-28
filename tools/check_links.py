#!/usr/bin/env python3
"""Validate relative Markdown links and anchors across the repo (stdlib only).

Checks that every relative link target exists and (with --strict-anchors) that
GitHub-style #anchors resolve to headings in the target document. External URLs
(http/https/mailto) are skipped (checked by humans, never by CI network calls).
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys

LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$", re.MULTILINE)
SKIP_DIRS = {".git", ".venv", "venv", "build", "dist", "__pycache__"}


def slugify(title: str) -> str:
    # Approximate GitHub heading slug algorithm.
    t = title.strip().lower()
    t = re.sub(r"`", "", t)
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)
    # Keep letters/numbers (unicode), spaces, hyphens, underscores; drop punctuation.
    t = "".join(ch for ch in t if ch.isalnum() or ch in " -_")
    return t.replace(" ", "-")


def anchors_for(text: str) -> set[str]:
    return {slugify(m.group(2)) for m in HEADING_RE.finditer(text)}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("root", nargs="?", default=".")
    ap.add_argument("--strict-anchors", action="store_true")
    args = ap.parse_args(argv[1:])
    root = Path(args.root).resolve()
    broken = []
    warnings = []
    checked = 0
    anchor_cache: dict[Path, tuple[str, set[str]]] = {}

    for md in sorted(root.rglob("*.md")):
        if any(part in SKIP_DIRS for part in md.relative_to(root).parts):
            continue
        text = md.read_text(encoding="utf-8")
        # Strip fenced code blocks so example Markdown inside code blocks isn't treated as links.
        text_no_code = re.sub(r"```.*?```", "", text, flags=re.S)
        for m in LINK_RE.finditer(text_no_code):
            target = m.group(1).strip("<>")
            if target.startswith(("http://", "https://", "mailto:")) or not target:
                continue
            if "#" in target:
                file_part, anchor = target.split("#", 1)
            else:
                file_part, anchor = target, ""
            dest = (md.parent / file_part).resolve() if file_part else md.resolve()
            checked += 1
            try:
                dest.relative_to(root)
            except ValueError:
                broken.append(f"{md.relative_to(root)} -> {target} (outside repo root)")
                continue
            if not dest.exists():
                broken.append(f"{md.relative_to(root)} -> {target} (missing target file)")
                continue
            if anchor and dest.suffix.lower() == ".md":
                if dest not in anchor_cache:
                    dt = dest.read_text(encoding="utf-8")
                    dt = re.sub(r"```.*?```", "", dt, flags=re.S)
                    anchor_cache[dest] = (dt, anchors_for(dt))
                anchors = anchor_cache[dest][1]
                if anchor not in anchors:
                    msg = f"{md.relative_to(root)} -> {target} (missing anchor #{anchor})"
                    (broken if args.strict_anchors else warnings).append(msg)

    for w in warnings:
        print("WARN:", w)
    if broken:
        print("Broken links:")
        for b in broken:
            print("  " + b)
        return 1
    print(f"OK: checked {checked} relative links ({len(warnings)} anchor warnings).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
