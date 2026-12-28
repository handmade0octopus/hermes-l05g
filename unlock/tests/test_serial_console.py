"""Unit tests for serial_console.py (safety guards, fake UART state machine, md-dump)."""

from __future__ import annotations

import hashlib
import io
import os
import re
import zlib
from pathlib import Path
from typing import List

import pytest

import serial_console
from serial_console import (
    CONFIRM_DANGEROUS_PHRASE,
    Console,
    ConsoleTimeoutError,
    SafetyViolation,
    ensure_safe_command,
    main,
)


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            self.t += seconds


def ascii_col(data: bytes) -> str:
    return "".join(chr(b) if 0x20 <= b < 0x7E else "." for b in data)


def uboot_mdb_lines(data: bytes, start: int) -> str:
    lines = []
    for off in range(0, len(data), 16):
        chunk = data[off : off + 16]
        lines.append(f"{start + off:08x}: {' '.join(f'{b:02x}' for b in chunk)}  {ascii_col(chunk)}")
    return "\r\n".join(lines) + "\r\n"


def uboot_md_lines(data: bytes, start: int) -> str:
    lines = []
    for off in range(0, len(data), 16):
        chunk = data[off : off + 16]
        words = [int.from_bytes(chunk[i : i + 4], "little") for i in range(0, len(chunk), 4)]
        hex_words = " ".join(f"{w:08x}" for w in words)
        lines.append(f"{start + off:08x}: {hex_words}  {ascii_col(chunk)}")
    return "\r\n".join(lines) + "\r\n"


