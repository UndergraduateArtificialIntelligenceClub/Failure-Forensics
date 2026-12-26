"""Synthetic benchmark applications, evaluation fixtures, and helpers."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

if importlib.util.find_spec("app") is None:
    _backend_dir = Path(__file__).resolve().parent.parent / "backend"
    if _backend_dir.is_dir() and str(_backend_dir) not in sys.path:
        sys.path.append(str(_backend_dir))
