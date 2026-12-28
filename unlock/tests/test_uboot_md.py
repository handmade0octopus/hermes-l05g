"""Unit tests for uboot_md.py (U-Boot md / md.b parser)."""

from __future__ import annotations

import hashlib
import zlib
from pathlib import Path

import pytest

import uboot_md
from uboot_md import UbootParseError, parse_crc32, parse_md_dump


def make_ascii(data: bytes) -> str:
    return "".join(chr(b) if 0x20 <= b < 0x7E else "." for b in data)


def format_mdb(data: bytes, start: int = 0x01080000, width_per_line: int = 16) -> str:
    # U-Boot format: '%08x:' then ' %02x' per byte then '  ' (two spaces) + ASCII.
    lines = []
    for off in range(0, len(data), width_per_line):
        chunk = data[off : off + width_per_line]
        hex_part = " ".join(f"{b:02x}" for b in chunk)
        lines.append(f"{start + off:08x}: {hex_part}  {make_ascii(chunk)}")
    return "\r\n".join(lines) + "\r\n"


def format_md_words(data: bytes, start: int = 0x01080000, endian: str = "little") -> str:
    assert len(data) % 4 == 0
    lines = []
    for off in range(0, len(data), 16):
        chunk = data[off : off + 16]
        words = [chunk[i : i + 4] for i in range(0, len(chunk), 4)]
        hex_part = " ".join(f"{int.from_bytes(w, endian):08x}" for w in words)
        lines.append(f"{start + off:08x}: {hex_part}  {make_ascii(chunk)}")
    return "\r\n".join(lines) + "\r\n"


def test_roundtrip_mdb_multiline_with_junk_and_ascii_traps() -> None:
    data = bytes(range(256)) * 2 + b"aa bb cc dead beef 00 20 61 61 20"
    log = (
        "axg_s420_v1_gva# md.b 0x01080000 0x23d\r\n"
        "\x1b[32mU-Boot boot banner (ignored)\x1b[0m\n"
        + format_mdb(data)
        + "axg_s420_v1_gva# \r\n"
    )
    out = parse_md_dump(log, fmt="md.b", start=0x01080000, size=len(data))
    assert out == data


def test_roundtrip_mdb_partial_last_line() -> None:
    data = bytes((i * 7 + 3) & 0xFF for i in range(20))
    log = format_mdb(data)
    assert parse_md_dump(log, fmt="md.b", start=0x01080000, size=20) == data
    # Without explicit size it also works and infers all bytes.
    assert parse_md_dump(log, fmt="md.b") == data


def test_mdb_tab_tokens_and_uppercase_hex() -> None:
    data = b"\xab\xcd\x01\x04"
    # Tab-separated hex tokens, two-space separator before ASCII, uppercase hex.
    # ASCII for ab cd 01 04 is '....' (length 4).
    log = "01080000: AB\tCD\t01\t04  ....\r\n"
    assert parse_md_dump(log, fmt="md.b") == data


def test_md_little_endian_word_trap() -> None:
    # Memory bytes 01 02 03 04 -> md on little-endian ARM prints 04030201.
    data = bytes([1, 2, 3, 4, 0xDE, 0xAD, 0xBE, 0xEF, 0x10, 0x20, 0x30, 0x40, 0xFF, 0xFE, 0xAA, 0x55])
    log = format_md_words(data, endian="little")
    assert "04030201" in log
    assert parse_md_dump(log, fmt="md", endian="little", size=16) == data
    # Default endian is little for ARM AXG.
    assert parse_md_dump(log, fmt="md") == data


def test_md_big_endian_option() -> None:
    data = bytes(range(1, 33))
    log = format_md_words(data, endian="big")
    assert parse_md_dump(log, fmt="md", endian="big") == data


def test_wrong_format_flag_rejected_both_directions() -> None:
    data = bytes(range(32))
    mdb_log = format_mdb(data)
    md_log = format_md_words(data)
    with pytest.raises(UbootParseError):
        parse_md_dump(mdb_log, fmt="md")
    with pytest.raises(UbootParseError):
        parse_md_dump(md_log, fmt="md.b")