class FakeSpeakerSerial:
    """Scripted serial device simulating U-Boot 2015.01 -> kernel boot -> BusyBox ash.

    Tracks every byte written by the PC and every command line executed by U-Boot
    or ash, so tests can prove exact command order and absence of saveenv.
    """

    def __init__(
        self,
        clock: FakeClock,
        *,
        initial_mode: str = "off",
        loadaddr: int = 0x01080000,
        boot_delay: float = 2.0,
    ) -> None:
        self.clock = clock
        self.mode = initial_mode
        self.loadaddr = loadaddr
        self.boot_delay = boot_delay
        self.bootargs = "console=ttyS1,115200n8 ubi.mtd=7 root=/dev/ram0 rw"
        self.env: dict[str, str] = {}
        self.rx = bytearray()
        self.line_buf = bytearray()
        self.queued_ash_lines: List[str] = []
        self.scheduled: list[tuple[float, object]] = []
        self.uboot_cmds: List[str] = []
        self.ash_cmds: List[str] = []
        self.raw_written = bytearray()
        self.ram = bytearray(48 * 1024 * 1024)  # covers loadaddr 0x01080000 + chunks
        self.nand_raw = b""
        self.corrupt_md_attempts: dict[int, int] = {}  # addr -> number of times to corrupt
        self.corrupt_md_calls: dict[int, int] = {}
        self.closed = False
        self.off_cr_count = 0

        if initial_mode == "uboot":
            self.rx.extend(b"U-Boot 2015.01\r\naxg_s420_v1_gva# ")

    def _run_due(self) -> None:
        now = self.clock.now()
        still = []
        for due, payload in self.scheduled:
            if due <= now:
                if callable(payload):
                    payload()
                else:
                    self.rx.extend(payload)  # type: ignore[arg-type]
            else:
                still.append((due, payload))
        self.scheduled = still

    def read(self, max_bytes: int = 65536) -> bytes:
        self._run_due()
        n = min(max_bytes, len(self.rx))
        out = bytes(self.rx[:n])
        del self.rx[:n]
        return out

    def write(self, data: bytes) -> int:
        self.raw_written.extend(data)
        for b in data:
            self._handle_byte(b)
        return len(data)

    def close(self) -> None:
        self.closed = True

    def _prompt(self) -> str:
        return "axg_s420_v1_gva# " if self.mode == "uboot" else "/ # "

    def _handle_byte(self, b: int) -> None:
        if self.mode == "off":
            if b == 0x0D:
                self.off_cr_count += 1
            if self.off_cr_count >= 2:
                self.mode = "uboot"
                self.rx.extend(
                    b"GXG:BL1 (synthetic boot rom log)\r\n"
                    b"U-Boot 2015.01 (L05G test mock)\r\n"
                    b"axg_s420_v1_gva# "
                )
            return

        if self.mode == "booting":
            # Kernel booting: input buffered by tty, echoed once init opens console.
            if b == 0x0D:
                self.queued_ash_lines.append(self.line_buf.decode("utf-8", errors="replace"))
                self.line_buf.clear()
            else:
                self.line_buf.append(b)
            return

        if b == 0x03:  # Ctrl-C
            self.line_buf.clear()
            self.rx.extend(b"^C\r\n" + self._prompt().encode("ascii"))
            return

        if b == 0x0D:  # CR: execute line
            line = self.line_buf.decode("utf-8", errors="replace")
            self.line_buf.clear()
            self.rx.extend(b"\r\n")
            if self.mode == "uboot":
                self.uboot_cmds.append(line)
                self._exec_uboot(line)
            elif self.mode == "ash":
                self.ash_cmds.append(line)
                self._exec_ash(line)
            if self.mode in ("uboot", "ash"):
                self.rx.extend(self._prompt().encode("ascii"))
            return

        # Normal character: echo back like real serial line discipline.
        self.line_buf.append(b)
        self.rx.append(b)

    def _exec_uboot(self, line: str) -> None:
        s = line.strip()
        if not s:
            return
        if s.startswith("setenv bootargs "):
            val = s[len("setenv bootargs ") :]
            if "${bootargs}" in val:
                self.bootargs = self.bootargs + val.split("${bootargs}", 1)[1]
            else:
                self.bootargs = val
            return
        if s == "printenv bootargs":
            self.rx.extend(f"bootargs={self.bootargs}\r\n".encode("ascii"))
            return
        if s == "printenv loadaddr":
            self.rx.extend(f"loadaddr=0x{self.loadaddr:08x}\r\n".encode("ascii"))
            return
        if s == "nand device 0":
            self.rx.extend(b"NAND device 0 selected\r\n")
            return
        if s.startswith("nand read.raw ") or s.startswith("nand read "):
            parts = s.split()
            addr = self.loadaddr if parts[2] == "${loadaddr}" else int(parts[2], 0)
            src_off = int(parts[3], 0)
            third = int(parts[4], 0)
            nbytes = third * 2112 if s.startswith("nand read.raw ") else third
            chunk = self.nand_raw[src_off : src_off + nbytes]
            if not chunk:
                self.rx.extend(b"NAND read error: failed\r\n")
                return
            self.ram[addr : addr + len(chunk)] = chunk
            self.rx.extend(f"NAND read: {len(chunk)} bytes OK\r\n".encode("ascii"))
            return
        if s.startswith("crc32 "):
            parts = s.split()
            addr = self.loadaddr if parts[1] == "${loadaddr}" else int(parts[1], 0)
            size = int(parts[2], 0)
            crc = zlib.crc32(bytes(self.ram[addr : addr + size])) & 0xFFFFFFFF
            self.rx.extend(f"crc32 for {addr:08x} ... {addr + size - 1:08x} ==> {crc:08x}\r\n".encode("ascii"))
            return
        if s.startswith("md.b ") or s.startswith("md "):
            parts = s.split()
            addr = int(parts[1], 0)
            size = int(parts[2], 0)
            data = bytes(self.ram[addr : addr + size])
            calls = self.corrupt_md_calls.get(addr, 0)
            self.corrupt_md_calls[addr] = calls + 1
            if calls < self.corrupt_md_attempts.get(addr, 0) and len(data) >= 16:
                # Flip a byte in the first hex row to simulate UART corruption.
                bad = bytearray(data)
                bad[4] ^= 0xFF
                data = bytes(bad)
            text = uboot_mdb_lines(data, addr) if s.startswith("md.b ") else uboot_md_lines(data, addr)
            self.rx.extend(text.encode("ascii"))
            return
        if s == "run storeboot":
            self.mode = "booting"

            def finish_boot() -> None:
                self.mode = "ash"
                self.rx.extend(
                    b"BusyBox v1.27.2 (synthetic) built-in shell (ash)\r\n/ # "
                )
                queued, self.queued_ash_lines = self.queued_ash_lines, []
                for qline in queued:
                    if not qline:
                        self.rx.extend(b"\r\n/ # ")
                        continue
                    self.rx.extend(qline.encode("utf-8") + b"\r\n")
                    self.ash_cmds.append(qline)
                    self._exec_ash(qline)
                    self.rx.extend(b"\r\n/ # ")

            self.scheduled.append(
                (self.clock.now() + self.boot_delay * 0.5, b"[    0.0] Linux version 3.x booting ...\r\n")
            )
            self.scheduled.append((self.clock.now() + self.boot_delay, finish_boot))
            return
        self.rx.extend(b"Unknown command '" + s.encode("ascii", errors="replace") + b"'\r\n")

    def _exec_ash(self, line: str) -> None:
        for stmt in line.split(";"):
            part = stmt.strip()
            if not part:
                continue
            m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", part)
            if m:
                self.env[m.group(1)] = m.group(2)
                continue
            if part.startswith("echo "):
                text = part[5:]
                text = re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", lambda mm: self.env.get(mm.group(1), ""), text)
                self.rx.extend(text.encode("utf-8") + b"\r\n")
                continue
            if part == "id":
                self.rx.extend(b"uid=0(root) gid=0(root) groups=0(root)\r\n")
                continue
            self.rx.extend(f"ran: {part}\r\n".encode("utf-8"))


