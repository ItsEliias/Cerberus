"""
secret_storage.py

Fernet-based symmetric encryption for secrets stored in the SQLite DB
(IMAP / SMTP passwords, endpoint API keys, session auth headers, signatures)
and in the JSON files under data/. The key lives at `data/.app_key`, mode
0o600, generated on first use. `data/` is gitignored so the key never ships
with the repo.

Threat model: protects against SQLite-file exfiltration (stolen
backup, leaked container layer, sibling-tenant read). Does **not**
protect against a process compromise — anyone who can read this
module's memory or the key file has plaintext.

Encrypted values carry an `enc:` prefix so the migration is
idempotent: passing an already-encrypted value to `encrypt()` is a
no-op; passing a plaintext value to `decrypt()` returns it
unchanged. That lets legacy rows coexist with new ones until a
single migration pass rewrites them.

Losing the key: ciphertext without its key is unreadable, but it is still
recoverable if the key turns up in a backup. So a new key is never generated
while encrypted values exist — `encrypt()` raises `SecretStorageError` instead,
the app keeps running without those secrets, and nothing stored is touched.
Someone who knows the key is gone for good sets CERBERUS_ACCEPT_LOST_APP_KEY=1
to start over with a new one.
"""

import base64
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from cryptography.fernet import Fernet, InvalidToken

from src.constants import (
    APP_KEY_FILE,
    COOKBOOK_STATE_FILE,
    EMBEDDING_ENDPOINT_FILE,
    INTEGRATIONS_FILE,
    SETTINGS_FILE,
    USER_PREFS_FILE,
    VAULT_FILE,
)

# Importing anything from `core` runs core/__init__, which initializes the
# database, which uses this module. So `core` is imported inside functions only.

logger = logging.getLogger(__name__)

_KEY_PATH = Path(APP_KEY_FILE)
_PREFIX = "enc:"
_fernet: Fernet | None = None

# JSON files that may hold `enc:` values.
_STORE_FILES = (
    INTEGRATIONS_FILE, SETTINGS_FILE, EMBEDDING_ENDPOINT_FILE,
    COOKBOOK_STATE_FILE, VAULT_FILE, USER_PREFS_FILE,
)
# Every Fernet token starts with 0x80 and a 64-bit timestamp, hence "gAAAA".
_TOKEN_RE = re.compile(r"enc:gAAAA[A-Za-z0-9_-]{90,}={0,2}")
# Yields ciphertext held in the database. Set by core.database, which this
# module can't import.
_database_probe: Optional[Callable[[], Iterable[str]]] = None
# Set at startup when values are stored but the key opens none of them.
_key_mismatch = False


class SecretStorageError(RuntimeError):
    """The app key is missing or damaged, so secrets can't be saved."""


def key_exists() -> bool:
    return os.path.lexists(_KEY_PATH)


def set_database_probe(probe: Callable[[], Iterable[str]]) -> None:
    global _database_probe
    _database_probe = probe


def _stored_ciphertexts() -> Iterable[str]:
    """Yield `enc:` values found in the JSON stores and the database."""
    for path in _STORE_FILES:
        try:
            raw = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for match in _TOKEN_RE.finditer(raw):
            yield match.group(0)
    if _database_probe is not None:
        for value in _database_probe():
            match = _TOKEN_RE.search(value or "")
            if match:
                yield match.group(0)


def _has_stored_ciphertext() -> bool:
    return next(iter(_stored_ciphertexts()), None) is not None


def _accepts_lost_key() -> bool:
    return os.getenv("CERBERUS_ACCEPT_LOST_APP_KEY", "").strip().lower() in ("1", "true", "yes")


def _read_key() -> bytes:
    # A key being created on a filesystem without hard links can be seen empty
    # for an instant; give its writer a moment.
    for _ in range(20):
        raw = _KEY_PATH.read_bytes().strip()
        if raw:
            break
        time.sleep(0.05)
    try:
        Fernet(raw)
    except ValueError:
        raise SecretStorageError(
            f"The app key at {_KEY_PATH} is damaged. Restore .app_key from a backup of the data "
            "folder. If there is none, start once with CERBERUS_ACCEPT_LOST_APP_KEY=1 to create a "
            "new key, then enter saved passwords and API keys again."
        ) from None
    from core.platform_compat import safe_chmod
    safe_chmod(_KEY_PATH, 0o600)
    return raw


def _load_or_create_key() -> bytes:
    if key_exists():
        try:
            return _read_key()
        except SecretStorageError:
            # Older versions could leave a half-written key behind when stopped
            # during the very first start. With nothing encrypted yet it
            # protects nothing, so replace it. Otherwise it may be repairable.
            if not _accepts_lost_key() and _has_stored_ciphertext():
                raise
            os.replace(_KEY_PATH, f"{_KEY_PATH}.damaged-{int(time.time())}")
    if not _accepts_lost_key() and _has_stored_ciphertext():
        raise SecretStorageError(
            f"The app key at {_KEY_PATH} is missing, but saved passwords and API keys were "
            "encrypted with it. Restore .app_key from a backup of the data folder. If it is gone "
            "for good, start once with CERBERUS_ACCEPT_LOST_APP_KEY=1 to create a new key, then "
            "enter those passwords and API keys again."
        )
    from core.atomic_io import publish_new_file
    key = Fernet.generate_key()
    if not publish_new_file(str(_KEY_PATH), key):
        return _read_key()  # another process created it first
    logger.info("Generated new app key at %s", _KEY_PATH)
    return key


