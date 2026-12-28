#!/usr/bin/env python3
"""Safely unpack Polish FLEURS negative/calibration WAVs and filter Hermes-like transcripts.

Source: `google/fleurs` language `pl_pl` (CC BY 4.0). Download `train`, `dev`, or `test`
`.tar.gz` archives and matching `.tsv` metadata files from Hugging Face yourself.

Any transcript containing a Hermes-like substring (regex `herm|ermes|ermez|termes|hermas|hermesz`,
case-insensitive after NFKC + casefold) is rejected rather than relabeled or guessed.

Uses only the Python standard library. Supports an optional `--lock-file` so extracted
files can never overwrite or duplicate locked holdout files.

Example:
  python kws/prepare_fleurs.py --split test --role calibration-negative \
      --archive downloads/fleurs/test.tar.gz --tsv downloads/fleurs/test.tsv \
      --output-dir data/fleurs/test --lock-file work/holdout-lock.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import sys
import tarfile
import unicodedata
import wave

SUSPECT = re.compile(r"herm|ermes|ermez|termes|hermas|hermesz", re.IGNORECASE)


def normalized_match_text(text: str) -> str:
    """NFKC-normalized, casefolded text for screening only (manifest keeps original text)."""
    return unicodedata.normalize("NFKC", text).casefold()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--split", choices=("dev", "test", "train"), required=True)
    parser.add_argument("--role", choices=("train-negative", "validation-negative", "frozen-test-negative", "calibration-negative"), required=True)
    parser.add_argument("--archive", type=Path, required=True, help="Path to FLEURS <split>.tar.gz")
    parser.add_argument("--tsv", type=Path, required=True, help="Path to FLEURS <split>.tsv")
    parser.add_argument("--output-dir", type=Path, required=True, help="Directory to write accepted .wav files into (must be empty); manifest files[].path is relative to this directory")
    parser.add_argument("--manifest", type=Path, default=None, help="Output manifest JSON path (default: <output-dir>/manifest.json)")
    parser.add_argument("--lock-file", type=Path, default=None, help="Optional holdout lock JSON to verify and enforce")
    args = parser.parse_args(argv)

    _HERE = Path(__file__).resolve().parent
    if str(_HERE) not in sys.path:
        sys.path.insert(0, str(_HERE))
    from holdout import assert_allowed, atomic_json, verify_optional_lock

    lock = verify_optional_lock(args.lock_file)

    tsv_path = args.tsv
    archive_path = args.archive
    output_dir = args.output_dir.resolve()
    if not tsv_path.is_file():
        parser.error(f"--tsv file not found: {tsv_path}")
    if not archive_path.is_file():
        parser.error(f"--archive file not found: {archive_path}")
    manifest_path = (args.manifest or (output_dir / "manifest.json")).resolve()

    if output_dir.exists() and any(output_dir.iterdir()):
        parser.error(f"Refusing to overwrite non-empty output directory: {output_dir}")
    output_dir.mkdir(parents=True, exist_ok=True)

    def guard(p: Path) -> None:
        if lock is not None:
            assert_allowed(p, lock, lock_path=args.lock_file)

    guard(manifest_path)

    transcripts: dict[str, dict] = {}
    rejected = []
    with tsv_path.open(encoding="utf-8") as source:
        for line_number, line in enumerate(source, 1):
            columns = line.rstrip("\n").split("\t")
            if len(columns) < 7:
                raise ValueError(f"Malformed TSV row {line_number} in {tsv_path} (expected >=7 tab-separated columns)")
            group_id, filename, text, normalized, phonemes, frames, gender = columns[:7]
            if Path(filename).name != filename or not filename.endswith(".wav"):
                raise ValueError(f"Unsafe filename in TSV: {filename}")
            if SUSPECT.search(normalized_match_text(text + " " + normalized)):
                rejected.append({"filename": filename, "reason": "Hermes-like transcript"})
                continue
            transcripts[filename] = {
                "group_id": group_id,
                "text": text,
                "normalized_text": normalized,
                "gender": gender,
                "declared_frames": int(frames),
            }

    extracted = set()
    with tarfile.open(archive_path, "r:*") as archive:
        for member in archive:
            if not member.isfile():
                continue
            member_path = Path(member.name)
            if member_path.is_absolute() or ".." in member_path.parts or member_path.drive:
                raise ValueError(f"Unsafe archive member path: {member.name}")
            filename = member_path.name
            # Whitelist extraction: only exact TSV-accepted .wav basenames are written,
            # and always flat into `output_dir` (never following archive subdirectories).
            if filename not in transcripts:
                continue
            if filename in extracted:
                raise ValueError(f"Duplicate archive member basename for {filename}; refusing ambiguous archive")
            destination = output_dir / filename
            guard(destination)
            source = archive.extractfile(member)
            if source is None:
                raise ValueError(f"Cannot read archive member {member.name}")
            with destination.open("wb") as output:
                shutil.copyfileobj(source, output)
            extracted.add(filename)

    missing = set(transcripts) - extracted
    if missing:
        raise ValueError(f"Archive is missing {len(missing)} accepted transcripts (e.g. {sorted(missing)[:5]})")

    rows = []
    for filename, metadata in sorted(transcripts.items()):
        path = output_dir / filename
        guard(path)
        with wave.open(str(path), "rb") as wf:
            rate, channels, width, comptype, frames = (
                wf.getframerate(), wf.getnchannels(), wf.getsampwidth(), wf.getcomptype(), wf.getnframes()
            )
        if rate != 16000 or channels != 1 or width != 2 or comptype != "NONE":
            raise ValueError(f"Unexpected WAV format for {path}: {rate}Hz, {channels}ch, {width * 8}-bit, {comptype}")
        if frames != metadata["declared_frames"]:
            raise ValueError(f"Frame count mismatch for {path}: got {frames}, TSV declares {metadata['declared_frames']}")
        rows.append({
            "file": filename,
            "path": filename,
            "source_dataset": "google/fleurs pl_pl",
            "source_split": args.split,
            "role": args.role,
            "license": "CC-BY-4.0",
            "seconds": frames / rate,
            "frames": frames,
            "sha256": sha256_file(path),
            **metadata,
        })

    manifest = {
        "schema_version": 1,
        "source_dataset": "google/fleurs",
        "language": "pl_pl",
        "source_split": args.split,
        "role": args.role,
        "license": "CC-BY-4.0",
        "accepted_files": len(rows),
        "accepted_seconds": sum(row["seconds"] for row in rows),
        "rejected_files": rejected,
        "files": rows,
    }
    atomic_json(manifest_path, manifest)
    print(json.dumps({k: v for k, v in manifest.items() if k not in ("files", "rejected_files")}, ensure_ascii=False, indent=2))
    print(f"Rejected Hermes-like transcripts: {len(rejected)}")
    print(f"Manifest written to: {manifest_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