# ---------------------------------------------------------------------------
# Hard safety guards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        "saveenv",
        " SAVEENV",
        "saveenv 1",
        "SAVEENV",
        "\tsaveenv\t",
        "saveenv\r".rstrip("\r"),
        "printenv; saveenv",
        "printenv && SAVEENV 0x1000",
        "saveenv\x0b0",
        "env save",
        "env   save",
        "ENV\tSAVE",
    ],
)
def test_saveenv_hard_blocked_even_with_override_flags(bad: str) -> None:
    with pytest.raises(SafetyViolation):
        ensure_safe_command(bad, allow_dangerous_nand_write=True, confirmed_interactively=True)


@pytest.mark.parametrize("bad", ["saveenv", " SAVEENV", "saveenv 1", "printenv; SAVEENV", "env save"])
def test_saveenv_never_transmitted_by_send_cli(bad: str) -> None:
    clock = FakeClock()
    fake = FakeSpeakerSerial(clock, initial_mode="uboot")

    def forbidden_input(prompt: str) -> str:
        raise AssertionError("input() must never be called for saveenv")

    rc = main(
        [
            "send",
            "--port",
            "FAKE",
            "--cmd",
            bad,
            "--allow-dangerous-nand-write",
        ],
        transport_factory=lambda _args: fake,
        input_fn=forbidden_input,
        clock=clock.now,
        sleep=clock.sleep,
        out=io.StringIO(),
        err=io.StringIO(),
    )
    assert rc == 3  # non-zero safety refusal
    assert bytes(fake.raw_written) == b""
    assert fake.uboot_cmds == []


@pytest.mark.parametrize(
    "dangerous",
    [
        "nand write 0x1080000 0 0x20000",
        "nand write.raw ${loadaddr} 0 0x400",
        "nand erase 0 0x20000",
        "nand erase.part bootloader",
        "flash",
        "flash write 0x1080000 0 0x20000",
        "nand scrub",
        "mmc write 0x1000 0 1",
        "sf write 0x1000 0 0x100",
    ],
)
def test_dangerous_nand_blocked_by_default(dangerous: str) -> None:
    with pytest.raises(SafetyViolation):
        ensure_safe_command(dangerous)
    clock = FakeClock()
    fake = FakeSpeakerSerial(clock, initial_mode="uboot")
    rc = main(
        ["send", "--port", "FAKE", "--cmd", dangerous],
        transport_factory=lambda _a: fake,
        clock=clock.now,
        sleep=clock.sleep,
        out=io.StringIO(),
        err=io.StringIO(),
    )
    assert rc == 3
    assert bytes(fake.raw_written) == b""


