from __future__ import annotations

import os
from pathlib import Path
import subprocess


SCRIPT = Path(__file__).resolve().parents[1] / "health-watchdog.sh"


def make_fake_bin(tmp_path, curl_exit):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    curl = bin_dir / "curl"
    curl.write_text(f"#!/bin/sh\nexit {curl_exit}\n")
    log = tmp_path / "systemctl.log"
    systemctl = bin_dir / "systemctl"
    systemctl.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\nexit 0\n')
    os.chmod(curl, 0o755)
    os.chmod(systemctl, 0o755)
    return bin_dir, log


def run_watchdog(tmp_path, curl_exit, extra_env=None):
    bin_dir, log = make_fake_bin(tmp_path, curl_exit)
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["HERMES_SPEAKER_STATE_DIR"] = str(tmp_path / "state")
    env.update(extra_env or {})
    r = subprocess.run(["sh", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=10)
    calls = log.read_text().splitlines() if log.exists() else []
    return r, calls


def test_healthy_does_not_restart(tmp_path):
    r, calls = run_watchdog(tmp_path, 0)
    assert r.returncode == 0
    assert calls == []


def test_unhealthy_restarts_once_and_respects_cooldown(tmp_path):
    r1, calls1 = run_watchdog(tmp_path, 22)  # curl -f exit code 22 on HTTP 503
    assert r1.returncode == 0
    assert calls1 == ["--user restart hermes-speaker-audio.service"]

    # Second immediate failure inside cooldown: no restart.
    bin_dir, log = make_fake_bin(tmp_path, 22)
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["HERMES_SPEAKER_STATE_DIR"] = str(tmp_path / "state")
    r2 = subprocess.run(["sh", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=10)
    assert r2.returncode == 1
    assert len(log.read_text().splitlines()) == 1  # still only the first restart

    # After cooldown expires it restarts again.
    env["HERMES_SPEAKER_WATCHDOG_COOLDOWN"] = "0"
    subprocess.run(["sh", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=10, check=True)
    assert len(log.read_text().splitlines()) == 2
