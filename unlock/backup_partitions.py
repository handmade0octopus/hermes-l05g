#!/usr/bin/env python3
"""Read-only MTD partition backup over SSH for the Xiaomi L05G speaker.

Streams partition data from Linux MTD device nodes over ``ssh`` stdout into
local files and writes a ``manifest.json`` with sizes, SHA-256 digests, and
device metadata. Never uses SFTP or ``scp`` (the speaker has no ``sftp-server``
and its Dropbear 2016.74 is too old for modern default ``scp``).

READ-ONLY GUARANTEE:
  Every command sent to the speaker is a pure Linux read (``cat /proc/mtd``,
  ``getprop``, ``dd if=...`` with no ``of=`` operand, ``sha256sum``/``md5sum``)
  plus ``sync`` (flushing OS buffers before reading live UBIFS-backed mtd7).
  This tool NEVER issues flash writes, ``mtd`` erase/write ioctls, ``dd of=``,
  U-Boot commands, or ``saveenv``.

IMPORTANT LIMITATIONS:
  * Linux MTD nodes (``/dev/mtdN`` char or ``/dev/mtdblockN`` block) return the
    linear MTD data area and DO NOT include OOB/spare bytes or NAND bad-block
    markers. For a bit-accurate raw ``mtd0`` (bootloader) dump including OOB,
    use U-Boot ``nand read.raw`` + ``serial_console.py md-dump`` (see
    docs/UNLOCKING.md). On healthy flash without factory bad blocks the size
    matches ``/proc/mtd`` exactly.
  * Reading a live, mounted UBIFS partition (``mtd7`` data) captures a
    crash-consistent physical eraseblock stream, not a clean logical file
    tree snapshot. ``sync`` is run first to flush pending writes.

PRIVACY:
  Backups contain device-unique and personal secrets (Wi-Fi passwords, MAC
  addresses, factory calibration, Xiaomi account tokens, voice data). Keep
  them offline and PRIVATE. Never upload them to GitHub or issue trackers.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, List, Optional, Sequence

# Verified on firmware OPENMASTER.1.52.40 (build 138277). Used ONLY as a
# cross-check warning; the device's own /proc/mtd is authoritative.
REFERENCE_LAYOUT = {
    0: (0x00200000, "bootloader"),
    1: (0x00800000, "tpl"),
    2: (0x00A00000, "recovery"),
    3: (0x00C00000, "boot"),
    4: (0x01000000, "system"),
    5: (0x04400000, "chrome"),
    6: (0x00400000, "factory"),
    7: (0x08200000, "data"),
}

_PROC_MTD_LINE_RE = re.compile(r'^\s*mtd(\d+):\s*([0-9A-Fa-f]+)\s+([0-9A-Fa-f]+)\s+"([^"]+)"\s*$')
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]")


class BackupError(Exception):
    """Raised on any backup failure (exit code non-zero)."""


@dataclass(frozen=True)
class MtdPartition:
    index: int
    size: int
    erase_size: int
    name: str

    @property
    def node_char(self) -> str:
        return f"/dev/mtd{self.index}"

    @property
    def node_block(self) -> str:
        return f"/dev/mtdblock{self.index}"

    @property
    def safe_name(self) -> str:
        return _SAFE_NAME_RE.sub("_", self.name)

    def filename(self) -> str:
        return f"mtd{self.index}-{self.safe_name}.bin"


def parse_proc_mtd(text: str) -> List[MtdPartition]:
    partitions: List[MtdPartition] = []
    seen_idx = set()
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("dev:"):
            continue
        m = _PROC_MTD_LINE_RE.match(line)
        if not m:
            raise BackupError(f"Unrecognized line in /proc/mtd: {line!r}")
        idx = int(m.group(1))
        size = int(m.group(2), 16)
        erase = int(m.group(3), 16)
        name = m.group(4)
        if idx in seen_idx:
            raise BackupError(f"Duplicate mtd index mtd{idx} in /proc/mtd")
        if size <= 0 or size > 1024 * 1024 * 1024:
            raise BackupError(f"Implausible size {size} for mtd{idx} ({name})")
        if erase <= 0:
            raise BackupError(f"Invalid erase size {erase} for mtd{idx} ({name})")
        if "/" in name or "\\" in name or ".." in name:
            raise BackupError(f"Unsafe partition name {name!r} for mtd{idx}")
        seen_idx.add(idx)
        partitions.append(MtdPartition(index=idx, size=size, erase_size=erase, name=name))
    if not partitions:
        raise BackupError("No MTD partitions found in /proc/mtd output")
    partitions.sort(key=lambda p: p.index)
    return partitions


def select_partitions(spec: str, available: Sequence[MtdPartition]) -> List[MtdPartition]:
    by_index = {p.index: p for p in available}
    by_name = {p.name: p for p in available}
    spec_clean = (spec or "all").strip()
    if spec_clean.lower() == "all":
        return list(sorted(available, key=lambda p: p.index))
    selected: dict[int, MtdPartition] = {}
    for raw in spec_clean.split(","):
        tok = raw.strip()
        if not tok:
            raise BackupError(f"Empty token in --partitions {spec!r}")
        m = re.fullmatch(r"(?:mtd)?(\d+)", tok, re.IGNORECASE)
        if m:
            idx = int(m.group(1))
            if idx not in by_index:
                raise BackupError(
                    f"Unknown partition '{tok}'. Available: "
                    + ", ".join(f"{p.name} (mtd{p.index})" for p in available)
                )
            selected[idx] = by_index[idx]
        elif tok in by_name:
            selected[by_name[tok].index] = by_name[tok]
        else:
            raise BackupError(
                f"Unknown partition '{tok}'. Available: "
                + ", ".join(f"{p.name} (mtd{p.index})" for p in available)
            )
    if not selected:
        raise BackupError("--partitions selected zero partitions")
    return [selected[k] for k in sorted(selected)]


class SshRunner:
    """Runs fixed-template read-only remote commands via OpenSSH client list args."""

    def __init__(
        self,
        *,
        host: str,
        user: str,
        port: int,
        identity: Optional[str] = None,
        known_hosts: Optional[str] = None,
        strict_host_key_checking: str = "accept-new",
        connect_timeout: int = 10,
        extra_ssh_opts: Sequence[str] = (),
        ssh_bin: str = "ssh",
    ) -> None:
        for label, val in (("host", host), ("user", user)):
            if not val or val.startswith("-") or any(ch.isspace() for ch in val):
                raise BackupError(f"Invalid {label} value {val!r}")
        if not (1 <= int(port) <= 65535):
            raise BackupError(f"Invalid SSH port {port}")
        self.destination = f"{user}@{host}"
        args: List[str] = [
            ssh_bin,
            "-T",
            "-p",
            str(port),
            "-o",
            "BatchMode=yes",
            "-o",
            f"ConnectTimeout={int(connect_timeout)}",
            "-o",
            f"StrictHostKeyChecking={strict_host_key_checking}",
        ]
        if known_hosts:
            args.extend(["-o", f"UserKnownHostsFile={known_hosts}"])
        if identity:
            args.extend(["-i", identity, "-o", "IdentitiesOnly=yes"])
        for opt in extra_ssh_opts:
            if "\n" in opt or "\r" in opt:
                raise BackupError("Invalid newline in --ssh-opt")
            args.extend(["-o", opt])
        self.base_args = args
        # Audit trail of every remote command string sent (tested by unit tests).
        self.sent_commands: List[str] = []

    @staticmethod
    def _audit_read_only(command: str) -> None:
        forbidden = [
            r"\bof\s*=",
            r"\bnand\s+(write|erase)\b",
            r"\bsaveenv\b",
            r"\bflash_write\b",
            r"\bmkfs\b",
            r"\bmtd_debug\s+(erase|write)\b",
            r"\bflashcp\b",
            r"\bnandwrite\b",
        ]
        for pat in forbidden:
            if re.search(pat, command, re.IGNORECASE):
                raise BackupError(f"Internal read-only guard blocked remote command: {command}")

    def run_text(self, remote_command: str, timeout: float = 120.0) -> str:
        self._audit_read_only(remote_command)
        self.sent_commands.append(remote_command)
        try:
            proc = subprocess.run(
                self.base_args + [self.destination, remote_command],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise BackupError(f"SSH command timed out after {timeout}s: {remote_command}") from exc
        except FileNotFoundError as exc:
            raise BackupError("OpenSSH client ('ssh') not found on PATH") from exc
        if proc.returncode != 0:
            raise BackupError(
                f"Remote command failed (rc={proc.returncode}): {remote_command!r}\n"
                f"stderr: {proc.stderr[-600:]!r}"
            )
        return proc.stdout

    def run_binary(self, remote_command: str, timeout: float) -> bytes:
        self._audit_read_only(remote_command)
        self.sent_commands.append(remote_command)
        try:
            proc = subprocess.run(
                self.base_args + [self.destination, remote_command],
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise BackupError(f"SSH binary transfer timed out after {timeout}s") from exc
        if proc.returncode != 0:
            stderr_tail = proc.stderr.decode("utf-8", errors="replace")[-600:]
            raise BackupError(
                f"Remote read failed (rc={proc.returncode}): {remote_command!r}\n"
                f"stderr: {stderr_tail!r}"
            )
        return proc.stdout


class BackupTool:
    def __init__(
        self,
        runner: SshRunner,
        out_dir: Path,
        *,
        checksum: str = "auto",
        partitions_spec: str = "all",
        no_raw: bool = False,
        force: bool = False,
        timeout: float = 600.0,
        log: Callable[[str], None] = print,
    ) -> None:
        self.runner = runner
        self.out_dir = Path(out_dir)
        self.checksum = checksum
        self.partitions_spec = partitions_spec
        self.no_raw = no_raw
        self.force = force
        self.timeout = timeout
        self.log = log

    def _fetch_device_info(self) -> dict:
        info = {}
        for key, field in (
            ("ro.product.model", "model"),
            ("ro.build.display.id", "build_display_id"),
            ("ro.product.device", "product_device"),
        ):
            cmd = f"getprop {key} 2>/dev/null || /system/bin/getprop {key} 2>/dev/null"
            try:
                val = self.runner.run_text(cmd, timeout=30.0).strip().splitlines()
                val = val[-1].strip() if val else ""
            except BackupError:
                val = ""
            if not val and key in ("ro.product.model", "ro.build.display.id"):
                prop_key = "ro.product.model" if key == "ro.product.model" else "ro.build.display.id"
                grep_cmd = f"grep '^{prop_key}=' /system/build.prop 2>/dev/null || true"
                try:
                    raw = self.runner.run_text(grep_cmd, timeout=30.0).strip()
                    if "=" in raw:
                        val = raw.split("=", 1)[1].strip()
                except BackupError:
                    pass
            info[field] = val
        return info

    def _detect_dd(self) -> str:
        out = self.runner.run_text(
            "command -v dd 2>/dev/null || { [ -x /sbin/busybox ] && echo /sbin/busybox-dd; }", timeout=30.0
        ).strip()
        if "/sbin/busybox-dd" in out:
            return "/sbin/busybox dd"
        return "dd"

    def _dd_supports_status_none(self, dd_cmd: str) -> bool:
        # Probe purely against /dev/null; writes nothing to any partition.
        cmd = f"{dd_cmd} if=/dev/null bs=65536 status=none >/dev/null 2>&1"
        try:
            self.runner.run_text(cmd, timeout=30.0)
            return True
        except BackupError:
            return False

    def _detect_checksum_tool(self) -> Optional[tuple[str, str]]:
        """Return (label, command_prefix) or None.

        Always computes local SHA-256 regardless of device-side checksum tool.
        """
        if self.checksum == "none":
            return None
        candidates: List[tuple[str, str]] = []
        if self.checksum in ("auto", "sha256"):
            candidates.extend([("sha256", "sha256sum"), ("sha256", "/sbin/busybox sha256sum")])
        if self.checksum in ("auto", "md5"):
            candidates.extend([("md5", "md5sum"), ("md5", "/sbin/busybox md5sum")])
        for label, prefix in candidates:
            # sha256sum and md5sum both read stdin when given no file args.
            stdin_probe = f"printf '' | {prefix} >/dev/null 2>&1"
            try:
                self.runner.run_text(stdin_probe, timeout=30.0)
                return (label, prefix)
            except BackupError:
                continue
        if self.checksum in ("sha256", "md5"):
            raise BackupError(
                f"--checksum {self.checksum} requested, but no matching checksum tool "
                "was found on the speaker (neither standalone nor /sbin/busybox)."
            )
        self.log("WARNING: no device-side sha256sum/md5sum found; recording local SHA-256 only.")
        return None

    def run(self) -> dict:
        if not self.out_dir.exists():
            self.out_dir.mkdir(parents=True, exist_ok=True)
        if not self.out_dir.is_dir() or not os.access(self.out_dir, os.W_OK):
            raise BackupError(f"--out directory is not a writable local directory: {self.out_dir}")

        mtd_text = self.runner.run_text("cat /proc/mtd", timeout=60.0)
        all_partitions = parse_proc_mtd(mtd_text)
        selected = select_partitions(self.partitions_spec, all_partitions)

        # Validate expected sizes against reference firmware (warn only if other build).
        for p in selected:
            ref = REFERENCE_LAYOUT.get(p.index)
            if ref is not None and (ref[0] != p.size or ref[1] != p.name):
                self.log(
                    f"WARNING: mtd{p.index} is {p.name} size {p.size} (0x{p.size:x}); verified "
                    f"reference layout has {ref[1]} size {ref[0]} (0x{ref[0]:x}). "
                    "Using /proc/mtd sizes from this device (authoritative)."
                )

        # Refuse to overwrite any existing outputs BEFORE transferring bytes.
        destinations = {p: self.out_dir / p.filename() for p in selected}
        protected = [dest for dest in destinations.values() if dest.exists()]
        extra_meta = [self.out_dir / "manifest.json", self.out_dir / "SHA256SUMS.txt"]
        protected.extend(p for p in extra_meta if p.exists())
        if protected and not self.force:
            listing = ", ".join(str(p) for p in protected)
            raise BackupError(
                f"Refusing to overwrite existing backup files without --force: {listing}"
            )

        device_info = self._fetch_device_info()
        dd_cmd = self._detect_dd()
        status_none = self._dd_supports_status_none(dd_cmd)
        checksum_tool = self._detect_checksum_tool()

        manifest = {
            "created_utc": datetime.now(timezone.utc).isoformat(),
            "host": self.runner.destination.split("@")[-1],
            "ssh_destination": self.runner.destination,
            "tool": "backup_partitions.py (read-only Linux MTD reads over ssh stdout; no SFTP/scp)",
            "device": device_info,
            "partitions_spec": self.partitions_spec,
            "source_nodes": "mtdblock" if self.no_raw else "mtd-char",
            "oob_included": False,
            "dd_status_none": status_none,
            "checksum_requested": self.checksum,
            "device_checksum_tool": checksum_tool[0] if checksum_tool else None,
            "reference_firmware": "OPENMASTER.1.52.40 (build 138277) - other builds may differ",
            "privacy_warning": (
                "PRIVATE: backups contain factory MACs/calibration, Wi-Fi credentials, "
                "account tokens, and personal data. Never upload publicly."
            ),
            "notes": [
                "Linear MTD data-area dump without OOB/spare bytes.",
                "mtd6 (factory) is device-unique: never restore another unit's mtd6.",
                "mtd7 (data) was live/mounted; 'sync' was run first; image is crash-consistent.",
            ],
            "partitions": [],
            "complete": False,
        }
        manifest_path = self.out_dir / "manifest.json"

        def write_manifest() -> None:
            tmp_manifest = manifest_path.with_suffix(".json.tmp")
            tmp_manifest.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp_manifest, manifest_path)

        write_manifest()
        sha_lines: List[str] = []

        all_ok = True
        for p in selected:
            dest = destinations[p]
            partial = dest.with_name(dest.name + ".part")
            node = p.node_block if self.no_raw else p.node_char
            if p.index == 7:
                # Flush OS dirty pages before reading live UBIFS data partition.
                self.runner.run_text("sync", timeout=60.0)

            self.log(
                f"Reading {node} ({p.name}, expected {p.size} bytes) -> {dest.name} ..."
            )
            dd_parts = [dd_cmd, f"if={node}", "bs=65536"]
            if status_none:
                dd_parts.append("status=none")
            dd_remote = " ".join(dd_parts) + " 2>/dev/null"
            data = self.runner.run_binary(dd_remote, timeout=self.timeout)

            actual_size = len(data)
            size_match = actual_size == p.size
            sha256_local = hashlib.sha256(data).hexdigest()
            entry = {
                "mtd": p.index,
                "name": p.name,
                "file": dest.name,
                "size": actual_size,
                "expected_size": p.size,
                "size_match": size_match,
                "sha256": sha256_local,
                "remote_checksum_type": checksum_tool[0] if checksum_tool else None,
                "remote_checksum": None,
                "checksum_match": None,
            }

            if not size_match:
                partial.write_bytes(data)
                entry["error"] = (
                    f"Byte count {actual_size} != expected {p.size} (possible bad blocks or read error; "
                    f"unverified bytes left in {partial.name})"
                )
                manifest["partitions"].append(entry)
                manifest["complete"] = False
                write_manifest()
                raise BackupError(f"mtd{p.index} ({p.name}): {entry['error']}")

            checksum_match: Optional[bool] = None
            if checksum_tool is not None:
                algo, prefix = checksum_tool
                remote_out = self.runner.run_text(f"{prefix} {node}", timeout=self.timeout)
                expected_len = 64 if algo == "sha256" else 32
                match = re.search(rf"\b([0-9A-Fa-f]{{{expected_len}}})\b", remote_out)
                remote_hex = match.group(1).lower() if match else None
                entry["remote_checksum"] = remote_hex
                local_digest = sha256_local if algo == "sha256" else hashlib.md5(data).hexdigest()
                checksum_match = remote_hex is not None and remote_hex == local_digest.lower()
                entry["checksum_match"] = checksum_match

            if checksum_match is False:
                partial.write_bytes(data)
                entry["error"] = "Device-side checksum does not match local download checksum"
                manifest["partitions"].append(entry)
                manifest["complete"] = False
                write_manifest()
                raise BackupError(
                    f"mtd{p.index} ({p.name}): checksum mismatch between device and local download; "
                    f"unverified data kept in {partial.name} (NOT promoted to {dest.name})"
                )

            partial.write_bytes(data)
            os.replace(partial, dest)
            manifest["partitions"].append(entry)
            sha_lines.append(f"{sha256_local}  {dest.name}")
            write_manifest()
            self.log(f"OK mtd{p.index} ({p.name}): {actual_size} bytes, SHA-256 {sha256_local}")

        manifest["complete"] = all_ok and len(manifest["partitions"]) == len(selected)
        write_manifest()
        sums_tmp = (self.out_dir / "SHA256SUMS.txt").with_suffix(".txt.tmp")
        sums_tmp.write_text("\n".join(sha_lines) + "\n", encoding="utf-8")
        os.replace(sums_tmp, self.out_dir / "SHA256SUMS.txt")
        self.log(
            f"Backup complete ({len(selected)} partitions). Manifest: {manifest_path}\n"
            "REMINDER: keep these backups private and offline. They contain factory data, "
            "Wi-Fi credentials, and account tokens."
        )
        return manifest


def _default_host() -> Optional[str]:
    return os.environ.get("HERMES_SSH_HOST")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--host", default=_default_host(), help="Speaker IP/hostname (or env HERMES_SSH_HOST)")
    p.add_argument("--user", default="root", help="SSH user (default: root)")
    p.add_argument("--port", type=int, default=2222, help="SSH port on speaker (default: 2222)")
    p.add_argument("--identity", help="Path to SSH private key (e.g. ~/.ssh/l05g_ecdsa)")
    p.add_argument("--known-hosts", help="Custom known_hosts file path")
    p.add_argument(
        "--strict-host-key-checking",
        default="accept-new",
        choices=["accept-new", "yes", "no"],
        help="StrictHostKeyChecking value (default: accept-new)",
    )
    p.add_argument("--ssh-opt", action="append", default=[], help="Extra -o SSH option (repeatable)")
    p.add_argument("--ssh-bin", default="ssh", help="SSH client executable (default: ssh from PATH)")
    p.add_argument("--out", type=Path, required=True, help="Local directory for backup files (must be writable)")
    p.add_argument(
        "--partitions",
        default="all",
        help="Comma-separated mtd indices (0,3) or names (boot,system), 'mtd0' accepted, or 'all' (default: all)",
    )
    p.add_argument(
        "--no-raw",
        action="store_true",
        help="Use /dev/mtdblockN block nodes instead of /dev/mtdN char nodes (still Linux data-area "
        "reads without OOB; raw NAND OOB backup requires U-Boot nand read.raw - see UNLOCKING.md)",
    )
    p.add_argument(
        "--checksum",
        choices=["auto", "sha256", "md5", "none"],
        default="auto",
        help="Device-side checksum verification (default: auto = sha256 if present, else md5)",
    )
    p.add_argument("--force", action="store_true", help="Allow overwriting existing backup files in --out")
    p.add_argument("--timeout", type=float, default=600.0, help="Timeout per partition transfer in seconds (default: 600)")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.host:
        print("ERROR: --host is required (or set env HERMES_SSH_HOST)", file=sys.stderr)
        return 2
    try:
        runner = SshRunner(
            host=args.host,
            user=args.user,
            port=args.port,
            identity=args.identity,
            known_hosts=args.known_hosts,
            strict_host_key_checking=args.strict_host_key_checking,
            extra_ssh_opts=args.ssh_opt,
            ssh_bin=args.ssh_bin,
        )
        tool = BackupTool(
            runner,
            args.out,
            checksum=args.checksum,
            partitions_spec=args.partitions,
            no_raw=args.no_raw,
            force=args.force,
            timeout=args.timeout,
        )
        tool.run()
        return 0
    except BackupError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