def test_dangerous_nand_flag_alone_without_tty_confirmation_refused() -> None:
    clock = FakeClock()
    fake = FakeSpeakerSerial(clock, initial_mode="uboot")
    # input_fn=None -> requires sys.stdin.isatty(), which is False under pytest capture.
    rc = main(
        [
            "send",
            "--port",
            "FAKE",
            "--cmd",
            "nand erase 0 0x20000",
            "--allow-dangerous-nand-write",
        ],
        transport_factory=lambda _a: fake,
        input_fn=None,
        clock=clock.now,
        sleep=clock.sleep,
        out=io.StringIO(),
        err=io.StringIO(),
    )
    assert rc == 3
    assert bytes(fake.raw_written) == b""


def test_dangerous_nand_wrong_phrase_refused() -> None:
    clock = FakeClock()
    fake = FakeSpeakerSerial(clock, initial_mode="uboot")
    rc = main(
        [
            "send",
            "--port",
            "FAKE",
            "--cmd",
            "nand write 0x1080000 0 0x20000",
            "--allow-dangerous-nand-write",
        ],
        transport_factory=lambda _a: fake,
        input_fn=lambda _p: "yes",
        clock=clock.now,
        sleep=clock.sleep,
        out=io.StringIO(),
        err=io.StringIO(),
    )
    assert rc == 3
    assert bytes(fake.raw_written) == b""


def test_dangerous_nand_exact_phrase_allowed_but_saveenv_still_never() -> None:
    clock = FakeClock()
    fake = FakeSpeakerSerial(clock, initial_mode="uboot")
    rc = main(
        [
            "send",
            "--port",
            "FAKE",
            "--cmd",
            "nand write 0x1080000 0 0x20000",
            "--allow-dangerous-nand-write",
        ],
        transport_factory=lambda _a: fake,
        input_fn=lambda _p: CONFIRM_DANGEROUS_PHRASE,
        clock=clock.now,
        sleep=clock.sleep,
        out=io.StringIO(),
        err=io.StringIO(),
    )
    # Sent to fake U-Boot which reports Unknown command -> non-zero or completes;
    # assert it WAS transmitted after valid confirmation.
    assert b"nand write" in bytes(fake.raw_written)

    # Even with exact phrase, saveenv never gets transmitted.
    fake2 = FakeSpeakerSerial(clock, initial_mode="uboot")
    rc2 = main(
        [
            "send",
            "--port",
            "FAKE",
            "--cmd",
            "saveenv",
            "--allow-dangerous-nand-write",
        ],
        transport_factory=lambda _a: fake2,
        input_fn=lambda _p: CONFIRM_DANGEROUS_PHRASE,
        clock=clock.now,
        sleep=clock.sleep,
        out=io.StringIO(),
        err=io.StringIO(),
    )
    assert rc2 == 3
    assert bytes(fake2.raw_written) == b""


@pytest.mark.parametrize(
    "safe",
    [
        "run storeboot",
        "printenv bootargs",
        "setenv bootargs ${bootargs} rdinit=/sbin/busybox -- ash -s",
        "nand read.raw ${loadaddr} 0x00000000 0x400",
        "md.b 0x01080000 0x100",
        "crc32 0x01080000 0x200000",
        "mtdparts",
    ],
)
def test_safe_uboot_commands_allowed(safe: str) -> None:
    ensure_safe_command(safe)


def test_multiline_command_payload_rejected() -> None:
    with pytest.raises(SafetyViolation):
        ensure_safe_command("printenv\nsaveenv")


# ---------------------------------------------------------------------------
# enter-ramfs with scripted UART
# ---------------------------------------------------------------------------


