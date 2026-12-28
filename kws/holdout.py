#!/usr/bin/env python3
"""SHA-256 holdout lock: prevent accidental use of final evaluation data in training.

Methodology:
  Create a lock file of `{path, bytes, sha256}` entries for your held-out source
  recording(s) and all derived files BEFORE training or threshold calibration.
  Verify the lock before every training/evaluation stage. `assert_allowed` rejects
  any path inside the locked set, a derivative filename sharing the source prefix
  in the source directory, or a byte-identical copy of a locked file.

Paths in the lock JSON are stored relative to the lock file's directory so the lock
remains portable when the dataset directory is moved (as long as relative layout is
kept). This module uses only the Python standard library and never calls `chmod`
(so it also works on NFS mounts where chmod is disallowed).

CLI usage:
  python kws/holdout.py create-lock --lock-file work/holdout-lock.json \
      --paths holdout/raw.wav holdout/segments.json [--source holdout/raw.wav]
  python kws/holdout.py create-lock --lock-file work/holdout-lock.json --path-list files.txt
  python kws/holdout.py verify --lock-file work/holdout-lock.json
  python kws/holdout.py check --lock-file work/holdout-lock.json --path candidate.wav
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import Iterable, Sequence

SCHEMA_VERSION = 1
POLICY_TEXT = (
    "Final evaluation only. Never use these files or any derivative or byte-identical "
    "copy for training, augmentation, model selection, or threshold selection."
)


def sha256(path: str | Path) -> str:
    """Compute the hex SHA-256 digest of a file."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def atomic_json(path: str | Path, value: object) -> None:
    """Atomically write pretty UTF-8 JSON without relying on `chmod`."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(value, output, ensure_ascii=False, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _public_lock(lock: dict) -> dict:
    """Strip in-memory helper keys (prefixed with `_`) before writing JSON."""
    return {k: v for k, v in lock.items() if not k.startswith("_")}


def _base_dir(lock: dict, lock_path: str | Path | None = None) -> Path:
    if lock_path is not None:
        return Path(lock_path).resolve().parent
    if "_base_dir" in lock:
        return Path(lock["_base_dir"])
    return Path.cwd()


def resolve_locked_path(row_path: str, base_dir: Path) -> Path:
    p = Path(row_path)
    return (base_dir / p).resolve() if not p.is_absolute() else p.resolve()


def create_lock(
    paths: Iterable[str | Path],
    lock_path: str | Path,
    source: str | Path | None = None,
) -> dict:
    """Create and write a SHA-256 holdout lock for `paths`.

    If `source` is given, its filename prefix (`source_stem + "-"`) is also protected
    in `source`'s directory by `assert_allowed` to catch newly created derivatives.
    """
    lock_path = Path(lock_path).resolve()
    lock_dir = lock_path.parent
    abs_paths = sorted({Path(p).resolve() for p in paths}, key=lambda p: str(p))
    if not abs_paths:
        raise ValueError("Refusing to create an empty holdout lock: provide at least one file")
    for p in abs_paths:
        if not p.is_file():
            raise FileNotFoundError(f"Holdout file to lock does not exist: {p}")

    source_abs = Path(source).resolve() if source is not None else None
    entries = []
    for p in abs_paths:
        rel = os.path.relpath(p, lock_dir)
        entries.append({
            "path": rel,
            "bytes": p.stat().st_size,
            "sha256": sha256(p),
            "role": ("source" if source_abs is not None and p == source_abs else ("source" if source_abs is None and len(abs_paths) == 1 else "derivative")),
        })

    lock = {
        "schema_version": SCHEMA_VERSION,
        "locked_at": datetime.now(timezone.utc).isoformat(),
        "policy": POLICY_TEXT,
        "files": entries,
    }
    if source_abs is not None:
        lock["source_path"] = os.path.relpath(source_abs, lock_dir)
        lock["source_stem"] = source_abs.stem

    atomic_json(lock_path, lock)
    lock["_base_dir"] = str(lock_dir)
    return lock


def load_lock(path: str | Path) -> dict:
    """Load and validate a lock JSON, remembering its directory for relative paths."""
    path = Path(path).resolve()
    lock = json.loads(path.read_text(encoding="utf-8"))
    if lock.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"Unsupported holdout lock schema in {path}: {lock.get('schema_version')!r}")
    if not lock.get("files"):
        raise ValueError(f"Holdout lock is empty: {path}")
    lock["_base_dir"] = str(path.parent)
    return lock


def verify_lock(lock: dict | None = None, lock_path: str | Path | None = None) -> None:
    """Raise if any locked file is missing or its size or SHA-256 changed."""
    if lock is None:
        if lock_path is None:
            raise ValueError("Either lock dict or lock_path must be provided")
        lock = load_lock(lock_path)
    base = _base_dir(lock, lock_path)
    for row in lock["files"]:
        path = resolve_locked_path(row["path"], base)
        if not path.is_file():
            raise FileNotFoundError(f"Locked holdout file is missing: {path}")
        if path.stat().st_size != row["bytes"] or sha256(path) != row["sha256"]:
            raise ValueError(f"Locked holdout file changed (size or SHA-256 mismatch): {path}")


def assert_allowed(
    path: str | Path,
    lock: dict,
    lock_path: str | Path | None = None,
    known_hashes: set[str] | None = None,
) -> None:
    """Raise ValueError if `path` is a locked file, a derivative location, or a byte copy."""
    base = _base_dir(lock, lock_path)
    candidate = Path(path).resolve()
    locked_paths = {resolve_locked_path(row["path"], base) for row in lock["files"]}

    if candidate in locked_paths:
        raise ValueError(f"Holdout data is forbidden here: {candidate}")

    if lock.get("source_path") and lock.get("source_stem"):
        source = resolve_locked_path(lock["source_path"], base)
        if candidate == source or (
            candidate.parent == source.parent and candidate.name.startswith(lock["source_stem"] + "-")
        ):
            raise ValueError(f"Holdout derivative location is forbidden: {candidate}")

    hashes = known_hashes if known_hashes is not None else {row["sha256"] for row in lock["files"]}
    if candidate.is_file() and sha256(candidate) in hashes:
        raise ValueError(f"Byte-identical holdout copy is forbidden: {candidate}")


def verify_optional_lock(lock_file: str | Path | None) -> dict | None:
    """Helper for pipeline scripts: verify and return lock when `--lock-file` is given."""
    if lock_file is None:
        return None
    lock = load_lock(lock_file)
    verify_lock(lock, lock_path=lock_file)
    return lock


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SHA-256 holdout dataset lock tool")
    sub = parser.add_subparsers(dest="command", required=True)

    p_create = sub.add_parser("create-lock", help="Create a new lock JSON from a list of files")
    p_create.add_argument("--lock-file", type=Path, required=True, help="Output lock JSON path")
    p_create.add_argument("--paths", type=Path, nargs="*", default=[], help="Files to lock")
    p_create.add_argument("--path-list", type=Path, default=None, help="Text file with one file path per line")
    p_create.add_argument("--source", type=Path, default=None, help="Optional primary recording path (enables filename-prefix derivative protection)")

    p_verify = sub.add_parser("verify", help="Verify all locked files match their recorded SHA-256")
    p_verify.add_argument("--lock-file", type=Path, required=True)

    p_check = sub.add_parser("check", help="Check whether a candidate path is allowed outside holdout")
    p_check.add_argument("--lock-file", type=Path, required=True)
    p_check.add_argument("--path", type=Path, required=True, help="Candidate training input path to check")

    args = parser.parse_args(argv)

    if args.command == "create-lock":
        paths = list(args.paths or [])
        if args.path_list is not None:
            for line in args.path_list.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    paths.append(Path(line))
        if not paths:
            parser.error("create-lock requires --paths and/or --path-list with at least one file")
        lock = create_lock(paths, args.lock_file, source=args.source)
        verify_lock(lock, lock_path=args.lock_file)
        print(f"Locked {len(lock['files'])} holdout files in {args.lock_file}")
    elif args.command == "verify":
        lock = load_lock(args.lock_file)
        verify_lock(lock, lock_path=args.lock_file)
        print(f"Holdout lock verified: {len(lock['files'])} files unchanged ({args.lock_file})")
    elif args.command == "check":
        lock = load_lock(args.lock_file)
        try:
            assert_allowed(args.path, lock, lock_path=args.lock_file)
        except ValueError as exc:
            print(f"FORBIDDEN: {exc}")
            return 1
        print(f"Allowed by holdout guard: {args.path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
