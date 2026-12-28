#!/usr/bin/env python3
"""External volume control for the Xiaomi L05G speaker (Hermes tool helper).

Usage:
  speaker_volume.py 0..100   set manual volume (daemon snaps to steps of 10)
  speaker_volume.py auto     switch to automatic volume mode
  speaker_volume.py up       volume +10
  speaker_volume.py down     volume -10
  speaker_volume.py status   print daemon STATUS (queries speaker via SSH)

Volume changes are sent over tokenized TCP port 8767 on the speaker (no SSH needed).
Only `status` uses SSH to query the local daemon client binary on the speaker.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

from bridge_config import read_or_create_token


def send_control(host: str, port: int, token: str, command: str) -> str:
    payload = f"{token} {command}\n".encode("utf-8")
    with socket.create_connection((host, port), timeout=5) as sock:
        sock.sendall(payload)
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        # control-loop.sh uses busybox nc -e per connection; command scripts
        # normally do not write back, so do not block waiting for a reply.
        return "sent"


def status_via_ssh(ssh_target: str, ssh_port: int, ssh_key: str | None, daemon_path: str) -> str:
    cmd = [
        "ssh",
        "-o", "ConnectTimeout=5",
        "-o", "BatchMode=yes",
        "-p", str(ssh_port),
    ]
    if ssh_key:
        cmd += ["-i", str(Path(ssh_key).expanduser())]
    cmd += [ssh_target, f"{daemon_path} STATUS"]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
    if result.returncode != 0:
        raise RuntimeError(
            f"SSH STATUS query failed (exit {result.returncode}): {result.stderr.strip()[:300]}. "
            "Set --ssh-target / HERMES_SSH_TARGET and --ssh-port / HERMES_SSH_PORT (and SSH key) "
            "for root access to the speaker. Volume set/up/down/auto work over TCP without SSH."
        )
    return result.stdout.strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", nargs="?", default="status", help="0..100, auto, up, down, or status")
    parser.add_argument("--speaker", default=os.environ.get("HERMES_SPEAKER_IP", ""), help="Speaker IP/hostname (or HERMES_SPEAKER_IP)")
    parser.add_argument("--port", type=int, default=int(os.environ.get("HERMES_SPEAKER_NOTIFY_PORT", "8767")), help="Speaker TCP control port (default 8767)")
    parser.add_argument("--token-file", default=os.environ.get("HERMES_SPEAKER_TOKEN_FILE", ""), help="Bridge/speaker token file")
    parser.add_argument("--ssh-target", default=os.environ.get("HERMES_SSH_TARGET", ""), help="SSH target for status (default root@<speaker>)")
    parser.add_argument("--ssh-port", type=int, default=int(os.environ.get("HERMES_SSH_PORT", "2222")), help="SSH port for status (default 2222)")
    parser.add_argument("--ssh-key", default=os.environ.get("HERMES_SSH_KEY", ""), help="SSH private key path for status")
    parser.add_argument("--daemon-path", default=os.environ.get("HERMES_SPEAKER_DAEMON_PATH", "/data/hermes/hermes-control-armhf"), help="Daemon binary path on speaker")
    args = parser.parse_args(argv)

    if not args.speaker:
        print("Speaker address missing: pass --speaker or set HERMES_SPEAKER_IP", file=sys.stderr)
        return 2
    arg = args.action.strip().lower()
    try:
        if arg == "status":
            target = args.ssh_target or f"root@{args.speaker}"
            print(status_via_ssh(target, args.ssh_port, args.ssh_key or None, args.daemon_path))
            return 0

        if args.token_file:
            token = Path(args.token_file).expanduser().read_text(encoding="utf-8").strip()
        else:
            token = read_or_create_token(create=False)

        if arg == "auto":
            send_control(args.speaker, args.port, token, "VOLUME_SET AUTO")
        elif arg == "up":
            send_control(args.speaker, args.port, token, "VOLUME_UP")
        elif arg == "down":
            send_control(args.speaker, args.port, token, "VOLUME_DOWN")
        elif arg.isdigit() and 0 <= int(arg) <= 100:
            send_control(args.speaker, args.port, token, f"VOLUME_SET {int(arg)}")
        else:
            print("Invalid action. Use 0..100, auto, up, down, or status.", file=sys.stderr)
            return 2
        time.sleep(0.3)
        print(f"Sent {arg} to {args.speaker}:{args.port} (use 'status' with SSH for daemon state)")
        return 0
    except (OSError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