def test_enter_ramfs_full_sequence_order_and_no_saveenv() -> None:
    clock = FakeClock()
    fake = FakeSpeakerSerial(clock, initial_mode="off", boot_delay=3.0)
    out = io.StringIO()
    err = io.StringIO()

    rc = main(
        [
            "enter-ramfs",
            "--port",
            "FAKE",
            "--char-delay",
            "0.001",
            "--probe-interval",
            "0.4",
            "--interrupt-window",
            "30",
            "--cmd",
            "id",
            "--cmd",
            "echo HELLO_RAMFS_DONE",
        ],
        transport_factory=lambda _a: fake,
        clock=clock.now,
        sleep=clock.sleep,
        out=out,
        err=err,
    )
    assert rc == 0, f"rc={rc}, stderr={err.getvalue()}"
    # U-Boot executed exact sequence, in order, with NO saveenv (ignore bare Enter).
    executed_uboot = [c for c in fake.uboot_cmds if c.strip()]
    assert executed_uboot[:3] == [
        "setenv bootargs ${bootargs} rdinit=/sbin/busybox -- ash -s",
        "printenv bootargs",
        "run storeboot",
    ]
    assert "saveenv" not in bytes(fake.raw_written).decode("utf-8", errors="replace").lower()
    assert "rdinit=/sbin/busybox -- ash -s" in fake.bootargs
    assert any(c.strip() == "id" for c in fake.ash_cmds)
    assert any("echo HELLO_RAMFS_DONE" in c for c in fake.ash_cmds)
    assert "Root shell in RAM responded" in out.getvalue()


def test_enter_ramfs_already_in_uboot() -> None:
    clock = FakeClock()
    fake = FakeSpeakerSerial(clock, initial_mode="uboot")
    rc = main(
        [
            "enter-ramfs",
            "--port",
            "FAKE",
            "--already-in-uboot",
            "--char-delay",
            "0",
            "--probe-interval",
            "0.5",
        ],
        transport_factory=lambda _a: fake,
        clock=clock.now,
        sleep=clock.sleep,
        out=io.StringIO(),
        err=io.StringIO(),
    )
    assert rc == 0
    executed_uboot = [c for c in fake.uboot_cmds if c.strip()]
    assert executed_uboot[0] == "setenv bootargs ${bootargs} rdinit=/sbin/busybox -- ash -s"
    assert executed_uboot[1] == "printenv bootargs"
    assert executed_uboot[2] == "run storeboot"


def test_enter_ramfs_refuses_to_boot_if_bootargs_not_confirmed() -> None:
    class BadBootargsSerial(FakeSpeakerSerial):
        def _exec_uboot(self, line: str) -> None:
            if line.strip() == "printenv bootargs":
                # Simulate U-Boot ignoring setenv or corrupting bootargs.
                self.rx.extend(b"bootargs=console=ttyS1,115200n8\r\n")
                return
            super()._exec_uboot(line)

    clock = FakeClock()
    fake = BadBootargsSerial(clock, initial_mode="uboot")
    rc = main(
        ["enter-ramfs", "--port", "FAKE", "--already-in-uboot", "--char-delay", "0"],
        transport_factory=lambda _a: fake,
        clock=clock.now,
        sleep=clock.sleep,
        out=io.StringIO(),
        err=io.StringIO(),
    )
    assert rc == 1
    assert "run storeboot" not in fake.uboot_cmds  # never booted half-configured args


def test_enter_ramfs_echo_only_cannot_fake_shell() -> None:
    clock = FakeClock()

    class EchoPromptFake:
        """Echoes every char; prints U-Boot prompt on CR until storeboot, then echoes only."""

        def __init__(self) -> None:
            self.rx = bytearray(b"axg_s420_v1_gva# ")
            self.mode = "uboot"
            self.buf = bytearray()
            self.sent = bytearray()
            self.bootargs = "console=ttyS1,115200n8"

        def read(self, max_bytes: int = 65536) -> bytes:
            out = bytes(self.rx[:max_bytes])
            del self.rx[:max_bytes]
            return out

        def write(self, data: bytes) -> int:
            self.sent.extend(data)
            for b in data:
                self.rx.append(b)
                if self.mode == "uboot":
                    if b == 0x03:
                        self.buf.clear()
                        self.rx.extend(b"^C\r\naxg_s420_v1_gva# ")
                    elif b == 0x0D:
                        line = self.buf.decode("utf-8", errors="ignore")
                        self.buf.clear()
                        s = line.strip()
                        if s == "run storeboot":
                            self.mode = "echo_only"
                            continue
                        if s.startswith("setenv bootargs "):
                            self.bootargs += " rdinit=/sbin/busybox -- ash -s"
                        elif s == "printenv bootargs":
                            self.rx.extend(f"bootargs={self.bootargs}\r\n".encode("ascii"))
                        self.rx.extend(b"\r\naxg_s420_v1_gva# ")
                    else:
                        self.buf.append(b)
                else:
                    pass  # In echo_only mode never emit prompt or execute.
            return len(data)

        def close(self) -> None:
            pass

    fake = EchoPromptFake()
    err = io.StringIO()
    rc = main(
        [
            "enter-ramfs",
            "--port",
            "FAKE",
            "--already-in-uboot",
            "--char-delay",
            "0",
            "--shell-timeout",
            "15",
            "--probe-interval",
            "0.5",
        ],
        transport_factory=lambda _a: fake,
        clock=clock.now,
        sleep=clock.sleep,
        out=io.StringIO(),
        err=err,
    )
    assert rc == 2  # timed out waiting for real shell execution
    assert "did not respond" in err.getvalue()


