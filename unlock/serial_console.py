#!/usr/bin/env python3
"""Cross-platform UART / U-Boot / ramfs console tool for the Xiaomi L05G speaker.

Works on Linux, macOS, and Windows through ``pyserial`` (115200 8N1 by default,
3.3 V USB-to-UART adapter only). Includes:

* ``interactive``  - full-duplex terminal bridge (exit locally with Ctrl-]).
* ``send``         - send automated commands and wait for regexes / prompts.
* ``enter-ramfs``  - interrupt U-Boot with CR bursts and boot a non-persistent
                     BusyBox ``ash`` root shell via ``rdinit`` in RAM only
                     (never runs ``saveenv``).
* ``md-dump``      - dump RAM loaded into U-Boot into a local binary file using
                     chunked ``md.b`` (or ``md``) with per-chunk CRC32 checks.

Safety model:
  * ``saveenv`` (in any case or whitespace form) and ``env save`` are HARD-BLOCKED
    on every programmatic command path. No flag or confirmation can bypass this.
  * NAND/flash write or erase commands (``nand write``, ``nand erase``,
    ``nand scrub``, ``flash``, ``mmc write``, ``sf write`` ...) are blocked by
    default and additionally require an explicit interactive confirmation
    phrase on a TTY even if ``--allow-dangerous-nand-write`` is passed. The
    unlocking procedure in this repository never writes NAND from U-Boot.
  * ``interactive`` is a raw byte passthrough of your own keystrokes (just like
    picocom/minicom). Automated guards apply to all programmatic sends.

Exit codes: 0 = success, 1 = console/parse/IO error, 2 = timeout, 3 = safety refusal.
"""

from __future__ import annotations

import argparse
import codecs
import os
import re
import sys
import time
import zlib
from pathlib import Path
from typing import Callable, List, Optional, Pattern, Protocol, Sequence, TextIO, Tuple

try:  # Package import (`python -m unlock.serial_console`)
    from .uboot_md import UbootParseError, parse_crc32, parse_md_dump
except ImportError:  # Direct script import (`python serial_console.py`)
    from uboot_md import UbootParseError, parse_crc32, parse_md_dump

DEFAULT_BAUD = 115200
DEFAULT_UBOOT_PROMPT = r"axg_s420_v1_gva#"
DEFAULT_RAMFS_PROMPT = r"(?:^|[\r\n])[^\r\n#]{0,60}# ?"
EXIT_KEY = 0x1D  # Ctrl-]
CTRL_C = b"\x03"
CR = b"\r"

CONFIRM_DANGEROUS_PHRASE = "ALLOW NAND FLASH WRITE"

# Hard-coded guards (case-insensitive). ``\b`` treats ';', '&', '|', whitespace,
# and quotes as boundaries so `printenv; SAVEENV`, ` SAVEENV`, `saveenv 1`, and
# `env\t save` are all caught.
_SAVEENV_RE = re.compile(r"\bsaveenv\b|\benv\s+save\b", re.IGNORECASE)
_NAND_DANGER_RE = re.compile(
    r"\bnand\s+(?:write|erase|scrub)\b|\bflash\b|\bmmc\s+write\b|\bsf\s+(?:write|erase|update)\b",
    re.IGNORECASE,
)


class ConsoleError(Exception):
    """Base error for console failures (exit code 1)."""


class ConsoleTimeoutError(ConsoleError):
    """Raised when an expected pattern or shell does not arrive in time (exit 2)."""


class SafetyViolation(ConsoleError):
    """Raised when a command violates safety policy (exit 3)."""


def ensure_static_allowed(
    command: str,
    *,
    allow_dangerous_nand_write: bool = False,
) -> None:
    """Non-interactive policy check (single line, saveenv ban, dangerous flag).

    Does NOT require the confirmation phrase yet; used to fail fast on an entire
    batch of commands BEFORE any serial I/O begins. ``confirm_dangerous_command``
    still enforces the interactive phrase right before transmitting a dangerous
    command.
    """
    if "\r" in command or "\n" in command:
        raise SafetyViolation("Refusing to send multi-line command payload")
    if _SAVEENV_RE.search(command):
        raise SafetyViolation(
            "Refused to transmit 'saveenv' / 'env save': writing U-Boot environment to "
            "flash is permanently blocked by this tool (no override exists)."
        )
    if _NAND_DANGER_RE.search(command) and not allow_dangerous_nand_write:
        raise SafetyViolation(
            f"Refused dangerous NAND/flash write command {command!r}. "
            "This repository's procedures never write NAND from U-Boot."
        )


def ensure_safe_command(
    command: str,
    *,
    allow_dangerous_nand_write: bool = False,
    confirmed_interactively: bool = False,
) -> None:
    """Validate a single-line command before transmitting it programmatically.

    ``saveenv`` / ``env save`` can never be allowed, regardless of flags.
    Dangerous NAND/flash commands additionally require interactive confirmation.
    """
    ensure_static_allowed(command, allow_dangerous_nand_write=allow_dangerous_nand_write)
    if _NAND_DANGER_RE.search(command) and not confirmed_interactively:
        raise SafetyViolation(
            f"Refused dangerous NAND/flash write command {command!r}: "
            "explicit interactive confirmation phrase was not provided."
        )


