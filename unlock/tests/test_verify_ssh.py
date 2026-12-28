"""Tests for verify_ssh.py using a fake 'ssh' executable on PATH."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

import verify_ssh

FAKE_SSH = r'''#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
log = Path(os.environ["VERIFY_FAKE_LOG"])
with log.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\n")

mode = os.environ.get("VERIFY_FAKE_MODE", "secure_ok")

for required in ("BatchMode=yes", "ConnectTimeout=5", "StrictHostKeyChecking=accept-new"):
    if required not in args:
        sys.stderr.write("missing required option " + required + "\n")
        sys.exit(98)

if "PreferredAuthentications=none" in args:
    if mode == "blank_open":
        sys.stdout.write("uid=0(root) gid=0(root)\n")
        sys.exit(0)
    sys.stderr.write("root@speaker: Permission denied (publickey).\n")
    sys.exit(255)

if "PreferredAuthentications=publickey" in args:
    if "-i" not in args or "IdentitiesOnly=yes" not in args:
        sys.stderr.write("identity options missing\n")
        sys.exit(97)
    if mode == "key_denied":
        sys.stderr.write("root@speaker: Permission denied (publickey).\n")
        sys.exit(255)
    if mode == "wrong_uid":
        sys.stdout.write("uid=1000(user) gid=1000(user)\n")
        sys.exit(0)
    if mode == "key_timeout":
        sys.stderr.write("Connection timed out\n")
        sys.exit(255)
    sys.stdout.write("uid=0(root) gid=0(root) groups=0(root)\n")
    sys.exit(0)

sys.stderr.write("unexpected remote command\n")
sys.exit(96)
'''

CANARY = "PRIVATE_KEY_CANARY_MATERIAL_NEVER_ECHO_ME"


@pytest.fixture
def fake_ssh_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ssh_path = bin_dir / "ssh"
    ssh_path.write_text(FAKE_SSH, encoding="utf-8")
    os.chmod(ssh_path, 0o755)
    log_path = tmp_path / "calls.jsonl"
    log_path.write_text("", encoding="utf-8")
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("VERIFY_FAKE_LOG", str(log_path))

    key_file = tmp_path / "l05g_ecdsa_test"
    key_file.write_text(CANARY, encoding="utf-8")

    def run(mode: str, extra=None) -> tuple[int, str, str]:
        import io
        from contextlib import redirect_stderr, redirect_stdout

        monkeypatch.setenv("VERIFY_FAKE_MODE", mode)
        out = io.StringIO()
        err = io.StringIO()
        argv = [
            "--host",
            "192.0.2.20",
            "--identity",
            str(key_file),
        ] + (extra or [])
        with redirect_stdout(out), redirect_stderr(err):
            rc = verify_ssh.main(argv)
        text_out = out.getvalue()
        text_err = err.getvalue()
        assert CANARY not in text_out
        assert CANARY not in text_err
        return rc, text_out, text_err

    return run, log_path


def test_both_pass_returns_zero_and_ran_two_expected_commands(fake_ssh_env) -> None:
    run, log_path = fake_ssh_env
    rc, out, err = run("secure_ok")
    assert rc == 0
    assert "ALL CHECKS PASSED" in out
    calls = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert len(calls) == 2
    assert any("PreferredAuthentications=none" in c for c in calls)
    assert any("PreferredAuthentications=publickey" in c and "IdentitiesOnly=yes" in c for c in calls)


def test_blank_password_open_fails_even_if_key_works(fake_ssh_env) -> None:
    run, _ = fake_ssh_env
    rc, out, _ = run("blank_open")
    assert rc == 1
    assert "OVERALL FAILED" in out
    assert "unauthenticated login SUCCEEDED" in out


def test_key_denied_fails_even_if_none_rejected(fake_ssh_env) -> None:
    run, _ = fake_ssh_env
    rc, out, _ = run("key_denied")
    assert rc == 1
    assert "publickey login failed" in out


def test_wrong_uid_fails(fake_ssh_env) -> None:
    run, _ = fake_ssh_env
    rc, out, _ = run("wrong_uid")
    assert rc == 1
    assert "did not report uid=0" in out


def test_missing_identity_or_host_clean_errors(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("HERMES_SSH_HOST", raising=False)
    assert verify_ssh.main(["--identity", str(tmp_path / "k")]) == 2
    assert verify_ssh.main(["--host=-badhost", "--identity", str(tmp_path / "k")]) == 2
    assert verify_ssh.main(["--host", "192.0.2.20", "--identity", str(tmp_path / "k"), "--ssh-bin", "nonexistent-ssh-binary-xyz"]) == 1
