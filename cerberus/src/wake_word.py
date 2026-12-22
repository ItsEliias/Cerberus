"""The wake word model the browser listens with when private wake is on.

Cerberus ships "Hey Jarvis" in ``static/lib/wakeword``. A model of your own
(docs/WAKE_WORD.md) goes in ``data/wakeword/`` and replaces it; its file name is
the phrase, so ``hey_cerberus.onnx`` listens for "Hey Cerberus".
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Optional

from src.constants import DATA_DIR

MODEL_DIR = Path(DATA_DIR) / "wakeword"
MAX_BYTES = 64 * 1024 * 1024

BUILT_IN = {"custom": False, "phrase": "Hey Jarvis", "url": "/static/lib/wakeword/hey_jarvis.onnx"}
_NAME = re.compile(r"[a-z0-9]+(?:[_-][a-z0-9]+)*\.onnx", re.IGNORECASE)


def custom_model() -> Optional[Path]:
    """Your own model, if there is a usable one. The first by name wins."""
    try:
        found = sorted(MODEL_DIR.iterdir())
    except OSError:
        return None
    for path in found:
        if (_NAME.fullmatch(path.name) and path.is_file() and not path.is_symlink()
                and 0 < os.path.getsize(path) <= MAX_BYTES):
            return path
    return None


def describe() -> dict:
    path = custom_model()
    if not path:
        return dict(BUILT_IN)
    phrase = " ".join(re.split(r"[_-]", path.stem)).title()
    return {"custom": True, "phrase": phrase, "url": "/api/cerberus/voice/wake-word/model"}
