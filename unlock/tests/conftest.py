"""Pytest configuration for unlock/ unit tests.

All tests run locally with mocks and temporary directories. No speaker, SSH
connection to real hosts, or serial hardware is ever contacted.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

UNLOCK_DIR = Path(__file__).resolve().parents[1]
if str(UNLOCK_DIR) not in sys.path:
    sys.path.insert(0, str(UNLOCK_DIR))

# Keep any temp files created by Python's tempfile module outside the repo.
_TMP_ROOT = Path("/tmp") / "hermes-l05g-unlock-tests"
_TMP_ROOT.mkdir(parents=True, exist_ok=True)
os.environ["TMPDIR"] = str(_TMP_ROOT)
tempfile.tempdir = str(_TMP_ROOT)