def confirm_dangerous_command(
    command: str,
    *,
    allow_dangerous_nand_write: bool,
    input_fn: Optional[Callable[[str], str]] = None,
) -> None:
    """Enforce the two-step dangerous NAND command gate before transmission."""
    # Raises immediately (without prompting!) for saveenv, and for dangerous
    # commands when the flag is missing.
    ensure_static_allowed(command, allow_dangerous_nand_write=allow_dangerous_nand_write)
    if not _NAND_DANGER_RE.search(command):
        return

    # Never read confirmation from a pipe or redirected file.
    if input_fn is None:
        if not sys.stdin.isatty():
            raise SafetyViolation(
                "Dangerous NAND/flash commands require an interactive TTY confirmation; "
                "non-interactive stdin is refused."
            )
        input_fn = input

    print("=" * 72, file=sys.stderr)
    print("WARNING: DANGEROUS U-BOOT NAND/FLASH WRITE COMMAND REQUESTED", file=sys.stderr)
    print(f"Command: {command}", file=sys.stderr)
    print("Normal unlocking and backup procedures NEVER use this command.", file=sys.stderr)
    print("A wrong write/erase to bootloader can permanently brick this device.", file=sys.stderr)
    print(f'Type exactly "{CONFIRM_DANGEROUS_PHRASE}" to proceed (anything else aborts):', file=sys.stderr)
    print("=" * 72, file=sys.stderr)
    try:
        answer = input_fn("Confirmation: ")
    except (EOFError, KeyboardInterrupt) as exc:
        raise SafetyViolation("Interactive confirmation aborted; command NOT sent.") from exc
    if answer != CONFIRM_DANGEROUS_PHRASE:
        raise SafetyViolation("Confirmation phrase did not match; command NOT sent.")
    ensure_safe_command(command, allow_dangerous_nand_write=True, confirmed_interactively=True)


class Transport(Protocol):
    """Minimal byte transport interface (implemented by pyserial and test fakes)."""

    def read(self, max_bytes: int = 65536) -> bytes:
        ...

    def write(self, data: bytes) -> int:
        ...

    def close(self) -> None:
        ...


class SerialTransport:
    """Thin pyserial wrapper (115200 8N1, no flow control, non-blocking reads)."""

    def __init__(self, port: str, baud: int = DEFAULT_BAUD) -> None:
        try:
            import serial  # Imported lazily so tests do not require pyserial.
        except ImportError as exc:
            raise ConsoleError(
                "pyserial is required for live serial ports. Install it with "
                "'python3 -m pip install pyserial'."
            ) from exc
        try:
            self._ser = serial.Serial(
                port=port,
                baudrate=baud,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                timeout=0,
                write_timeout=10,
                xonxoff=False,
                rtscts=False,
                dsrdtr=False,
            )
            # Reference setup keeps DTR/RTS deasserted (avoids resetting boards
            # or holding some USB-UART adapters in a strange state).
            try:
                self._ser.dtr = False
                self._ser.rts = False
            except (OSError, serial.SerialException):
                pass
        except Exception as exc:  # serial.SerialException is platform-dependent
            raise ConsoleError(f"Could not open serial port {port!r} at {baud} baud: {exc}") from exc

    def read(self, max_bytes: int = 65536) -> bytes:
        return bytes(self._ser.read(max_bytes))

    def write(self, data: bytes) -> int:
        return int(self._ser.write(data))

    def close(self) -> None:
        self._ser.close()

    def reset_input_buffer(self) -> None:
        self._ser.reset_input_buffer()


class _LogWriter:
    """Session log writer with optional regex redaction on complete lines."""

    def __init__(self, path: Optional[Path], redact: Sequence[str]) -> None:
        self._fh: Optional[TextIO] = None
        self._pending = ""
        self._redact = [re.compile(p) for p in redact]
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = path.open("a", encoding="utf-8", newline="")
            self._fh.write(f"\n===== serial_console.py session start {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n")

    def write(self, text: str) -> None:
        if self._fh is None:
            return
        if not self._redact:
            self._fh.write(text)
            self._fh.flush()
            return
        self._pending += text
        while "\n" in self._pending:
            line, self._pending = self._pending.split("\n", 1)
            for pattern in self._redact:
                line = pattern.sub("<REDACTED>", line)
            self._fh.write(line + "\n")
        self._fh.flush()

    def close(self) -> None:
        if self._fh is not None:
            if self._pending:
                for pattern in self._redact:
                    self._pending = pattern.sub("<REDACTED>", self._pending)
                self._fh.write(self._pending)
                self._pending = ""
            self._fh.close()
            self._fh = None


def line_anchored_prompt_regex(prompt_pattern: str) -> str:
    """Anchor a prompt pattern to the start of a line (after CR or LF)."""
    return r"(?:^|[\r\n])[ \t]*(?:" + prompt_pattern + r")[ \t]*"


