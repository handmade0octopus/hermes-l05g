#!/usr/bin/env python3
"""Fill (or verify) publisher name placeholders in docs and links.

Before publishing, replace __HF_USERNAME__ (Hugging Face user/org that owns the
Polish wake-word model repo) and __GITHUB_OWNER__ (GitHub user/org for the repo).

Examples:
  python3 tools/fill_placeholders.py --owner myname
  python3 tools/fill_placeholders.py --hf-user hfname --github-owner ghname
  python3 tools/fill_placeholders.py --check   # exit 1 if any placeholder remains
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

PLACEHOLDERS = ("__HF_USERNAME__", "__GITHUB_OWNER__")
SKIP_DIRS = {".git", ".venv", "venv", "build", "dist", "__pycache__"}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default=None, help="Repository root (defaults to parent of tools/)")
    ap.add_argument("--owner", help="Set both GitHub owner and HF user to this name")
    ap.add_argument("--hf-user", help="Hugging Face username/org for model repo links")
    ap.add_argument("--github-owner", help="GitHub username/org for repository links")
    ap.add_argument("--check", action="store_true", help="Only check that no placeholders remain")
    args = ap.parse_args(argv[1:])

    root = Path(args.root).resolve() if args.root else Path(__file__).resolve().parents[1]
    if not root.is_dir():
        ap.error(f"--root does not exist or is not a directory: {root}")
    mapping = {}
    hf = args.hf_user or args.owner
    gh = args.github_owner or args.owner
    if hf:
        mapping["__HF_USERNAME__"] = hf
    if gh:
        mapping["__GITHUB_OWNER__"] = gh

    if not args.check and not mapping:
        ap.error("provide --owner or --hf-user/--github-owner, or use --check")

    remaining = []
    changed_files = 0
    self_path = Path(__file__).resolve()
    # Note: this script's own source contains the literal token names in PLACEHOLDERS.
    # Exclude only itself when it lives inside `root` so --check can succeed.
    in_root_self = self_path.is_relative_to(root)
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if in_root_self and path.resolve() == self_path:
            continue
        if any(part in SKIP_DIRS for part in path.relative_to(root).parts):
            continue
        raw = path.read_bytes()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if args.check:
            for ph in PLACEHOLDERS:
                if ph in text:
                    remaining.append(f"{path.relative_to(root)} ({ph})")
        elif any(ph in text for ph in mapping):
            new_text = text
            for ph, val in mapping.items():
                new_text = new_text.replace(ph, val)
            if new_text != text:
                path.write_bytes(new_text.encode("utf-8"))
                changed_files += 1

    if args.check:
        if remaining:
            print("Unresolved publisher placeholders remain:")
            for r in remaining:
                print("  " + r)
            return 1
        print("OK: no __HF_USERNAME__ or __GITHUB_OWNER__ placeholders remain.")
        return 0

    print(f"Updated {changed_files} files with {mapping}")
    left = [str(p.relative_to(root)) for p in root.rglob("*") if p.is_file() and ".git" not in p.parts
            and p.resolve() != self_path
            and any(ph in p.read_bytes().decode("utf-8", errors="ignore") for ph in PLACEHOLDERS)]
    if left:
        print("Note: placeholders still remaining for values not supplied (files: " + ", ".join(left[:10]) + (" ..." if len(left) > 10 else "") + ")")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
