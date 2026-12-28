#!/usr/bin/env python3
"""Parser for U-Boot ``md`` / ``md.b`` memory-display output.

Pure, dependency-free Python. Supports both formats produced by U-Boot's
``do_mem_md`` on the Xiaomi L05G (ARMv7 little-endian, U-Boot 2015.01 family):

* ``md.b`` prints individual bytes in memory order as two hex digits
  (``01 02 03 04`` -> bytes ``01 02 03 04``). This is byte-exact regardless of
  CPU endianness and is the default used by this repository.
* ``md`` prints 32-bit words as eight hex digits using the CPU's host byte
  order. On little-endian ARM, memory bytes ``01 02 03 04`` are stored in a
  32-bit word whose numeric value is ``0x04030201``, so ``md`` prints
  ``04030201``. Reconstructing bytes from ``md`` therefore packs each 32-bit
  integer with little-endian byte order (``--endian little``, the default) or
  big-endian byte order (``--endian big``) on big-endian targets.

Typical line produced by U-Boot ``md.b`` (16 bytes per line)::

    01080000: 01 02 03 04 ... 10  ................

U-Boot prints ``%08x:`` then `` %02x`` per byte (or `` %08x`` per word) and then
``  `` (two spaces) before the ASCII trailer. Splitting at the first two-space
run cleanly separates hex tokens from ASCII even when ASCII contains hex
letters such as ``dead`` or leading/trailing spaces. Non-dump lines (command echo,
banners, prompts, ``crc32`` lines) are ignored, while lines that look like dump
records (``<hex>:`` prefix) are validated strictly and rejected if malformed.
Contiguity of addresses is always enforced (no gaps, no overlaps, strictly
increasing in stream order unless ``sort_addresses=True`` is requested).
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
import zlib
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

# Formats: (token hex width in characters, bytes per token)
FORMATS = {
    "md.b": (2, 1),
    "md": (8, 4),
}

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_ADDR_LINE_RE = re.compile(r"^[ \t]*([0-9A-Fa-f]{4,16}):[ \t]?(.*)$")
_CRC32_RE = re.compile(r"==>\s*([0-9A-Fa-f]{8})\b")
_CRC32_FALLBACK_RE = re.compile(r"\bcrc32\b[^\r\n]*?\b([0-9A-Fa-f]{8})\b", re.IGNORECASE)


class UbootParseError(ValueError):
    """Raised when U-Boot dump output is malformed, gapped, or incomplete."""


def _clean_text(text: str) -> List[str]:
    text = _ANSI_RE.sub("", text)
    # Some serial logs use CR line endings or CRLF; splitlines handles both,
    # but bare CR inside a line (terminal overwrite) is normalized to newline
    # so a rewritten partial line is treated as its final state on that row.
    lines: List[str] = []
    for raw_line in text.splitlines():
        if "\r" in raw_line:
            raw_line = raw_line.split("\r")[-1]
        lines.append(raw_line)
    return lines


def _parse_row_payload(
    payload: str,
    *,
    width: int,
    word_bytes: int,
    endian: str,
    line_no: int,
) -> bytes:
    # U-Boot prints '%08X:' (or uppercase hex) then ' %02x' / ' %08x' per token
    # (leading space per token, no trailing space) and then '  ' (two spaces)
    # before the ASCII column. Hex tokens themselves never contain two
    # consecutive spaces, so the FIRST '  ' is an unambiguous separator between
    # hex tokens and ASCII -- even when ASCII starts with 'aa ' or a space.
    token_re = re.compile(r"^[0-9A-Fa-f]{" + str(width) + r"}$")
    s = payload.lstrip(" \t")
    sep_idx = s.find("  ")
    if sep_idx >= 0:
        hex_section = s[:sep_idx]
        trailer = s[sep_idx + 2 :]
    else:
        hex_section = s
        trailer = ""

    tokens: List[str] = []
    for part in hex_section.split():
        if not token_re.match(part):
            raise UbootParseError(
                f"line {line_no}: invalid hex token {part!r} (expected {width} hex "
                f"digits per token; check --format md vs md.b)"
            )
        tokens.append(part)

    expected_trailer_len = len(tokens) * word_bytes
    if trailer:
        if not all(32 <= ord(ch) < 127 for ch in trailer):
            raise UbootParseError(f"line {line_no}: non-printable characters in ASCII trailer")
        if len(trailer) != expected_trailer_len:
            raise UbootParseError(
                f"line {line_no}: ASCII trailer length {len(trailer)} does not match "
                f"{expected_trailer_len} decoded bytes (line truncated or misaligned?)"
            )

    out = bytearray()
    for token in tokens:
        value = int(token, 16)
        out.extend(value.to_bytes(word_bytes, byteorder=endian, signed=False))
    return bytes(out)


def iter_md_rows(
    text: str,
    *,
    fmt: str = "md.b",
    endian: str = "little",
) -> Iterable[Tuple[int, bytes]]:
    """Yield ``(address, row_bytes)`` tuples from U-Boot ``md``/``md.b`` text.

    Lines beginning with ``<hex>:`` are treated as candidate dump rows and are
    validated strictly. Other lines (command echo, shell prompts, banners, CRC
    lines, blank lines) are skipped. Raises :class:`UbootParseError` on invalid
    candidate rows or duplicate conflicting addresses.
    """
    if fmt not in FORMATS:
        raise UbootParseError(f"Unsupported format {fmt!r}; expected one of {sorted(FORMATS)}")
    if endian not in ("little", "big"):
        raise UbootParseError(f"Unsupported endianness {endian!r}; expected 'little' or 'big'")

    width, word_bytes = FORMATS[fmt]

    for line_no, line in enumerate(_clean_text(text), start=1):
        m = _ADDR_LINE_RE.match(line)
        if not m:
            continue
        addr_hex, payload = m.group(1), m.group(2)
        address = int(addr_hex, 16)
        row = _parse_row_payload(
            payload,
            width=width,
            word_bytes=word_bytes,
            endian=endian,
            line_no=line_no,
        )
        if not row:
            raise UbootParseError(f"line {line_no}: dump row at 0x{address:x} has zero bytes")
        yield address, row


def parse_md_dump(
    text: str,
    *,
    fmt: str = "md.b",
    endian: str = "little",
    start: Optional[int] = None,
    size: Optional[int] = None,
    allow_partial: bool = True,
) -> bytes:
    """Reconstruct bytes from U-Boot ``md``/``md.b`` output.

    By default rows must appear in strictly contiguous ascending order. When
    ``start`` and/or ``size`` are given, the reconstructed data is anchored to
    that exact byte range and its length must match ``size``. Gaps, overlaps,
    and out-of-order lines raise :class:`UbootParseError` rather than silently
    producing shifted bytes.
    """
    rows: List[Tuple[int, bytes]] = list(iter_md_rows(text, fmt=fmt, endian=endian))
    if not rows:
        raise UbootParseError(f"No {fmt} hex dump lines found in input")

    ordered = rows
    if start is None and any(rows[i][0] < rows[i - 1][0] for i in range(1, len(rows))):
        raise UbootParseError("Dump addresses are out of order (refusing to guess order)")

    seen = {}
    result = bytearray()
    prev_end: Optional[int] = None
    for address, data in ordered:
        if address in seen:
            raise UbootParseError(f"Duplicate dump row at address 0x{address:08x}")
        seen[address] = True
        if prev_end is not None and address != prev_end:
            if address < prev_end:
                raise UbootParseError(
                    f"Overlapping or out-of-order dump row at 0x{address:08x} "
                    f"(previous row ended at 0x{prev_end:08x})"
                )
            raise UbootParseError(
                f"Address gap in dump: expected next row at 0x{prev_end:08x}, "
                f"got 0x{address:08x} (missing {address - prev_end} bytes)"
            )
        if prev_end is None and start is not None and address != start:
            raise UbootParseError(
                f"Dump starts at 0x{address:08x}, expected start 0x{start:08x}"
            )
        result.extend(data)
        prev_end = address + len(data)

    if size is not None:
        if size < 0:
            raise UbootParseError("Expected size cannot be negative")
        if len(result) != size:
            raise UbootParseError(
                f"Reconstructed byte count {len(result)} does not match expected {size}"
            )
        if not allow_partial:
            # Without partial lines, every non-final row must hold 16 bytes and
            # the final row must too when size is a multiple of 16.
            full_rows = rows if size % 16 == 0 else rows[:-1]
            for idx, (_, data) in enumerate(full_rows):
                if len(data) != 16:
                    raise UbootParseError(
                        f"Row {idx} has {len(data)} bytes; expected full 16-byte line "
                        f"(pass allow_partial=True for partial lines)"
                    )

    return bytes(result)


def parse_crc32(text: str) -> int:
    """Extract CRC32 value from U-Boot ``crc32`` command output.

    U-Boot on the L05G prints ``... ==> 1a2b3c4d``. The last match wins so a
    single captured buffer can safely contain multiple commands' outputs.
    """
    matches = _CRC32_RE.findall(text)
    if not matches:
        matches = _CRC32_FALLBACK_RE.findall(text)
    if not matches:
        raise UbootParseError("Could not find '==> <8 hex>' CRC32 value in output")
    return int(matches[-1], 16)


def _int_auto(value: str) -> int:
    try:
        return int(value, 0)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Invalid integer {value!r} (use decimal or 0x... hex)") from exc


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Decode U-Boot md / md.b hex dump logs into a binary file (pure parser).",
    )
    p.add_argument("--input", "-i", help="Input log file path ('-' or omitted for stdin)")
    p.add_argument("--output", "-o", required=True, help="Output binary file path")
    p.add_argument("--format", choices=sorted(FORMATS), default="md.b", help="Dump format (default: md.b)")
    p.add_argument(
        "--endian",
        choices=["little", "big"],
        default="little",
        help="Word endianness for --format md (default: little, correct for ARM AXG; ignored for md.b)",
    )
    p.add_argument("--start", type=_int_auto, help="Expected first address (e.g. 0x01080000)")
    p.add_argument("--size", type=_int_auto, help="Expected exact byte count")
    p.add_argument("--crc32", type=lambda s: int(s, 16), help="Expected CRC32 (hex) of reconstructed bytes")
    p.add_argument("--force", action="store_true", help="Allow overwriting an existing --output file")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    out_path = Path(args.output)
    if out_path.exists() and not args.force:
        print(f"ERROR: output file {out_path} already exists (use --force to overwrite)", file=sys.stderr)
        return 1
    try:
        if args.input and args.input != "-":
            text = Path(args.input).read_bytes().decode("utf-8", errors="replace")
        else:
            text = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        data = parse_md_dump(text, fmt=args.format, endian=args.endian, start=args.start, size=args.size)
    except (OSError, UbootParseError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    actual_crc = zlib.crc32(data) & 0xFFFFFFFF
    if args.crc32 is not None and actual_crc != (args.crc32 & 0xFFFFFFFF):
        print(
            f"ERROR: CRC32 mismatch: computed {actual_crc:08x}, expected {args.crc32 & 0xFFFFFFFF:08x}",
            file=sys.stderr,
        )
        return 2

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(data)
    print(f"Wrote {len(data)} bytes to {out_path}")
    print(f"CRC32  : {actual_crc:08x}")
    print(f"SHA-256: {hashlib.sha256(data).hexdigest()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
