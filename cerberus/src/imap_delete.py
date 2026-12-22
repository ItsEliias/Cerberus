"""Remove exactly the messages an operation was asked to remove.

A plain IMAP `EXPUNGE` permanently deletes *every* message in the mailbox that
carries `\\Deleted`, including ones another mail app flagged. These helpers
remove named UIDs only, and take their own `\\Deleted` flags back when the
server refuses, so a later expunge cannot destroy the messages either.
"""

from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

_UID_RE = re.compile(r"[1-9][0-9]{0,9}")


def _uid_list(uids) -> list[str]:
    out: list[str] = []
    for uid in uids:
        text = (uid.decode("ascii") if isinstance(uid, bytes) else str(uid)).strip()
        if not _UID_RE.fullmatch(text):
            raise ValueError(f"invalid IMAP UID: {text!r}")
        if text not in out:
            out.append(text)
    return out


def _uids_flagged_deleted(conn, wanted: list[str]) -> set[str]:
    """Which of `wanted` already carry \\Deleted. Raises if the server won't say."""
    status, data = conn.uid("FETCH", ",".join(wanted).encode(), "(UID FLAGS)")
    if status != "OK":
        raise RuntimeError("IMAP flag lookup failed")
    flagged = set()
    for part in data or []:
        row = part[0] if isinstance(part, tuple) else part
        if not isinstance(row, bytes):
            continue
        uid = re.search(rb"\bUID (\d+)", row)
        flags = re.search(rb"FLAGS \(([^()]*)\)", row)
        if uid and flags and rb"\deleted" in flags.group(1).lower().split():
            flagged.add(uid.group(1).decode("ascii"))
    return flagged


def _withdraw_deleted(conn, uids: list[str]) -> None:
    for uid in uids:
        try:
            conn.uid("STORE", uid.encode(), "-FLAGS", "\\Deleted")
        except Exception:
            logger.error("Could not take back \\Deleted from UID %s", uid, exc_info=True)


def _expunge(conn, wanted: list[str]) -> bool:
    try:
        # RFC 4315 UID EXPUNGE. Practically every server has it.
        status, _ = conn.uid("EXPUNGE", ",".join(wanted).encode())
        if status == "OK":
            return True
    except Exception:
        logger.debug("UID EXPUNGE failed", exc_info=True)
    # Without it a plain EXPUNGE is only safe when nothing else is flagged.
    status, data = conn.uid("SEARCH", None, "DELETED")
    if status != "OK" or not data:
        return False
    flagged = {u.decode("ascii") for u in (data[0] or b"").split()}
    if not flagged <= set(wanted):
        logger.warning("Not expunging: the mailbox holds other messages marked as deleted")
        return False
    status, _ = conn.expunge()
    return status == "OK"


def delete_uids(conn, uids) -> bool:
    """Permanently delete exactly `uids` from the selected mailbox.

    Returns True only when the server confirmed it. On failure the messages are
    left as they were.
    """
    wanted = _uid_list(uids)
    if not wanted:
        return True
    try:
        already = _uids_flagged_deleted(conn, wanted)
    except Exception:
        logger.warning("Mail not deleted: could not read its flags", exc_info=True)
        return False
    ok = False
    try:
        status, _ = conn.uid("STORE", ",".join(wanted).encode(), "+FLAGS", "\\Deleted")
        ok = status == "OK" and _expunge(conn, wanted)
    except Exception:
        logger.warning("Mail deletion failed", exc_info=True)
    if not ok:
        _withdraw_deleted(conn, [u for u in wanted if u not in already])
    return ok


def move_uids(conn, uids, dest_arg) -> bool:
    """Move `uids` to the quoted mailbox `dest_arg`, or leave them in place.

    The original is only touched once the server confirmed the copy, so a
    failure can at worst leave a duplicate in the destination.
    """
    wanted = _uid_list(uids)
    if not wanted:
        return True
    uid_set = ",".join(wanted).encode()
    try:
        status, _ = conn.uid("MOVE", uid_set, dest_arg)
        if status == "OK":
            return True
    except Exception:
        # Servers without MOVE answer BAD, which imaplib raises.
        logger.debug("UID MOVE failed, copying instead", exc_info=True)
    status, _ = conn.uid("COPY", uid_set, dest_arg)
    if status != "OK":
        return False
    return delete_uids(conn, wanted)
