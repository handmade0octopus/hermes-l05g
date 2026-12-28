"""Tests for kws/asr_eval pure-Python scoring and normalization helpers (stdlib only)."""

from __future__ import annotations

import json
from pathlib import Path
import sys

ASR_DIR = Path(__file__).resolve().parents[1] / "asr_eval"
if str(ASR_DIR) not in sys.path:
    sys.path.insert(0, str(ASR_DIR))

import score_asr
import wer_utils


def test_polish_wer_normalization_units_numbers_and_diacritics():
    # Functional Polish strings below verify WER equivalence rules (units, digits, diacritics).
    assert wer_utils.norm_text("40%") == wer_utils.norm_text("czterdzieści procent")
    assert wer_utils.norm_text("21°C") == wer_utils.norm_text("21 stopni")
    assert wer_utils.norm_text("237") == wer_utils.norm_text("dwieście trzydzieści siedem")
    # Polish l-with-stroke (U+0142) is not canonically decomposed by Unicode NFD (original scorer behavior).
    assert wer_utils.norm_text("Światło!", strip_diacritics=True) == "swiatło"
    assert wer_utils.norm_text("Zażółć gęślą jaźń", strip_diacritics=True).replace("ł", "l") == "zazolc gesla jazn"
    assert wer_utils.norm_text("<|startoftranscript|> Cześć") == "cześć"


def test_wer_edit_distance_and_summarize():
    err, n = wer_utils.wer("włącz światło w kuchni", "włącz lampkę w kuchni")
    assert err == 1 and n == 4
    summary = wer_utils.summarize_wer([
        ("włącz światło w kuchni", "włącz światło w kuchni"),
        ("włącz światło w kuchni", "włącz lampkę w kuchni"),
        ("", "halucynacja na ciszy"),  # empty reference excluded from WER
    ])
    assert summary["n"] == 2
    assert summary["wer"] == round(1 / 8, 4) == 0.125
    assert summary["exact_norm_match"] == 0.5


def test_score_file_groups_and_noise_hallucination_metrics(tmp_path: Path):
    data = {
        "tag": "unit_test_run",
        "items": [
            {"group": "cmd_clean", "id": "a", "ref": "Hermes stop", "hyp": "Hermes stop", "time_s": 0.1},
            {"group": "cmd_clean", "id": "b", "ref": "włącz światło", "hyp": "włącz lampkę", "time_s": 0.2},
            {"group": "noise", "id": "n1", "ref": "", "hyp": "", "time_s": 0.05},
            {"group": "noise", "id": "n2", "ref": "", "hyp": "Cześć", "time_s": 0.06},
        ],
    }
    p = tmp_path / "res.json"
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    out = score_asr.score_file(str(p))
    assert out["tag"] == "unit_test_run"
    assert out["groups"]["cmd_clean"]["n"] == 2
    assert out["groups"]["noise"]["hallucinated_clips"] == 1
    assert out["groups"]["noise"]["hallucinated_examples"] == ["Cześć"]


def test_build_asr_data_command_list_structure():
    import importlib.util

    spec = importlib.util.spec_from_file_location("build_asr_data_test", ASR_DIR / "build_asr_data.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    assert len(mod.COMMANDS) == 40
    slugs = [s for s, _ in mod.COMMANDS]
    assert len(set(slugs)) == 40, "Command slugs must be unique"
    for slug, text in mod.COMMANDS:
        assert slug.isascii() and slug.replace("_", "").isalnum(), f"Non-ASCII slug: {slug}"
        words = text.split()
        assert 1 <= len(words) <= 12, f"Unexpected command word count for {slug}: {text}"
        assert text[0].isupper() or text[0].islower()
    # Verify run_whisper_asr HA_PROMPT is a non-empty string starting with Hermes
    spec_rw = importlib.util.spec_from_file_location("run_whisper_asr_test", ASR_DIR / "run_whisper_asr.py")
    mod_rw = importlib.util.module_from_spec(spec_rw)
    assert spec_rw and spec_rw.loader
    spec_rw.loader.exec_module(mod_rw)
    assert mod_rw.HA_PROMPT.startswith("Hermes, ") and len(mod_rw.HA_PROMPT) > 20
