#!/usr/bin/env python3
"""Verify SSH on a Xiaomi L05G speaker is key-only and that ECDSA key login works.

Runs two real OpenSSH client checks over TCP (never reads or prints key material):

  1. Unauthenticated ('none') auth check:  ssh ... -o PreferredAuthentications=none ... true
     MUST FAIL (non-zero exit). If it succeeds, the server is still accepting
     blank-password / passwordless logins (e.g. started with '-B') and is open
     to anyone on the LAN.
  2. Publickey auth check:  ssh ... -i KEY -o IdentitiesOnly=yes -o PreferredAuthentications=publickey ... id
     MUST SUCCEED (exit 0) and report the expected uid (uid=0 for root by default).

Exit code is 0 ONLY when both checks pass. Use this from a SECOND terminal
before closing your existing root/serial session after running harden_ssh.sh.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from typing import List, Optional, Sequence


def _build_ssh_base(
    *,
    port: int,
    connect_timeout: float,
    strict_host_key_checking: str,
    known_hosts: Optional[str],
    extra_ssh_opts: Sequence[str],
    ssh_bin: str,
) -> List[str]:
    args = [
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
    for opt in extra_ssh_opts:
        args.extend(["-o", opt])
    return args


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--host", default=os.environ.get("HERMES_SSH_HOST"), help="Speaker IP/hostname (or env HERMES_SSH_HOST)")
    p.add_argument("--user", default="root", help="SSH user (default: root)")
    p.add_argument("--port", type=int, default=2222, help="SSH port (default: 2222)")
    p.add_argument("--identity", "-i", dest="identity", required=True, help="Private key path for publickey test (e.g. ~/.ssh/l05g_ecdsa)")
    p.add_argument("--known-hosts", default=None, help="Custom known_hosts file path")
    p.add_argument(
        "--strict-host-key-checking",
        default="accept-new",
        choices=["accept-new", "yes", "no"],
        help="StrictHostKeyChecking value (default: accept-new)",
    )
    p.add_argument("--connect-timeout", type=float, default=5.0, help="SSH ConnectTimeout in seconds (default: 5)")
    p.add_argument("--ssh-opt", action="append", default=[], help="Extra -o SSH option (repeatable)")
    p.add_argument("--ssh-bin", default="ssh", help="SSH executable (default: ssh from PATH)")
    p.add_argument("--expect-uid", type=int, default=0, help="Expected numeric uid from 'id' (default: 0 for root)")
    return p


def _run_ssh(argv: Sequence[str], timeout: float) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"Local timeout after {timeout:.0f}s"
    except FileNotFoundError as exc:
        return 127, "", str(exc)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.host:
        print("ERROR: --host is required (or set env HERMES_SSH_HOST)", file=sys.stderr)
        return 2
    for label, val in (("host", args.host), ("user", args.user)):
        if not val or val.startswith("-") or any(ch.isspace() for ch in val):
            print(f"ERROR: invalid {label} {val!r}", file=sys.stderr)
            return 2
    if not (1 <= args.port <= 65535):
        print(f"ERROR: invalid port {args.port}", file=sys.stderr)
        return 2
    if "\n" in args.identity or "\r" in args.identity:
        print("ERROR: invalid identity path", file=sys.stderr)
        return 2

    dest = f"{args.user}@{args.host}"
    base = _build_ssh_base(
        port=args.port,
        connect_timeout=args.connect_timeout,
        strict_host_key_checking=args.strict_host_key_checking,
        known_hosts=args.known_hosts,
        extra_ssh_opts=args.ssh_opt,
        ssh_bin=args.ssh_bin,
    )
    proc_timeout = max(10.0, args.connect_timeout * 3.0)

    print("=== Test 1/2: passwordless / 'none' authentication must be REJECTED ===")
    none_cmd = base + [
        "-o",
        "PreferredAuthentications=none",
        dest,
        "true",
    ]
    rc_none, out_none, err_none = _run_ssh(none_cmd, proc_timeout)
    none_ok = rc_none != 0
    print(f"Exit code: {rc_none} (expected non-zero)")
    if err_none.strip():
        print(f"SSH stderr: {err_none.strip()[-400:]}")
    if none_ok:
        print("PASS: unauthenticated 'none' login was rejected (server is NOT open to everyone).")
    else:
        print("FAIL: unauthenticated login SUCCEEDED! Port is still open without any key.")

    print("\n=== Test 2/2: publickey authentication with your key must SUCCEED ===")
    key_cmd = base + [
        "-i",
        args.identity,
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "PreferredAuthentications=publickey",
        dest,
        "id",
    ]
    rc_key, out_key, err_key = _run_ssh(key_cmd, proc_timeout)
    expected_uid_re = re.compile(rf"\buid={int(args.expect_uid)}\b")
    uid_ok = bool(expected_uid_re.search(out_key))
    key_ok = rc_key == 0 and uid_ok
    print(f"Exit code: {rc_key} (expected 0)")
    print(f"Remote output: {out_key.strip()[:400]!r}")
    if err_key.strip():
        print(f"SSH stderr: {err_key.strip()[-400:]}")
    if key_ok:
        print(f"PASS: publickey login succeeded and remote 'id' contains uid={args.expect_uid}.")
    elif rc_key == 0:
        print(f"FAIL: publickey login exited 0, but remote 'id' did not report uid={args.expect_uid}.")
    else:
        print("FAIL: publickey login failed.")

    print("\n=== Summary ===")
    if none_ok and key_ok:
        print("ALL CHECKS PASSED: SSH on this speaker requires a valid key and your key works.")
        return 0
    print("OVERALL FAILED: fix SSH before closing your serial or existing root session.")
    if not none_ok:
        print(" - Server still allows passwordless login: check Dropbear flags (never use -B; use -s).")
    if not key_ok:
        print(
            " - Key login failed: remember Dropbear 2016.74 needs ecdsa-sha2-nistp256 "
            "(no Ed25519), reads /.ssh/authorized_keys (not /data/root/.ssh), and RSA "
            "needs '-o PubkeyAcceptedAlgorithms=+ssh-rsa' on modern clients."
        )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