def test_enter_ramfs_saveenv_in_post_cmd_blocked_before_any_serial_io() -> None:
    clock = FakeClock()
    fake = FakeSpeakerSerial(clock, initial_mode="uboot")
    rc = main(
        [
            "enter-ramfs",
            "--port",
            "FAKE",
            "--already-in-uboot",
            "--cmd",
            "saveenv",
            "--allow-dangerous-nand-write",
        ],
        transport_factory=lambda _a: fake,
        clock=clock.now,
        sleep=clock.sleep,
        out=io.StringIO(),
        err=io.StringIO(),
    )
    assert rc == 3
    assert bytes(fake.raw_written) == b""


# ---------------------------------------------------------------------------
# send and logging
# ---------------------------------------------------------------------------


def test_send_commands_with_expect_and_timeout_exit_codes(tmp_path: Path) -> None:
    clock = FakeClock()
    fake = FakeSpeakerSerial(clock, initial_mode="uboot")
    log_file = tmp_path / "session.log"

    rc = main(
        [
            "send",
            "--port",
            "FAKE",
            "--cmd",
            "printenv bootargs",
            "--expect",
            r"bootargs=.*ubi\.mtd=7",
            "--char-delay",
            "0",
            "--log",
            str(log_file),
        ],
        transport_factory=lambda _a: fake,
        clock=clock.now,
        sleep=clock.sleep,
        out=io.StringIO(),
        err=io.StringIO(),
    )
    assert rc == 0
    assert "bootargs=" in log_file.read_text(encoding="utf-8")

    fake2 = FakeSpeakerSerial(clock, initial_mode="uboot")
    err = io.StringIO()
    rc2 = main(
        [
            "send",
            "--port",
            "FAKE",
            "--cmd",
            "printenv bootargs",
            "--expect",
            "THIS_WILL_NEVER_APPEAR_987",
            "--timeout",
            "2",
            "--char-delay",
            "0",
        ],
        transport_factory=lambda _a: fake2,
        clock=clock.now,
        sleep=clock.sleep,
        out=io.StringIO(),
        err=err,
    )
    assert rc2 == 2
    assert "Timed out" in err.getvalue()


def test_log_redact_redacts_secrets_in_log_only(tmp_path: Path) -> None:
    clock = FakeClock()
    fake = FakeSpeakerSerial(clock, initial_mode="ash")
    log_file = tmp_path / "redacted.log"
    rc = main(
        [
            "send",
            "--port",
            "FAKE",
            "--prompt",
            "",
            "--cmd",
            "echo SECRETVALUE123",
            "--redact",
            r"SECRETVALUE\d+",
            "--log",
            str(log_file),
            "--char-delay",
            "0",
        ],
        transport_factory=lambda _a: fake,
        clock=clock.now,
        sleep=clock.sleep,
        out=io.StringIO(),
        err=io.StringIO(),
    )
    assert rc == 0
    content = log_file.read_text(encoding="utf-8")
    assert "SECRETVALUE123" not in content
    assert "<REDACTED>" in content