class Console:
    """High-level serial protocol helper over an injectable byte transport."""

    def __init__(
        self,
        transport: Transport,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        log_path: Optional[Path] = None,
        redact: Sequence[str] = (),
        echo: bool = True,
        out: Optional[TextIO] = None,
        err: Optional[TextIO] = None,
        char_delay: float = 0.005,
    ) -> None:
        self.transport = transport
        self.clock = clock
        self.sleep = sleep
        self.echo = echo
        self.out = out if out is not None else sys.stdout
        self.err = err if err is not None else sys.stderr
        self.char_delay = char_delay
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._logger = _LogWriter(log_path, redact)

    def close(self) -> None:
        self._logger.close()
        try:
            self.transport.close()
        except Exception:
            pass

    def info(self, message: str) -> None:
        self.out.write(message + "\n")
        self.out.flush()

    def _emit_bytes(self, data: bytes) -> str:
        text = self._decoder.decode(data)
        if text:
            if self.echo:
                self.out.write(text)
                self.out.flush()
            self._logger.write(text)
        return text

    def poll(self) -> str:
        """Read all currently available bytes without blocking (returns decoded text)."""
        chunks: List[str] = []
        for _ in range(64):  # Bound loop per poll so continuous output cannot starve timeouts.
            try:
                data = self.transport.read(65536)
            except Exception as exc:
                raise ConsoleError(f"Serial read failed: {exc}") from exc
            if not data:
                break
            chunks.append(self._emit_bytes(data))
            if len(data) < 65536:
                break
        return "".join(chunks)

    def drain(self, duration: float = 0.25, poll_interval: float = 0.03) -> str:
        end = self.clock() + max(0.0, duration)
        out: List[str] = []
        while self.clock() < end:
            out.append(self.poll())
            self.sleep(min(poll_interval, max(0.0, end - self.clock())))
        out.append(self.poll())
        return "".join(out)

    def send_raw(self, data: bytes, *, char_delay: Optional[float] = None) -> None:
        delay = self.char_delay if char_delay is None else char_delay
        try:
            if delay and delay > 0 and len(data) > 1:
                for byte in data:
                    self.transport.write(bytes([byte]))
                    self.sleep(delay)
            else:
                self.transport.write(data)
        except Exception as exc:
            raise ConsoleError(f"Serial write failed: {exc}") from exc

    def prepare_command(
        self,
        command: str,
        *,
        allow_dangerous_nand_write: bool = False,
        input_fn: Optional[Callable[[str], str]] = None,
    ) -> None:
        confirm_dangerous_command(
            command,
            allow_dangerous_nand_write=allow_dangerous_nand_write,
            input_fn=input_fn,
        )

    def send_line(
        self,
        command: str,
        *,
        char_delay: Optional[float] = None,
        allow_dangerous_nand_write: bool = False,
        input_fn: Optional[Callable[[str], str]] = None,
    ) -> None:
        self.prepare_command(
            command,
            allow_dangerous_nand_write=allow_dangerous_nand_write,
            input_fn=input_fn,
        )
        self.send_raw(command.encode("utf-8") + CR, char_delay=char_delay)

    def read_until(
        self,
        pattern: str | Pattern[str],
        timeout: float,
        *,
        flags: int = 0,
        max_buffer: int = 8 * 1024 * 1024,
        prefix: str = "",
    ) -> Tuple[str, re.Match[str]]:
        if isinstance(pattern, str):
            compiled = re.compile(pattern, flags)
        elif flags:
            compiled = re.compile(pattern.pattern, pattern.flags | flags)
        else:
            compiled = pattern
        buf = prefix
        deadline = self.clock() + max(0.0, timeout)
        while True:
            m = compiled.search(buf)
            if m:
                return buf, m
            now = self.clock()
            if now >= deadline:
                raise ConsoleTimeoutError(
                    f"Timed out after {timeout:.1f}s waiting for {compiled.pattern!r}. "
                    f"Last output: {buf[-600:]!r}"
                )
            got = self.poll()
            if got:
                buf += got
                if len(buf) > max_buffer:
                    # Keep enough trailing context for multiline matches while
                    # bounding RAM on runaway output.
                    keep = max(65536, min(len(buf), max_buffer // 2))
                    buf = buf[-keep:]
            else:
                self.sleep(min(0.03, max(0.0, deadline - self.clock())))

    def run_expect(
        self,
        command: str,
        expect: str | Pattern[str],
        timeout: float,
        *,
        allow_dangerous_nand_write: bool = False,
        input_fn: Optional[Callable[[str], str]] = None,
    ) -> str:
        self.send_line(
            command,
            allow_dangerous_nand_write=allow_dangerous_nand_write,
            input_fn=input_fn,
        )
        buf, _ = self.read_until(expect, timeout)
        return buf

    def run_shell_command(
        self,
        command: str,
        timeout: float,
        *,
        tag_index: int = 1,
        allow_dangerous_nand_write: bool = False,
        input_fn: Optional[Callable[[str], str]] = None,
    ) -> str:
        """Run a POSIX shell command and wait for a non-echoable completion marker.

        The marker uses ``${V}`` so the echoed command line contains literal
        ``${V}`` and can never satisfy the expected expanded marker string.
        """
        val = f"HK{tag_index}Z{int(self.clock() * 1000) % 100000}"
        marker = f"{val}DONE"
        expect_re = re.compile(r"(?:^|[\r\n])" + re.escape(marker) + r"(?:\r?$)")
        # Send user command, then marker command on the next input line so exit
        # codes and semicolons in user command cannot hide completion.
        self.send_line(
            command,
            allow_dangerous_nand_write=allow_dangerous_nand_write,
            input_fn=input_fn,
        )
        self.send_line(f"V={val}; echo ${{V}}DONE")
        buf, _ = self.read_until(expect_re, timeout, flags=re.MULTILINE)
        return buf

    def interactive(self, *, duration: Optional[float] = None) -> int:
        """Full-duplex terminal bridge. Local exit key: Ctrl-] (0x1d).

        On POSIX the local terminal is put in raw mode and restored in a
        ``finally`` block even on exceptions. On Windows ``msvcrt`` is imported
        only inside that branch. Ctrl-C (0x03) is forwarded to the speaker.
        """
        exit_key = bytes([EXIT_KEY]).decode("latin-1")
        self.info(
            "Entering interactive console (raw keystroke passthrough). "
            "Press Ctrl-] (Ctrl+']') to exit this tool."
        )
        start = self.clock()
        is_windows = os.name == "nt"
        old_termios = None
        stdin_fd: Optional[int] = None

        if not is_windows:
            import termios
            import tty

            try:
                stdin_fd = sys.stdin.fileno()
            except (AttributeError, OSError, ValueError):
                stdin_fd = 0  # Fallback to fd 0 when sys.stdin wrapper has no fileno.
            try:
                is_tty = sys.stdin.isatty()
            except Exception:
                is_tty = False
            if is_tty:
                old_termios = termios.tcgetattr(stdin_fd)
                tty.setraw(stdin_fd)
        try:
            while True:
                if duration is not None and self.clock() - start >= duration:
                    break
                got_in = False
                if is_windows:
                    import msvcrt  # Windows-only import inside Windows branch.

                    while msvcrt.kbhit():
                        ch = msvcrt.getwch()
                        if ch == exit_key:
                            self.info("\nExiting interactive console (Ctrl-]).")
                            return 0
                        self.transport.write(ch.encode("utf-8", errors="replace"))
                        got_in = True
                else:
                    import select

                    assert stdin_fd is not None
                    ready, _, _ = select.select([stdin_fd], [], [], 0.02)
                    if ready:
                        raw = os.read(stdin_fd, 4096)
                        if not raw:
                            break
                        if EXIT_KEY.to_bytes(1, "little") in raw:
                            # Forward bytes before Ctrl-] then stop cleanly.
                            before = raw.split(bytes([EXIT_KEY]), 1)[0]
                            if before:
                                self.send_raw(before, char_delay=0)
                            self.info("\nExiting interactive console (Ctrl-]).")
                            return 0
                        self.send_raw(raw, char_delay=0)
                        got_in = True

                rx = self.poll()
                if not got_in and not rx:
                    self.sleep(0.02 if is_windows else 0.005)
        except KeyboardInterrupt:
            # Outside raw mode (e.g. Windows or non-tty stdin), Ctrl-C exits tool.
            self.info("\nInterrupted (Ctrl-C); leaving interactive console.")
        finally:
            if old_termios is not None and stdin_fd is not None:
                import termios

                termios.tcsetattr(stdin_fd, termios.TCSADRAIN, old_termios)
            self.info("\nInteractive console closed; serial device still open until session exits.")
        return 0

    def _uboot_prompt_regex(self, uboot_prompt: str) -> Pattern[str]:
        try:
            inner = re.compile(uboot_prompt)
        except re.error as exc:
            raise ConsoleError(f"Invalid --uboot-prompt regex {uboot_prompt!r}: {exc}") from exc
        return re.compile(r"(?:^|[\r\n])[ \t]*(?:" + inner.pattern + r")[ \t]*")

    def sync_uboot_prompt(self, uboot_prompt: str, timeout: float = 10.0) -> None:
        prompt_re = self._uboot_prompt_regex(uboot_prompt)
        self.send_raw(CTRL_C, char_delay=0)
        self.sleep(0.15)
        self.drain(0.15)
        self.send_raw(CR, char_delay=0)
        self.read_until(prompt_re, timeout)

    def enter_ramfs(
        self,
        *,
        uboot_prompt: str = DEFAULT_UBOOT_PROMPT,
        shell_prompt: str = DEFAULT_RAMFS_PROMPT,
        already_in_uboot: bool = False,
        interrupt_duration: float = 60.0,
        shell_timeout: float = 90.0,
        cmd_timeout: float = 30.0,
        probe_interval: float = 2.0,
        cmds: Sequence[str] = (),
        interactive: bool = False,
        interactive_duration: Optional[float] = None,
        allow_dangerous_nand_write: bool = False,
        input_fn: Optional[Callable[[str], str]] = None,
    ) -> int:
        uboot_re = self._uboot_prompt_regex(uboot_prompt)
        try:
            shell_re = re.compile(shell_prompt)
        except re.error as exc:
            raise ConsoleError(f"Invalid --shell-prompt regex {shell_prompt!r}: {exc}") from exc

        # Pre-validate user commands before touching the speaker at all.
        for c in cmds:
            ensure_static_allowed(c, allow_dangerous_nand_write=allow_dangerous_nand_write)

        if already_in_uboot:
            self.info("Assuming speaker is already at the U-Boot prompt (--already-in-uboot).")
            self.sync_uboot_prompt(uboot_prompt, timeout=10.0)
        else:
            self.info(
                "Power-cycle the speaker NOW (unplug and reconnect its original 12 V PSU).\n"
                "Sending carriage returns (CR) continuously to interrupt U-Boot autoboot..."
            )
            deadline = self.clock() + interrupt_duration
            acc = ""
            found = False
            while self.clock() < deadline:
                self.send_raw(CR, char_delay=0)
                self.sleep(0.06)
                acc += self.poll()
                if len(acc) > 65536:
                    acc = acc[-32768:]
                if uboot_re.search(acc):
                    found = True
                    break
            if not found:
                raise ConsoleTimeoutError(
                    f"U-Boot prompt ({uboot_prompt}) not seen within {interrupt_duration:.0f}s. "
                    "Check 3.3 V USB-UART wiring (adapter TX -> TP63, RX -> TP65, GND -> GND, "
                    "NO VCC), 115200 8N1 settings, and power-cycle timing."
                )

        self.info("U-Boot prompt detected. Verifying prompt is stable...")
        self.sleep(0.4)
        self.drain(0.2)
        self.send_raw(CR, char_delay=0)
        self.read_until(uboot_re, timeout=8.0)

        # Stage 1: set bootargs in RAM only (never saveenv).
        set_cmd = "setenv bootargs ${bootargs} rdinit=/sbin/busybox -- ash -s"
        self.info("Setting bootargs in RAM only (no saveenv; power cycle reverts to stock)...")
        self.send_line(set_cmd)
        set_out, _ = self.read_until(uboot_re, timeout=20.0)
        lines_after_echo = set_out.splitlines()[1:]
        joined_after = "\n".join(lines_after_echo)
        if re.search(r"unknown command|syntax error|\busage\b|\berror\b", joined_after, re.IGNORECASE):
            raise ConsoleError(f"U-Boot rejected setenv bootargs: {joined_after[-400:]!r}")
        if "rdinit=/sbin/busybox" not in set_out:
            raise ConsoleError("setenv command echo not observed on serial; refusing to continue")

        self.info("Verifying bootargs with printenv bootargs...")
        self.send_line("printenv bootargs")
        pe_out, _ = self.read_until(uboot_re, timeout=15.0)
        bootarg_lines = [
            ln.strip()
            for ln in pe_out.splitlines()
            if re.match(r"^\s*bootargs\s*[=:]", ln)
        ]
        bootarg_text = "\n".join(bootarg_lines)
        if "rdinit=/sbin/busybox" not in bootarg_text or "-- ash -s" not in bootarg_text:
            raise ConsoleError(
                "printenv bootargs output did not confirm 'rdinit=/sbin/busybox -- ash -s'; "
                f"refusing to run storeboot. Observed: {pe_out[-400:]!r}"
            )

        self.info("Bootargs verified. Running 'run storeboot' (boots kernel; no flash writes)...")
        self.send_line("run storeboot")
        # Do NOT wait for U-Boot prompt now; kernel is booting. Probe with a
        # non-echoable marker so echoed commands can never fake a shell.
        deadline = self.clock() + shell_timeout
        attempt = 0
        ready = False
        pending = ""
        last_probe = self.clock() - probe_interval
        while self.clock() < deadline:
            pending += self.poll()
            if len(pending) > 262144:
                pending = pending[-131072:]
            if attempt > 0 and f"R{attempt}QEND" in pending:
                ready = True
                break
            now = self.clock()
            if now - last_probe >= probe_interval:
                attempt += 1
                last_probe = now
                self.send_raw(f"V=R{attempt}Q; echo ${{V}}END".encode("ascii") + CR, char_delay=0)
            else:
                self.sleep(min(0.05, max(0.0, deadline - now)))

        if not ready:
            raise ConsoleTimeoutError(
                f"Ramfs BusyBox ash shell did not respond within {shell_timeout:.0f}s after "
                "'run storeboot'. Check kernel boot log above (does bootargs contain "
                "rdinit=/sbin/busybox -- ash -s? Is console=/dev/ttyS... present?)."
            )

        self.info("Root shell in RAM responded. Synchronizing shell prompt...")
        self.sleep(0.2)
        self.drain(0.2)
        # Confirm synchronous round-trip with another non-echoable marker and prompt.
        sync_val = "HZSYNC9"
        self.send_line(f"V={sync_val}; echo ${{V}}Q")
        self.read_until(r"(?:^|[\r\n])HZSYNC9Q(?:\r?$)", timeout=cmd_timeout, flags=re.MULTILINE)
        self.drain(0.15)
        self.info("Ramfs root shell ready (PID 1 BusyBox ash via rdinit).")

        for idx, c in enumerate(cmds, start=1):
            self.info(f"Running command {idx}/{len(cmds)}: {c}")
            self.run_shell_command(
                c,
                timeout=cmd_timeout,
                tag_index=idx,
                allow_dangerous_nand_write=allow_dangerous_nand_write,
                input_fn=input_fn,
            )

        if interactive:
            return self.interactive(duration=interactive_duration)
        self.info(
            "Session commands finished. Use 'interactive' to continue on the console, "
            "or power-cycle the speaker to boot stock firmware (bootargs were never saved)."
        )
        return 0

    def _uboot_cmd(
        self,
        command: str,
        timeout: float,
        prompt_re: Pattern[str],
        *,
        allow_dangerous_nand_write: bool = False,
        input_fn: Optional[Callable[[str], str]] = None,
    ) -> str:
        self.send_line(
            command,
            allow_dangerous_nand_write=allow_dangerous_nand_write,
            input_fn=input_fn,
        )
        buf, _ = self.read_until(prompt_re, timeout, max_buffer=32 * 1024 * 1024)
        return buf

    def _read_crc32_chunk(
        self,
        addr: int,
        size: int,
        timeout: float,
        prompt_re: Pattern[str],
    ) -> int:
        out = self._uboot_cmd(f"crc32 0x{addr:08x} 0x{size:x}", timeout, prompt_re)
        return parse_crc32(out)

    def uboot_md_dump(
        self,
        out_path: Path,
        *,
        start: int = 0x01080000,
        size: int = 0x210000,
        chunk_size: int = 0x10000,
        fmt: str = "md.b",
        endian: str = "little",
        load_cmds: Sequence[str] = (),
        retries: int = 5,
        cmd_timeout: float = 60.0,
        load_timeout: float = 180.0,
        dump_timeout: float = 180.0,
        whole_crc: bool = True,
        force: bool = False,
        uboot_prompt: str = DEFAULT_UBOOT_PROMPT,
        already_at_prompt: bool = False,
        allow_dangerous_nand_write: bool = False,
        input_fn: Optional[Callable[[str], str]] = None,
        raw_log_path: Optional[Path] = None,
    ) -> dict:
        if fmt not in ("md.b", "md"):
            raise ConsoleError(f"Unsupported dump format {fmt!r}")
        if start < 0 or size <= 0 or chunk_size <= 0:
            raise ConsoleError("start must be >= 0 and size/chunk-size must be > 0")
        if retries < 1:
            raise ConsoleError("retries must be >= 1")
        out_path = Path(out_path)
        partial_path = out_path.with_name(out_path.name + ".part")
        for p in (out_path, partial_path):
            if p.exists() and not force:
                raise ConsoleError(f"Output file {p} already exists (pass --force to overwrite)")

        # Pre-check all explicit load commands against the non-interactive
        # safety policy BEFORE touching serial so saveenv can never be
        # half-executed in a sequence. Interactive confirmation for any
        # dangerous command still happens per-command inside send_line.
        for lc in load_cmds:
            ensure_static_allowed(lc, allow_dangerous_nand_write=allow_dangerous_nand_write)

        prompt_re = self._uboot_prompt_regex(uboot_prompt)
        if already_at_prompt:
            self.send_raw(CR, char_delay=0)
            self.read_until(prompt_re, timeout=10.0)
        else:
            self.sync_uboot_prompt(uboot_prompt, timeout=15.0)

        def run_loads() -> None:
            for lc in load_cmds:
                self.info(f"U-Boot load command: {lc}")
                out = self._uboot_cmd(
                    lc,
                    load_timeout,
                    prompt_re,
                    allow_dangerous_nand_write=allow_dangerous_nand_write,
                    input_fn=input_fn,
                )
                if re.search(r"\bfailed\b|\berror\b", out.split("\n", 1)[-1], re.IGNORECASE):
                    raise ConsoleError(f"U-Boot load command reported an error: {out[-500:]!r}")

        if load_cmds:
            self.info(
                "WARNING: executing user-supplied --load-cmd command(s) in U-Boot. "
                "Only read-only NAND->RAM loads (e.g. nand read.raw) belong here."
            )
            run_loads()

        whole_before: Optional[int] = None
        if whole_crc:
            whole_before = self._read_crc32_chunk(start, size, load_timeout, prompt_re)
            self.info(f"Whole-buffer CRC32 before dump: {whole_before:08x}")

        out_path.parent.mkdir(parents=True, exist_ok=True)
        raw_log_fh = raw_log_path.open("w", encoding="utf-8") if raw_log_path else None
        md_cmd_name = "md.b" if fmt == "md.b" else "md"
        total_written = 0
        try:
            with partial_path.open("wb") as fh:
                for offset in range(0, size, chunk_size):
                    clen = min(chunk_size, size - offset)
                    addr = start + offset
                    accepted: Optional[bytes] = None
                    last_err = ""
                    for attempt in range(1, retries + 1):
                        try:
                            expected_crc = self._read_crc32_chunk(addr, clen, cmd_timeout, prompt_re)
                            cmd = f"{md_cmd_name} 0x{addr:08x} 0x{clen:x}"
                            dump_out = self._uboot_cmd(cmd, dump_timeout, prompt_re)
                            if raw_log_fh is not None:
                                raw_log_fh.write(f"\n===== attempt {attempt} {cmd} =====\n")
                                raw_log_fh.write(dump_out)
                                raw_log_fh.flush()
                            data = parse_md_dump(
                                dump_out,
                                fmt=fmt,
                                endian=endian,
                                start=addr,
                                size=clen,
                            )
                            actual_crc = zlib.crc32(data) & 0xFFFFFFFF
                            if actual_crc != expected_crc:
                                raise UbootParseError(
                                    f"CRC32 mismatch for chunk at 0x{addr:08x}: "
                                    f"decoded {actual_crc:08x} != U-Boot {expected_crc:08x}"
                                )
                            accepted = data
                            break
                        except (ConsoleTimeoutError, UbootParseError) as exc:
                            last_err = str(exc)
                            self.info(
                                f"Chunk offset 0x{offset:x} attempt {attempt}/{retries} failed "
                                f"({last_err}); aborting dump output and retrying chunk..."
                            )
                            self.sync_uboot_prompt(uboot_prompt, timeout=15.0)
                    if accepted is None:
                        raise ConsoleError(
                            f"Failed to read verified chunk at RAM 0x{addr:08x} "
                            f"(size 0x{clen:x}) after {retries} attempts. Last error: {last_err}. "
                            f"Partial verified data saved in {partial_path}"
                        )
                    fh.write(accepted)
                    fh.flush()
                    total_written += len(accepted)
                    pct = (total_written / size) * 100.0
                    self.info(
                        f"Chunk {offset // chunk_size + 1} OK "
                        f"({total_written}/{size} bytes, {pct:.1f}%)"
                    )

            whole_after: Optional[int] = None
            whole_match: Optional[bool] = None
            if whole_crc:
                # Re-load RAM from source (if --load-cmd given) and compare CRC
                # before vs after to detect source change or RAM corruption.
                if load_cmds:
                    run_loads()
                whole_after = self._read_crc32_chunk(start, size, load_timeout, prompt_re)
                whole_match = whole_after == whole_before
                self.info(
                    f"Whole-buffer CRC32 after dump: {whole_after:08x} "
                    f"(match={str(whole_match).lower()})"
                )
                if not whole_match:
                    raise ConsoleError(
                        f"Whole-buffer CRC32 changed during dump "
                        f"({whole_before:08x} != {whole_after:08x}); discarding .part as final backup. "
                        f"Raw partial data left at {partial_path}"
                    )

            os.replace(partial_path, out_path)
            import hashlib

            payload = out_path.read_bytes()
            meta = {
                "start": f"0x{start:08x}",
                "size": len(payload),
                "format": fmt,
                "endian": endian,
                "chunk_size": chunk_size,
                "whole_crc32_before": f"{whole_before:08x}" if whole_before is not None else None,
                "whole_crc32_after": f"{whole_after:08x}" if whole_after is not None else None,
                "whole_crc_match": whole_match,
                "file_crc32": f"{zlib.crc32(payload) & 0xFFFFFFFF:08x}",
                "sha256": hashlib.sha256(payload).hexdigest(),
            }
            import json

            meta_path = out_path.with_name(out_path.name + ".meta.json")
            meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
            self.info(f"Dump complete and verified: {out_path} ({len(payload)} bytes)")
            self.info(f"SHA-256: {meta['sha256']}  CRC32: {meta['file_crc32']}")
            self.info(f"Metadata written to {meta_path}")
            return meta
        finally:
            if raw_log_fh is not None:
                raw_log_fh.close()


def _open_transport_from_args(args: argparse.Namespace, transport_factory: Optional[Callable[[argparse.Namespace], Transport]]) -> Transport:
    if transport_factory is not None:
        return transport_factory(args)
    return SerialTransport(args.port, args.baud)


def _add_common_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--port", required=True, help="Serial port (e.g. /dev/ttyUSB0, /dev/cu.usbserial-*, COM3)")
    sub.add_argument("--baud", type=int, default=DEFAULT_BAUD, help=f"Baud rate (default: {DEFAULT_BAUD})")
    sub.add_argument("--log", type=Path, help="Append raw session output to this log file")
    sub.add_argument(
        "--redact",
        action="append",
        default=[],
        help="Regex pattern to replace with <REDACTED> in --log file lines (repeatable; off by default)",
    )
    sub.add_argument("--timeout", type=float, default=30.0, help="Per-command default timeout in seconds")
    sub.add_argument("--char-delay", type=float, default=0.005, help="Delay between transmitted characters in seconds (default: 0.005)")


def _add_safety_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument(
        "--allow-dangerous-nand-write",
        action="store_true",
        help="Allow dangerous NAND write/erase commands ONLY after typing an interactive "
        "confirmation phrase (saveenv stays hard-blocked even with this flag)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    p_int = subparsers.add_parser("interactive", help="Full-duplex terminal bridge (Ctrl-] exits)")
    _add_common_args(p_int)
    p_int.add_argument("--duration", type=float, default=None, help="Optional auto-exit after N seconds")

    p_send = subparsers.add_parser("send", help="Send commands and wait for --expect regexes or prompt")
    _add_common_args(p_send)
    p_send.add_argument("--cmd", action="append", default=[], help="Command to send (repeatable)")
    p_send.add_argument("--expect", action="append", default=[], help="Regex expected after corresponding --cmd (repeatable)")
    p_send.add_argument("--prompt", default=DEFAULT_UBOOT_PROMPT, help=f"Default prompt regex when --expect not given ('' uses shell marker mode; default: {DEFAULT_UBOOT_PROMPT})")
    _add_safety_args(p_send)

    p_ram = subparsers.add_parser("enter-ramfs", help="Interrupt U-Boot with CR and boot non-persistent ramfs root shell")
    _add_common_args(p_ram)
    p_ram.add_argument("--already-in-uboot", action="store_true", help="Skip power-cycle CR burst loop; speaker is already at U-Boot")
    p_ram.add_argument("--uboot-prompt", default=DEFAULT_UBOOT_PROMPT, help=f"U-Boot prompt regex (default: {DEFAULT_UBOOT_PROMPT})")
    p_ram.add_argument(
        "--interrupt-window",
        "--interrupt-duration",
        dest="interrupt_duration",
        type=float,
        default=60.0,
        help="Seconds to send CR bursts and wait for U-Boot prompt (default: 60)",
    )
    p_ram.add_argument("--shell-prompt", default=DEFAULT_RAMFS_PROMPT, help="Ramfs shell prompt regex used for diagnostics")
    p_ram.add_argument("--shell-timeout", type=float, default=90.0, help="Seconds to wait for ramfs shell after 'run storeboot' (default: 90)")
    p_ram.add_argument("--cmd", action="append", default=[], help="Shell command to run once ramfs root shell is ready (repeatable)")
    p_ram.add_argument("--cmd-timeout", type=float, default=30.0, help="Timeout per --cmd after shell is ready (default: 30)")
    p_ram.add_argument("--probe-interval", type=float, default=2.0, help="Seconds between shell readiness probes (default: 2)")
    p_ram.add_argument("--interactive", action="store_true", help="Drop into interactive console after ramfs shell is ready")
    p_ram.add_argument("--duration", type=float, default=None, help="Optional auto-exit seconds for --interactive")
    _add_safety_args(p_ram)

    p_md = subparsers.add_parser("md-dump", help="Chunked CRC-verified U-Boot md.b/md dump of RAM to a local binary file")
    _add_common_args(p_md)
    p_md.add_argument("--out", type=Path, required=True, help="Local output binary file")
    p_md.add_argument("--start", type=lambda s: int(s, 0), default=0x01080000, help="RAM start address in U-Boot (default: 0x01080000, verified loadaddr)")
    p_md.add_argument("--size", type=lambda s: int(s, 0), default=0x210000, help="Byte count to dump from RAM (default: 0x210000 = 2162688 raw mtd0 incl. OOB)")
    p_md.add_argument("--chunk-size", type=lambda s: int(s, 0), default=0x10000, help="Chunk size in bytes (default: 0x10000 = 64 KiB)")
    p_md.add_argument("--format", choices=["md.b", "md"], default="md.b", help="U-Boot dump command format (default: md.b)")
    p_md.add_argument("--endian", choices=["little", "big"], default="little", help="Word endianness when --format md (default: little for ARM AXG)")
    p_md.add_argument(
        "--load-cmd",
        action="append",
        default=[],
        help="Explicit read-only U-Boot command to load NAND into RAM before reading "
        "(repeatable, e.g. 'nand read.raw ${loadaddr} 0x00000000 0x400'; never nand write)",
    )
    p_md.add_argument("--retries", type=int, default=5, help="Per-chunk retries on CRC/parse failure (default: 5)")
    p_md.add_argument("--load-timeout", type=float, default=180.0, help="Timeout for --load-cmd / whole-buffer crc32 (default: 180)")
    p_md.add_argument("--dump-timeout", type=float, default=None, help="Timeout per chunk md.b/md dump (default: 10x --timeout, min 180s)")
    p_md.add_argument("--no-whole-crc", action="store_true", help="Skip whole-buffer CRC32 before/after consistency check")
    p_md.add_argument("--uboot-prompt", default=DEFAULT_UBOOT_PROMPT, help=f"U-Boot prompt regex (default: {DEFAULT_UBOOT_PROMPT})")
    p_md.add_argument("--already-at-prompt", action="store_true", help="Do not send initial Ctrl-C before dumping")
    p_md.add_argument("--raw-log", type=Path, default=None, help="Optional path to save raw md hex text output")
    p_md.add_argument("--force", action="store_true", help="Overwrite existing output file")
    _add_safety_args(p_md)

    return parser


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    transport_factory: Optional[Callable[[argparse.Namespace], Transport]] = None,
    input_fn: Optional[Callable[[str], str]] = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    out: Optional[TextIO] = None,
    err: Optional[TextIO] = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    out_stream = out if out is not None else sys.stdout
    err_stream = err if err is not None else sys.stderr

    transport: Optional[Transport] = None
    console: Optional[Console] = None
    try:
        transport = _open_transport_from_args(args, transport_factory)
        console = Console(
            transport,
            clock=clock,
            sleep=sleep,
            log_path=args.log,
            redact=args.redact,
            echo=True,
            out=out_stream,
            err=err_stream,
            char_delay=args.char_delay,
        )

        if args.subcommand == "interactive":
            return console.interactive(duration=args.duration)

        if args.subcommand == "send":
            cmds: List[str] = args.cmd
            expects: List[str] = args.expect
            if len(expects) > len(cmds):
                err_stream.write("ERROR: more --expect patterns than --cmd commands\n")
                return 1
            if not cmds:
                for exp in expects:
                    console.read_until(exp, args.timeout)
                return 0
            # Static safety validation for ALL commands before sending the first one.
            for cmd in cmds:
                ensure_static_allowed(cmd, allow_dangerous_nand_write=args.allow_dangerous_nand_write)
            prompt_re_str = line_anchored_prompt_regex(args.prompt) if args.prompt else ""
            for idx, cmd in enumerate(cmds):
                if idx < len(expects):
                    expect_pat = expects[idx]
                elif prompt_re_str:
                    expect_pat = re.compile(prompt_re_str)
                else:
                    # Shell marker mode (ash on ramfs): non-echoable marker.
                    console.run_shell_command(
                        cmd,
                        timeout=args.timeout,
                        tag_index=idx + 1,
                        allow_dangerous_nand_write=args.allow_dangerous_nand_write,
                        input_fn=input_fn,
                    )
                    continue
                console.run_expect(
                    cmd,
                    expect_pat,
                    timeout=args.timeout,
                    allow_dangerous_nand_write=args.allow_dangerous_nand_write,
                    input_fn=input_fn,
                )
            return 0

        if args.subcommand == "enter-ramfs":
            return console.enter_ramfs(
                uboot_prompt=args.uboot_prompt,
                shell_prompt=args.shell_prompt,
                already_in_uboot=args.already_in_uboot,
                interrupt_duration=args.interrupt_duration,
                shell_timeout=args.shell_timeout,
                cmd_timeout=args.cmd_timeout,
                probe_interval=args.probe_interval,
                cmds=args.cmd,
                interactive=args.interactive,
                interactive_duration=args.duration,
                allow_dangerous_nand_write=args.allow_dangerous_nand_write,
                input_fn=input_fn,
            )

        if args.subcommand == "md-dump":
            dump_timeout = (
                args.dump_timeout
                if args.dump_timeout is not None
                else max(180.0, args.timeout * 10.0)
            )
            console.uboot_md_dump(
                args.out,
                start=args.start,
                size=args.size,
                chunk_size=args.chunk_size,
                fmt=args.format,
                endian=args.endian,
                load_cmds=args.load_cmd,
                retries=args.retries,
                cmd_timeout=args.timeout,
                load_timeout=args.load_timeout,
                dump_timeout=dump_timeout,
                whole_crc=not args.no_whole_crc,
                force=args.force,
                uboot_prompt=args.uboot_prompt,
                already_at_prompt=args.already_at_prompt,
                allow_dangerous_nand_write=args.allow_dangerous_nand_write,
                input_fn=input_fn,
                raw_log_path=args.raw_log,
            )
            return 0

        err_stream.write(f"ERROR: unknown subcommand {args.subcommand!r}\n")
        return 1
    except SafetyViolation as exc:
        err_stream.write(f"SAFETY REFUSAL: {exc}\n")
        return 3
    except ConsoleTimeoutError as exc:
        err_stream.write(f"TIMEOUT: {exc}\n")
        return 2
    except (ConsoleError, UbootParseError) as exc:
        err_stream.write(f"ERROR: {exc}\n")
        return 1
    finally:
        if console is not None:
            console.close()
        elif transport is not None:
            try:
                transport.close()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
