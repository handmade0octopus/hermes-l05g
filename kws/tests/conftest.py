"""Pytest configuration: put `kws/` on sys.path without requiring heavy ML packages."""

from pathlib import Path
import sys

KWS_DIR = str(Path(__file__).resolve().parents[1])
if KWS_DIR not in sys.path:
    sys.path.insert(0, KWS_DIR)