def test_interactive_exits_cleanly_on_ctrl_right_bracket(monkeypatch: pytest.MonkeyPatch) -> None:
    if os.name == "nt":
        pytest.skip("POSIX pipe test")
    r_fd, w_fd = os.pipe()
    os.write(w_fd, b"hello" + bytes([0x1D]) + b"after-exit")
    os.close(w_fd)
    # Make fd 0 a pipe temporarily via dup2 so select/fileno work.
    saved_stdin = os.dup(0)
    try:
        os.dup2(r_fd, 0)
        clock = FakeClock()
        fake = FakeSpeakerSerial(clock, initial_mode="ash")
        console = Console(fake, clock=clock.now, sleep=clock.sleep, echo=False, out=io.StringIO())
        try:
            rc = console.interactive(duration=5.0)
        finally:
            console.close()
        assert rc == 0
        assert bytes(fake.raw_written) == b"hello"
    finally:
        os.dup2(saved_stdin, 0)
        os.close(saved_stdin)
        os.close(r_fd)


# ---------------------------------------------------------------------------
# md-dump (chunked CRC-verified U-Boot RAM dump)
# ---------------------------------------------------------------------------


def test_md_dump_raw_nand_roundtrip_with_load_cmd_and_crc(tmp_path: Path) -> None:
    import json

    clock = FakeClock()
    fake = FakeSpeakerSerial(clock, initial_mode="uboot")
    # Full raw mtd0 with OOB: 1024 pages * (2048 data + 64 OOB) = 0x210000 bytes.
    size = 0x210000
    fake.nand_raw = bytes(((i * 31 + (i >> 8)) & 0xFF) for i in range(size))
    out_bin = tmp_path / "mtd0-raw-oob.bin"
    raw_log = tmp_path / "raw-md.log"

    err = io.StringIO()
    rc = main(
        [
            "md-dump",
            "--port",
            "FAKE",
            "--out",
            str(out_bin),
            "--start",
            "0x01080000",
            "--size",
            "0x210000",
            "--chunk-size",
            "0x10000",
            "--load-cmd",
            "nand device 0",
            "--load-cmd",
            "nand read.raw ${loadaddr} 0x00000000 0x400",
            "--char-delay",
            "0",
            "--raw-log",
            str(raw_log),
        ],
        transport_factory=lambda _a: fake,
        clock=clock.now,
        sleep=clock.sleep,
        out=io.StringIO(),
        err=err,
    )
    assert rc == 0, f"rc={rc}, stderr={err.getvalue()}"
    payload = out_bin.read_bytes()
    assert len(payload) == 2162688
    assert payload == fake.nand_raw
    meta = json.loads((tmp_path / "mtd0-raw-oob.bin.meta.json").read_text(encoding="utf-8"))
    assert meta["whole_crc_match"] is True
    assert meta["sha256"] == hashlib.sha256(payload).hexdigest()
    assert raw_log.exists() and "01080000:" in raw_log.read_text(encoding="utf-8")
    sent_text = bytes(fake.raw_written).decode("utf-8", errors="replace").lower()
    assert "saveenv" not in sent_text
    assert "nand write" not in sent_text


def test_md_dump_exact_bytes_and_retries_and_force(tmp_path: Path) -> None:
    clock = FakeClock()
    fake = FakeSpeakerSerial(clock, initial_mode="uboot")
    size = 0x21000  # 3 chunks of 0x10000, 0x10000, 0x1000
    fake.nand_raw = bytes(((i * 17) ^ (i >> 5)) & 0xFF for i in range(size))
    out_bin = tmp_path / "mtd0-part-raw.bin"

    # Inject serial corruption on first md.b of first chunk and second chunk.
    fake.corrupt_md_attempts[0x01080000] = 1
    fake.corrupt_md_attempts[0x01090000] = 1

    # Use exact byte count load command (nand read of exact size).
    args = [
        "md-dump",
        "--port",
        "FAKE",
        "--out",
        str(out_bin),
        "--start",
        "0x01080000",
        "--size",
        hex(size),
        "--chunk-size",
        "0x10000",
        "--load-cmd",
        f"nand read 0x01080000 0x00000000 {hex(size)}",
        "--char-delay",
        "0",
    ]
    err = io.StringIO()
    rc = main(args, transport_factory=lambda _a: fake, clock=clock.now, sleep=clock.sleep, out=io.StringIO(), err=err)
    assert rc == 0, f"rc={rc}, stderr={err.getvalue()}"
    assert out_bin.read_bytes() == fake.nand_raw[:size]
    assert fake.corrupt_md_calls[0x01080000] >= 2  # retried after corruption
    assert not (tmp_path / (out_bin.name + ".part")).exists()

    # Refuse overwrite without --force (no serial writes happen).
    fake_before = len(fake.raw_written)
    rc2 = main(args, transport_factory=lambda _a: fake, clock=clock.now, sleep=clock.sleep, out=io.StringIO(), err=io.StringIO())
    assert rc2 == 1
    assert len(fake.raw_written) == fake_before


