"""Tests for backup_partitions.py against a fake 'ssh' executable on PATH."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

import pytest

import backup_partitions as bp
from backup_partitions import BackupError, parse_proc_mtd, select_partitions

REAL_PROC_MTD = """dev:    size   erasesize  name
mtd0: 00200000 00020000 "bootloader"
mtd1: 00800000 00020000 "tpl"
mtd2: 00a00000 00020000 "recovery"
mtd3: 00c00000 00020000 "boot"
mtd4: 01000000 00020000 "system"
mtd5: 04400000 00020000 "chrome"
mtd6: 00400000 00020000 "factory"
mtd7: 08200000 00020000 "data"
"""

SMALL_PROC_MTD = """dev:    size   erasesize  name
mtd0: 00020000 00010000 "bootloader"
mtd3: 00040000 00010000 "boot"
mtd6: 00010000 00010000 "factory"
mtd7: 00080000 00010000 "data"
"""

FAKE_SSH_SCRIPT = r'''#!/usr/bin/env python3
import hashlib
import json
import os
import re
import sys
from pathlib import Path

state = Path(os.environ["FAKE_SSH_STATE"])
log_path = Path(os.environ["FAKE_SSH_LOG"])
argv = sys.argv[1:]
dest = argv[-2] if len(argv) >= 2 else ""
cmd = argv[-1] if argv else ""

with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({"destination": dest, "cmd": cmd}) + "\n")

def flag(name):
    return (state / name).exists()

if cmd == "cat /proc/mtd":
    sys.stdout.write((state / "proc_mtd.txt").read_text(encoding="utf-8"))
    sys.exit(0)

if cmd.startswith("getprop "):
    key = cmd.split()[1]
    props = json.loads((state / "props.json").read_text(encoding="utf-8"))
    sys.stdout.write(props.get(key, "") + "\n")
    sys.exit(0)

if cmd.startswith("grep ") and "/system/build.prop" in cmd:
    bp_file = state / "build_prop.txt"
    if bp_file.exists():
        key = re.search(r"\^([^=]+)=", cmd).group(1)
        for line in bp_file.read_text(encoding="utf-8").splitlines():
            if line.startswith(key + "="):
                sys.stdout.write(line + "\n")
                break
    sys.exit(0)

if cmd.startswith("command -v dd"):
    if flag("use_busybox_dd"):
        sys.stdout.write("/sbin/busybox-dd\n")
    else:
        sys.stdout.write("/usr/bin/dd\n")
    sys.exit(0)

if "status=none" in cmd and "if=/dev/null" in cmd:
    sys.exit(1 if flag("no_status_none") else 0)

if cmd.startswith("printf '' | "):
    if flag("disable_all_checksums"):
        sys.exit(1)
    if flag("disable_sha256") and "sha256sum" in cmd:
        sys.exit(1)
    if flag("disable_md5") and "md5sum" in cmd:
        sys.exit(1)
    sys.exit(0)

if cmd == "sync":
    sys.exit(0)

if " dd if=" in cmd or cmd.startswith("dd if="):
    m = re.search(r"if=/dev/mtd(?:block)?(\d+)", cmd)
    if not m:
        sys.exit(97)
    idx = int(m.group(1))
    data = (state / f"mtd{idx}.bin").read_bytes()
    if flag(f"truncate_mtd{idx}"):
        data = data[:-1024]
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()
    sys.exit(0)

m = re.search(r"(sha256sum|md5sum)\s+/dev/mtd(?:block)?(\d+)$", cmd)
if m:
    tool, idx_s = m.group(1), m.group(2)
    idx = int(idx_s)
    data = (state / f"mtd{idx}.bin").read_bytes()
    digest = (hashlib.sha256(data) if tool == "sha256sum" else hashlib.md5(data)).hexdigest()
    if flag(f"bad_checksum_mtd{idx}"):
        digest = ("0" if digest[0] != "0" else "1") + digest[1:]
    sys.stdout.write(f"{digest}  /dev/mtd{idx}\n")
    sys.exit(0)

sys.stderr.write("FAKE SSH UNEXPECTED COMMAND: " + cmd + "\n")
sys.exit(99)
'''


def make_fake_ssh_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    proc_mtd_text: str = SMALL_PROC_MTD,
    sizes=None,
    only_indices=None,
) -> Path:
    state = tmp_path / "fake-state"
    state.mkdir()
    (state / "proc_mtd.txt").write_text(proc_mtd_text, encoding="utf-8")
    (state / "props.json").write_text(
        json.dumps(
            {
                "ro.product.model": "Mi Smart Speaker Lite",
                "ro.build.display.id": "OPENMASTER.1.52.40",
                "ro.product.device": "L05G",
            }
        ),
        encoding="utf-8",
    )
    parts = parse_proc_mtd(proc_mtd_text)
    for p in parts:
        if only_indices is not None and p.index not in only_indices:
            continue
        n = sizes[p.index] if sizes and p.index in sizes else p.size
        seed = bytes(((i * 13 + p.index * 7) & 0xFF) for i in range(4096))
        (state / f"mtd{p.index}.bin").write_bytes((seed * (n // len(seed) + 1))[:n])
    log_path = state / "ssh-calls.jsonl"
    log_path.write_text("", encoding="utf-8")

    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    ssh_path = bin_dir / "ssh"
    ssh_path.write_text(FAKE_SSH_SCRIPT, encoding="utf-8")
    # chmod only in local /tmp test dir (never inside the NFS repo).
    os.chmod(ssh_path, 0o755)

    monkeypatch.setenv("FAKE_SSH_STATE", str(state))
    monkeypatch.setenv("FAKE_SSH_LOG", str(log_path))
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    return state


def read_calls(state: Path) -> list[str]:
    log_path = state / "ssh-calls.jsonl"
    return [json.loads(line)["cmd"] for line in log_path.read_text(encoding="utf-8").splitlines() if line]


def assert_read_only_commands(commands: list[str]) -> None:
    for c in commands:
        low = c.lower()
        for bad in ("of=", "nand write", "nand erase", "saveenv", "mkfs", "flashcp", "nandwrite", "flash_write", "mtd_debug"):
            assert bad not in low, f"Forbidden token {bad!r} in remote command: {c!r}"
        # Every '>' redirection on device must target /dev/null or fd 1 (2>&1).
        assert not re.search(r">(?!(/dev/null|&1))", c), f"File write redirection in: {c!r}"
        # Actual dd invocations must only read if= (not `command -v dd` probe).
        if re.search(r"(?:^|\s)(?:/sbin/busybox\s+)?dd\s+if=", c):
            assert "if=/dev/" in c


def test_parse_proc_mtd_reference_sizes_and_names() -> None:
    parts = parse_proc_mtd(REAL_PROC_MTD)
    assert len(parts) == 8
    by_idx = {p.index: p for p in parts}
    for idx, (size, name) in bp.REFERENCE_LAYOUT.items():
        assert by_idx[idx].size == size
        assert by_idx[idx].name == name
        assert by_idx[idx].erase_size == 0x20000

    sel = select_partitions("7,0,boot,mtd6", parts)
    assert [(p.index, p.name) for p in sel] == [
        (0, "bootloader"),
        (3, "boot"),
        (6, "factory"),
        (7, "data"),
    ]
    assert len(select_partitions("all", parts)) == 8
    with pytest.raises(BackupError):
        select_partitions("99", parts)
    with pytest.raises(BackupError):
        select_partitions("nonexistent-part", parts)
    with pytest.raises(BackupError):
        parse_proc_mtd('mtd0: 00200000 00020000 "../escape"\n')
    with pytest.raises(BackupError):
        parse_proc_mtd("garbage line without format\n")


def test_backup_all_manifest_and_read_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = make_fake_ssh_env(tmp_path, monkeypatch)
    out_dir = tmp_path / "backups"
    rc = bp.main(["--host", "192.0.2.20", "--out", str(out_dir)])
    assert rc == 0

    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["complete"] is True
    assert manifest["oob_included"] is False
    assert manifest["device"]["model"] == "Mi Smart Speaker Lite"
    assert manifest["device"]["build_display_id"] == "OPENMASTER.1.52.40"
    assert len(manifest["partitions"]) == 4

    for entry in manifest["partitions"]:
        blob = (out_dir / entry["file"]).read_bytes()
        assert len(blob) == entry["expected_size"] == entry["size"]
        assert entry["size_match"] is True
        assert entry["sha256"] == hashlib.sha256(blob).hexdigest()
        assert entry["checksum_match"] is True

    sums = (out_dir / "SHA256SUMS.txt").read_text(encoding="utf-8").strip().splitlines()
    assert len(sums) == 4
    for line in sums:
        digest, fname = line.split("  ", 1)
        assert hashlib.sha256((out_dir / fname).read_bytes()).hexdigest() == digest

    commands = read_calls(state)
    assert_read_only_commands(commands)
    assert "cat /proc/mtd" in commands
    assert "sync" in commands  # run before reading live mtd7
    dd_cmds = [c for c in commands if re.search(r"(?:^|\s)(?:/sbin/busybox\s+)?dd\s+if=", c) and "if=/dev/null" not in c]
    assert len(dd_cmds) == 4
    assert all("if=/dev/mtd" in c and "bs=65536" in c and "status=none" in c for c in dd_cmds)
    # Streaming over ssh stdout, never scp or sftp.
    assert all("sftp" not in c for c in commands)


def test_real_reference_sizes_mtd0_and_factory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = make_fake_ssh_env(tmp_path, monkeypatch, proc_mtd_text=REAL_PROC_MTD, only_indices={0, 6})
    out_dir = tmp_path / "real-sizes"
    rc = bp.main(["--host", "192.0.2.20", "--out", str(out_dir), "--partitions", "0,factory"])
    assert rc == 0
    m = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    assert m["complete"] is True
    assert [e["size"] for e in m["partitions"]] == [0x00200000, 0x00400000]
    assert (out_dir / "mtd0-bootloader.bin").stat().st_size == 0x00200000
    assert (out_dir / "mtd6-factory.bin").stat().st_size == 0x00400000
    calls = read_calls(state)
    assert not any("if=/dev/mtd1" in c for c in calls)
    assert_read_only_commands(calls)


def test_partition_selection_no_raw_and_overwrite_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = make_fake_ssh_env(tmp_path, monkeypatch)
    out_dir = tmp_path / "sel"
    base = ["--host", "192.0.2.20", "--out", str(out_dir), "--partitions", "mtd0,boot", "--no-raw"]
    assert bp.main(base) == 0
    files = sorted(p.name for p in out_dir.glob("*.bin"))
    assert files == ["mtd0-bootloader.bin", "mtd3-boot.bin"]
    calls_first = read_calls(state)
    assert any("if=/dev/mtdblock0" in c for c in calls_first)
    assert any("if=/dev/mtdblock3" in c for c in calls_first)
    assert_read_only_commands(calls_first)

    # Second run without --force must refuse BEFORE sending any dd transfer.
    rc2 = bp.main(base)
    assert rc2 != 0
    calls_after = read_calls(state)
    # Only one read-only `cat /proc/mtd` to resolve names/sizes, then refusal BEFORE any dd.
    assert calls_after == calls_first + ["cat /proc/mtd"]
    assert (out_dir / "manifest.json").exists()

    # With --force succeeds.
    assert bp.main(base + ["--force"]) == 0
    assert len(read_calls(state)) > len(calls_first)


def test_checksum_mismatch_fails_without_promoting_part(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = make_fake_ssh_env(tmp_path, monkeypatch)
    (state / "bad_checksum_mtd6").touch()
    out_dir = tmp_path / "badsum"
    rc = bp.main(["--host", "192.0.2.20", "--out", str(out_dir), "--partitions", "6"])
    assert rc != 0
    assert not (out_dir / "mtd6-factory.bin").exists()
    assert (out_dir / "mtd6-factory.bin.part").exists()  # kept for inspection, not as .bin
    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["complete"] is False
    assert manifest["partitions"][0]["checksum_match"] is False
    assert_read_only_commands(read_calls(state))


def test_size_mismatch_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = make_fake_ssh_env(tmp_path, monkeypatch)
    (state / "truncate_mtd3").touch()
    out_dir = tmp_path / "badsize"
    rc = bp.main(["--host", "192.0.2.20", "--out", str(out_dir), "--partitions", "3"])
    assert rc != 0
    assert not (out_dir / "mtd3-boot.bin").exists()
    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["partitions"][0]["size_match"] is False
    assert manifest["complete"] is False


def test_checksum_auto_md5_fallback_and_dd_fallbacks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = make_fake_ssh_env(tmp_path, monkeypatch)
    (state / "disable_sha256").touch()
    (state / "no_status_none").touch()
    (state / "use_busybox_dd").touch()
    out_dir = tmp_path / "fallbacks"
    rc = bp.main(["--host", "192.0.2.20", "--out", str(out_dir), "--partitions", "0,3"])
    assert rc == 0
    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["device_checksum_tool"] == "md5"
    assert manifest["dd_status_none"] is False
    for e in manifest["partitions"]:
        assert e["checksum_match"] is True
        assert len(e["sha256"]) == 64  # local SHA-256 still always computed
    calls = read_calls(state)
    assert_read_only_commands(calls)
    dd_real = [c for c in calls if re.search(r"(?:^|\s)(?:/sbin/busybox\s+)?dd\s+if=", c) and "if=/dev/null" not in c]
    assert dd_real and all(c.startswith("/sbin/busybox dd ") and "status=none" not in c for c in dd_real)


def test_checksum_none_and_explicit_sha256_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = make_fake_ssh_env(tmp_path, monkeypatch)
    out_dir = tmp_path / "none"
    assert bp.main(["--host", "192.0.2.20", "--out", str(out_dir), "--partitions", "0", "--checksum", "none"]) == 0
    m = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    assert m["complete"] is True
    assert m["partitions"][0]["remote_checksum"] is None
    assert_read_only_commands(read_calls(state))

    (state / "disable_sha256").touch()
    out2 = tmp_path / "explicit-sha-missing"
    assert bp.main(["--host", "192.0.2.20", "--out", str(out2), "--partitions", "0", "--checksum", "sha256"]) != 0


def test_host_env_fallback_and_injection_rejection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = make_fake_ssh_env(tmp_path, monkeypatch)
    monkeypatch.delenv("HERMES_SSH_HOST", raising=False)
    # Missing host -> non-zero, nothing sent.
    assert bp.main(["--out", str(tmp_path / "nohost")]) != 0
    assert read_calls(state) == []

    # Option injection host rejected before subprocess runs (use '=' so argparse passes value).
    assert bp.main(["--host=-oProxyCommand=evil", "--out", str(tmp_path / "inject")]) != 0
    assert read_calls(state) == []

    # Env HERMES_SSH_HOST works when --host omitted.
    monkeypatch.setenv("HERMES_SSH_HOST", "192.0.2.20")
    assert bp.main(["--out", str(tmp_path / "envhost"), "--partitions", "0"]) == 0