def _get_fernet(create: bool = True) -> Fernet:
    global _fernet
    if _fernet is None:
        if create:
            _fernet = Fernet(_load_or_create_key())
        elif key_exists():
            _fernet = Fernet(_read_key())
        else:
            raise SecretStorageError(
                f"The app key at {_KEY_PATH} is missing. Restore .app_key from a backup of the data folder."
            )
    return _fernet


def get_app_key_bytes() -> bytes:
    """Key material for deriving other per-install values."""
    _get_fernet()
    return _read_key()


def check_stored_secrets() -> bool:
    """Compare the key with what is stored. Called once at startup.

    Logs an error when the key is missing, damaged or belongs to other data.
    Returns whether plaintext left by older versions may be encrypted now:
    while the key is in doubt it stays as it is, because encrypting it with a
    wrong key would lose it as soon as the right one is put back.
    """
    global _key_mismatch
    _key_mismatch = False
    found = opened = False
    try:
        for token in _stored_ciphertexts():
            found = True
            try:
                _get_fernet(create=False).decrypt(token[len(_PREFIX):].encode("ascii"))
                opened = True
                break
            except InvalidToken:
                continue
    except SecretStorageError as exc:
        _key_mismatch = not _accepts_lost_key()
        logger.error(
            "Saved passwords and API keys can't be read, and nothing was changed. %s", exc,
        )
        return not _key_mismatch
    if found and not opened:
        _key_mismatch = True
        logger.error(
            "The app key at %s opens none of the saved passwords and API keys, so it belongs to "
            "other data. Nothing was changed. Restore the matching .app_key, or enter them again.",
            _KEY_PATH,
        )
    return not _key_mismatch


def may_upgrade_plaintext() -> bool:
    """Whether plaintext from older versions may be rewritten encrypted."""
    return not _key_mismatch


def is_fernet_shaped(value: Any) -> bool:
    """Whether an `enc:` value is really a Fernet token, under any key."""
    if not is_encrypted(value):
        return False
    try:
        raw = base64.urlsafe_b64decode(value[len(_PREFIX):].encode("ascii"))
    except ValueError:
        return False
    # version byte, 8 of timestamp, 16 of IV, whole AES blocks, 32 of HMAC
    return len(raw) >= 73 and (len(raw) - 57) % 16 == 0 and raw[0] == 0x80


def encrypt(plaintext: str) -> str:
    """Encrypt a string. Empty input passes through. Already-encrypted
    values pass through unchanged so re-encrypting is a no-op. Text that only
    starts with `enc:`, such as an odd password, is encrypted like any other."""
    if not plaintext:
        return plaintext or ""
    if is_fernet_shaped(plaintext):
        return plaintext
    token = _get_fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")
    return _PREFIX + token


def decrypt(value: str) -> str:
    """Decrypt an `enc:`-prefixed value. Plaintext (legacy) passes
    through unchanged. Returns "" on decryption failure so a corrupt
    or rotated-key row degrades to "unconfigured" rather than 500.
    Callers that write a whole store back use `can_decrypt` to keep what
    they could not read."""
    if not value:
        return value or ""
    if not value.startswith(_PREFIX):
        return value
    try:
        return _get_fernet(create=False).decrypt(value[len(_PREFIX):].encode("ascii")).decode("utf-8")
    except InvalidToken:
        logger.error("Failed to decrypt stored secret — wrong key or corrupt token")
        return ""
    except Exception as e:
        logger.error("Decrypt failure: %s", e)
        return ""


def can_decrypt(value: Any) -> bool:
    """False for an encrypted value the current key can't open."""
    if not is_encrypted(value):
        return True
    try:
        _get_fernet(create=False).decrypt(value[len(_PREFIX):].encode("ascii"))
        return True
    except Exception:
        return False


def readable_part(value: Any) -> tuple[Any, bool]:
    """A copy of JSON data without the encrypted values this key can't open,
    and whether any were left out. Such values come from another install: they
    are useless here, and would look like this install had lost its key."""
    if isinstance(value, dict):
        parts = {k: readable_part(v) for k, v in value.items()}
        return {k: v for k, (v, _) in parts.items()}, any(d for _, d in parts.values())
    if isinstance(value, list):
        items = [readable_part(v) for v in value]
        return [v for v, _ in items], any(d for _, d in items)
    if isinstance(value, str) and is_fernet_shaped(value) and not can_decrypt(value):
        return "", True
    return value, False


def is_encrypted(value: str) -> bool:
    return isinstance(value, str) and value.startswith(_PREFIX)


# ── JSON objects (session auth headers, MCP server environments) ──
#
# Stored as {"__enc__": "enc:…"}, which is itself a JSON object: the column
# type doesn't change, and an older build pointed at the same database still
# parses the row and just sees no usable credentials.

_ENVELOPE = "__enc__"


def is_sealed(value: Any) -> bool:
    return isinstance(value, dict) and set(value) == {_ENVELOPE} and is_encrypted(value[_ENVELOPE])


def seal_dict(data: Any) -> Any:
    """Encrypt a non-empty dict into an envelope. Anything else is returned as is."""
    if not isinstance(data, dict) or not data or is_sealed(data):
        return data
    return {_ENVELOPE: encrypt(json.dumps(data))}


def open_dict(value: Any) -> Any:
    """Reverse `seal_dict`. Legacy plaintext is returned as is; an envelope
    the key can't open reads as empty."""
    if not is_sealed(value):
        return value
    try:
        opened = json.loads(decrypt(value[_ENVELOPE]) or "{}")
    except ValueError:
        return {}
    return opened if isinstance(opened, dict) else {}