def test_md_dump_md_word_format_little_endian(tmp_path: Path) -> None:
    clock = FakeClock()
    fake = FakeSpeakerSerial(clock, initial_mode="uboot")
    size = 0x400
    fake.ram[0x01080000 : 0x01080000 + size] = bytes((i * 3) & 0xFF for i in range(size))
    out_bin = tmp_path / "words.bin"
    rc = main(
        [
            "md-dump",
            "--port",
            "FAKE",
            "--out",
            str(out_bin),
            "--start",
            "0x01080000",
            "--size",
            hex(size),
            "--chunk-size",
            "0x200",
            "--format",
            "md",
            "--already-at-prompt",
            "--char-delay",
            "0",
        ],
        transport_factory=lambda _a: fake,
        clock=clock.now,
        sleep=clock.sleep,
        out=io.StringIO(),
        err=io.StringIO(),
    )
    assert rc == 0
    assert out_bin.read_bytes() == bytes(fake.ram[0x01080000 : 0x01080000 + size])


def test_md_dump_blocks_dangerous_load_cmd_before_serial(tmp_path: Path) -> None:
    clock = FakeClock()
    out_bin = tmp_path / "should_not_exist.bin"

    # 1) saveenv never runs even with flag + exact confirmation phrase; zero serial bytes.
    fake = FakeSpeakerSerial(clock, initial_mode="uboot")
    rc = main(
        [
            "md-dump",
            "--port",
            "FAKE",
            "--out",
            str(out_bin),
            "--size",
            "0x1000",
            "--load-cmd",
            "saveenv",
            "--allow-dangerous-nand-write",
        ],
        transport_factory=lambda _a: fake,
        input_fn=lambda _p: CONFIRM_DANGEROUS_PHRASE,
        clock=clock.now,
        sleep=clock.sleep,
        out=io.StringIO(),
        err=io.StringIO(),
    )
    assert rc == 3
    assert bytes(fake.raw_written) == b""
    assert not out_bin.exists()

    # 2) nand write without flag -> static pre-check refuses with zero serial bytes.
    fake2 = FakeSpeakerSerial(clock, initial_mode="uboot")
    rc2 = main(
        [
            "md-dump",
            "--port",
            "FAKE",
            "--out",
            str(out_bin),
            "--size",
            "0x1000",
            "--load-cmd",
            "nand write 0x1080000 0 0x20000",
        ],
        transport_factory=lambda _a: fake2,
        clock=clock.now,
        sleep=clock.sleep,
        out=io.StringIO(),
        err=io.StringIO(),
    )
    assert rc2 == 3
    assert bytes(fake2.raw_written) == b""
    assert not out_bin.exists()

    # 3) nand write with flag but WRONG confirmation phrase -> never sends the write.
    fake3 = FakeSpeakerSerial(clock, initial_mode="uboot")
    rc3 = main(
        [
            "md-dump",
            "--port",
            "FAKE",
            "--out",
            str(out_bin),
            "--size",
            "0x1000",
            "--load-cmd",
            "nand write 0x1080000 0 0x20000",
            "--allow-dangerous-nand-write",
        ],
        transport_factory=lambda _a: fake3,
        input_fn=lambda _p: "no",
        clock=clock.now,
        sleep=clock.sleep,
        out=io.StringIO(),
        err=io.StringIO(),
    )
    assert rc3 == 3
    assert b"nand write" not in bytes(fake3.raw_written)
    assert not out_bin.exists()
