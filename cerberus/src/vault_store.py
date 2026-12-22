"""Reading and writing data/vault.json.

`session` is a live BW_SESSION key: whoever has it can read the unlocked
Bitwarden vault. It is encrypted at rest; everything else is plain config.
"""

import json
import logging
from typing import Any, Dict

from core.atomic_io import SECRET_FILE_MODE, atomic_write_json, set_aside_unreadable_json
from src.secret_storage import can_decrypt, decrypt, encrypt, is_encrypted, may_upgrade_plaintext

logger = logging.getLogger(__name__)


def _read(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def load(path: str) -> Dict[str, Any]:
    """Return the vault config with `session` decrypted ("" if it can't be)."""
    cfg = _read(path)
    session = cfg.get("session")
    if session and not is_encrypted(session):
        # Written by an older version. Encrypt it now; if that fails the
        # plaintext file is untouched and still works.
        cfg["session"] = str(session)
        if may_upgrade_plaintext():
            try:
                save(path, cfg)
            except Exception as exc:
                logger.error("Could not encrypt the stored vault session: %s", exc)
    elif session:
        cfg["session"] = decrypt(session)
    return cfg


def save(path: str, cfg: Dict[str, Any]) -> None:
    """Write the vault config with `session` encrypted."""
    stored = dict(cfg)
    if stored.get("session"):
        stored["session"] = encrypt(str(stored["session"]))
    elif "session" in stored:
        # Loaded as "" because the key didn't open it: keep what is on disk.
        on_disk = _read(path).get("session")
        if is_encrypted(on_disk) and not can_decrypt(on_disk):
            stored["session"] = on_disk
    set_aside_unreadable_json(path, dict)
    atomic_write_json(path, stored, indent=2, mode=SECRET_FILE_MODE)