def test_address_gap_rejected() -> None:
    data = bytes(range(64))
    lines = format_mdb(data).strip().splitlines()
    # Drop the middle 16-byte line (offset 16) -> 16-byte gap.
    broken = "\r\n".join([lines[0], lines[2], lines[3]])
    with pytest.raises(UbootParseError, match="gap|expected"):
        parse_md_dump(broken, fmt="md.b")


def test_overlap_and_duplicate_and_out_of_order_rejected() -> None:
    data = bytes(range(48))
    lines = format_mdb(data).strip().splitlines()
    with pytest.raises(UbootParseError):
        parse_md_dump("\n".join([lines[0], lines[0], lines[2]]), fmt="md.b")
    with pytest.raises(UbootParseError):
        parse_md_dump("\n".join([lines[0], lines[2], lines[1]]), fmt="md.b")
    with pytest.raises(UbootParseError):
        parse_md_dump("\n".join([lines[1], lines[0], lines[2]]), fmt="md.b")


def test_wrong_start_or_size_rejected() -> None:
    data = bytes(range(32))
    log = format_mdb(data)
    with pytest.raises(UbootParseError):
        parse_md_dump(log, fmt="md.b", start=0x01080010)
    with pytest.raises(UbootParseError):
        parse_md_dump(log, fmt="md.b", size=48)


def test_junk_candidate_lines_rejected_cleanly() -> None:
    # Bad hex token after address colon.
    with pytest.raises(UbootParseError):
        parse_md_dump("01080000: GG 01 02\r\n", fmt="md.b")
    # Token width mismatch (8-hex word in md.b mode).
    with pytest.raises(UbootParseError):
        parse_md_dump("01080000: 04030201 05060708\r\n", fmt="md.b")
    # Truncated ASCII trailer (3 bytes, trailer claims 5 chars).
    with pytest.raises(UbootParseError):
        parse_md_dump("01080000: 01 02 03  ..... \r\n", fmt="md.b")
    # Empty dump -> clean error, not silent empty file.
    with pytest.raises(UbootParseError, match="No md.b"):
        parse_md_dump("booting kernel...\naxg_s420_v1_gva#\n", fmt="md.b")


def test_non_dump_log_lines_are_ignored() -> None:
    data = b"hello world!1234"
    log = (
        "CRC32 for 01080000 ... ==> 12345678\r\n"
        "01080000-not-a-dump-line (missing colon after 8 hex)\r\n"
        + format_mdb(data)
        + "some trailing log\r\n"
    )
    # '01080000-not...' has no colon after hex address, so ignored.
    assert parse_md_dump(log, fmt="md.b", size=len(data)) == data


def test_parse_crc32() -> None:
    assert parse_crc32("crc32 for 01080000 ... 0108ffff ==> deadbeef") == 0xDEADBEEF
    assert parse_crc32("==> 01020304\r\n==> aabbccdd\r\n") == 0xAABBCCDD
    with pytest.raises(UbootParseError):
        parse_crc32("no crc here")


def test_cli_roundtrip_and_overwrite_guard(tmp_path: Path) -> None:
    data = bytes((i * 13) & 0xFF for i in range(128))
    log_file = tmp_path / "dump.log"
    out_file = tmp_path / "out.bin"
    log_file.write_text(format_mdb(data), encoding="utf-8")

    rc = uboot_md.main(["--input", str(log_file), "--output", str(out_file), "--format", "md.b", "--size", str(len(data)), "--crc32", f"{zlib.crc32(data) & 0xFFFFFFFF:08x}"])
    assert rc == 0
    assert out_file.read_bytes() == data
    assert hashlib.sha256(out_file.read_bytes()).digest() == hashlib.sha256(data).digest()

    # Refuse overwrite without --force.
    assert uboot_md.main(["--input", str(log_file), "--output", str(out_file)]) != 0
    # Refuse bad CRC32.
    assert uboot_md.main(["--input", str(log_file), "--output", str(out_file), "--force", "--crc32", "00000000"]) == 2
