"""Offline tests for install-service.sh --with-music-service rendering and --apply into a sandbox HOME."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess

SERVER_DIR = Path(__file__).resolve().parents[1]
SCRIPT = str(SERVER_DIR / "install-service.sh")


def _fake_systemctl_env(tmp_path: Path) -> tuple[dict[str, str], Path]:
    home = tmp_path / "fakehome"
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir(parents=True)
    log = tmp_path / "systemctl.log"
    for tool in ("systemctl", "loginctl"):
        p = fake_bin / tool
        p.write_text(f'#!/bin/sh\necho "{tool} $@" >> "{log}"\nexit 0\n', encoding="utf-8")
        p.chmod(0o755)
    env = {
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "HOME": str(home),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    return env, log


def test_default_dry_run_does_not_emit_music_unit():
    r = subprocess.run(
        ["bash", SCRIPT, "--speaker-ip", "192.0.2.20"],
        capture_output=True, text=True, timeout=20, check=True,
    )
    assert "hermes-music.service" not in r.stdout
    assert "music_server.py" not in r.stdout


def test_with_music_service_dry_run_renders_both_units_cleanly():
    r = subprocess.run(
        ["bash", SCRIPT, "--speaker-ip", "192.0.2.20", "--with-music-service"],
        capture_output=True, text=True, timeout=20, check=True,
    )
    out = r.stdout
    assert "# --- music unit: hermes-music.service ---" in out
    assert "music_server.py" in out
    assert "hermes-speaker-audio.service" in out
    assert "Environment=HERMES_SPEAKER_IP=192.0.2.20" in out
    assert "__" not in out


def test_apply_writes_music_unit_into_sandbox_home_only(tmp_path: Path):
    env, log = _fake_systemctl_env(tmp_path)
    r = subprocess.run(
        ["bash", SCRIPT, "--speaker-ip", "192.0.2.20", "--with-music-service",
         "--state-dir", str(tmp_path / "state"), "--apply"],
        capture_output=True, text=True, env=env, timeout=20, check=True,
    )
    unit_dir = tmp_path / "fakehome" / ".config" / "systemd" / "user"
    bridge_unit = (unit_dir / "hermes-speaker-audio.service").read_text(encoding="utf-8")
    music_unit = (unit_dir / "hermes-music.service").read_text(encoding="utf-8")
    assert "speaker_audio_server.py" in bridge_unit
    assert "music_server.py" in music_unit
    assert "Environment=HERMES_SPEAKER_IP=192.0.2.20" in music_unit
    assert "__" not in music_unit
    assert "daemon-reload" in log.read_text(encoding="utf-8")
    assert "hermes-music.service" in r.stdout
