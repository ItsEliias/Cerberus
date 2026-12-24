"""Atomic JSON file writes.

Use this everywhere a JSON config file is persisted. A plain `open("w") +
json.dump` truncates the file on first write and only fills it with new
content afterwards — a kill -9 / power loss / OOM in between produces a
truncated or empty file. For password DBs (`auth.json`) and live state
(`sessions.json`, `settings.json`, `integrations.json`, `cookbook_state.json`),
that's a data-loss event.

`atomic_write_json` writes to a sibling tmp file, fsyncs, then `os.replace`s
into place. On POSIX `os.replace` is atomic on the same filesystem.

Files that hold credentials pass `mode=SECRET_FILE_MODE`: the tmp file is
created owner-only, so the secret is never readable by other local accounts,
not even for the moment between the write and a later chmod.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import stat
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)

SECRET_FILE_MODE = 0o600


def _atomic_write(path: str, payload: bytes, mode: Optional[int]) -> None:
    path = os.fspath(path)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    if mode is None:
        # Keep the permissions of the file being replaced, so a file somebody
        # locked down doesn't become world-readable again on the next save.
        try:
            current = os.lstat(path)
            if stat.S_ISREG(current.st_mode):
                mode = stat.S_IMODE(current.st_mode)
        except OSError:
            pass
    # A random name opened with O_EXCL: two writers in one process can't share
    # a tmp file, and a symlink planted at a guessed name is never followed.
    tmp = f"{path}.tmp.{os.getpid()}.{secrets.token_hex(8)}"
    flags = (
        os.O_WRONLY | os.O_CREAT | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    )
    fd = os.open(tmp, flags, 0o666 if mode is None else (mode & 0o600))
    try:
        with os.fdopen(fd, "wb") as f:
            if mode is not None and hasattr(os, "fchmod"):
                try:
                    os.fchmod(f.fileno(), mode)
                except OSError:
                    pass  # some network filesystems refuse chmod
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_json(
    path: str,
    data: Any,
    *,
    indent: Optional[int] = None,
    mode: Optional[int] = None,
) -> None:
    """Atomically persist `data` as JSON at `path`.

    `mode` sets the permissions of the new file; by default an existing file
    keeps the ones it has.
    """
    _atomic_write(path, json.dumps(data, indent=indent).encode("utf-8"), mode)


def atomic_write_text(path: str, text: str, *, mode: Optional[int] = None) -> None:
    if not isinstance(text, str):
        raise TypeError("atomic_write_text expects a string")
    _atomic_write(path, text.encode("utf-8"), mode)


def publish_new_file(path: str, payload: bytes, *, mode: int = SECRET_FILE_MODE) -> bool:
    """Create `path` with `payload` only if it doesn't exist yet.

    Returns False when another process got there first. The file appears under
    its final name already complete, so two processes starting together can't
    read half a key or overwrite each other's.
    """
    path = os.fspath(path)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    flags = (
        os.O_WRONLY | os.O_CREAT | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    )

    def _create(name: str) -> None:
        with os.fdopen(os.open(name, flags, mode), "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())

    tmp = f"{path}.tmp.{os.getpid()}.{secrets.token_hex(8)}"
    try:
        _create(tmp)
        os.link(tmp, path)
        return True
    except FileExistsError:
        return False
    except (OSError, NotImplementedError, AttributeError):
        # No hard links on this filesystem (exFAT, some network shares).
        try:
            _create(path)
            return True
        except FileExistsError:
            return False
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def set_aside_unreadable_json(path: str, expected: type) -> Optional[str]:
    """Move a damaged JSON store out of the way before it is overwritten.

    Loaders treat a corrupt or wrong-shaped store as empty so the app keeps
    working. Saving on top of that would erase whatever the file still holds,
    so writers of credential stores call this first. Returns the new name when
    something was moved. Raises OSError when the file exists but can't be read:
    replacing content nobody looked at is never right.
    """
    path = os.fspath(path)
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return None
    if not raw.strip():
        return None
    try:
        if isinstance(json.loads(raw.decode("utf-8-sig")), expected):
            return None
    except (ValueError, RecursionError):
        pass
    kept = f"{path}.damaged-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
    os.replace(path, kept)
    try:
        os.chmod(kept, SECRET_FILE_MODE)
    except OSError:
        pass
    logger.error("%s was damaged; kept it as %s before writing a new one", path, kept)
    return kept
