from __future__ import annotations

import os
from pathlib import Path
import subprocess

import pytest

from bridge_config import (
    PL_ASR_PROMPT,
    default_agent_instruction,
    default_asr_prompt,
    read_or_create_token,
)
from realtime_whisper_wake import clean_command_text, extract_command, wake_regexes


def test_extract_command_polish_forms():
    assert extract_command("która jest godzina, Hermes") == ("która jest godzina", True)
    assert extract_command("Hermes, która jest godzina, Hermes") == ("która jest godzina", True)
    assert extract_command("Hermes, która jest godzina?") == ("która jest godzina", False)
    assert extract_command("Hermesie, opowiedz wiersz") == ("opowiedz wiersz", False)
    assert extract_command("opowiedz wiersz, Hermez") == ("opowiedz wiersz", True)
    assert extract_command("zwykła rozmowa") is None


def test_clean_command_text_preserves_interior_wake_word():
    assert clean_command_text("Hermes, która jest godzina?") == "która jest godzina"
    assert clean_command_text("która jest godzina, Hermes") == "która jest godzina"
    # Regression test: interior "Hermes" must never cut away the command prefix.
    text = "trigger word Hermes is not working when I stand far away"
    assert clean_command_text(text) == text
    mixed = "Hermes, sprawdź trigger word Hermes i wyłącz światło"
    assert clean_command_text(mixed) == "sprawdź trigger word Hermes i wyłącz światło"


def test_english_wake_regex_and_cleaning():
    assert extract_command("Hey Hermes, what time is it?", language="en") == ("what time is it", False)
    assert extract_command("what time is it, Hermes", language="en") == ("what time is it", True)
    assert clean_command_text("Hey Hermes, turn on the lights", language="en") == "turn on the lights"
    assert clean_command_text("turn on the lights, hey Hermes", language="en") == "turn on the lights"
    text = "explain the meaning of Hermes in Greek mythology"
    assert clean_command_text(text, language="en") == text


def test_custom_wake_words():
    pattern, lead, trail = wake_regexes("pl", wake_words=["komputer", "komputerku"])
    assert pattern.search("komputerze") is None
    text = "komputer, włącz lampkę"
    cleaned = trail.sub("", lead.sub("", text).strip()).strip()
    assert cleaned == "włącz lampkę"


def test_token_created_with_0600_and_reused(tmp_path, monkeypatch):
    monkeypatch.delenv("HERMES_SPEAKER_TOKEN", raising=False)
    monkeypatch.setenv("HERMES_SPEAKER_STATE_DIR", str(tmp_path / "state"))
    tok = read_or_create_token()
    assert len(tok) >= 32
    p = tmp_path / "state" / "token"
    assert p.is_file()
    assert (p.stat().st_mode & 0o777) == 0o600
    assert read_or_create_token() == tok
    # Direct env override takes precedence without touching file.
    monkeypatch.setenv("HERMES_SPEAKER_TOKEN", "env-secret")
    assert read_or_create_token() == "env-secret"


def test_default_prompts_and_instruction_are_generic():
    assert default_asr_prompt("pl") == PL_ASR_PROMPT
    assert "Hermes" in default_asr_prompt("en")
    p = default_agent_instruction("en", "turn on the lamp", Path("/opt/server/say.py"), "http://127.0.0.1:8765")
    assert "turn on the lamp" in p
    assert "/opt/server/say.py" in p
    assert "Answer in English" in p


def test_check_config_cli_outputs_json():
    import sys
    server_dir = str(Path(__file__).resolve().parents[1])
    r = subprocess.run(
        [sys.executable, os.path.join(server_dir, "speaker_audio_server.py"), "--check-config"],
        capture_output=True, text=True, timeout=20, check=True,
    )
    import json
    data = json.loads(r.stdout)
    assert data["http_port"] == 8765
    assert data["language"] == "pl"
    assert "token" not in {k.lower() for k in data.keys()}


def test_install_service_dry_run_renders_unit_and_dropin():
    script = str(Path(__file__).resolve().parents[1] / "install-service.sh")
    r = subprocess.run(
        ["bash", script, "--speaker-ip", "192.0.2.20", "--kws-backend", "whisper_win",
         "--kws-config", "/opt/models/hermes-wake-pl/deploy_config.json"],
        capture_output=True, text=True, timeout=20, check=True,
    )
    out = r.stdout
    assert "HERMES_SPEAKER_IP=192.0.2.20" in out
    assert "Environment=HERMES_SPEAKER_KWS_BACKEND=whisper_win" in out
    assert "Environment=HERMES_SPEAKER_KWS_CONFIG=/opt/models/hermes-wake-pl/deploy_config.json" in out
    assert "Environment=HERMES_SPEAKER_ASR_PRESET=improved_prompt" in out
    assert "__SERVER_DIR__" not in out and "__PYTHON_BIN__" not in out and "__SPEAKER_IP__" not in out

    bad = subprocess.run(["bash", script, "--speaker-ip", "192.0.2.20", "--kws-backend", "bogus"],
                         capture_output=True, text=True, timeout=10)
    assert bad.returncode == 2

    missing_ip = subprocess.run(["bash", script], capture_output=True, text=True, timeout=10)
    assert missing_ip.returncode == 2
