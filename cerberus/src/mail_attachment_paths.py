"""Where an extracted email attachment is written.

Shared by the HTTP mail routes and the email MCP server, which both extract
under MAIL_ATTACHMENTS_DIR.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path


def attachment_scope_dir(root, folder, uid, *, owner="", account_id=None) -> Path:
    """Return the extraction directory for one message's attachments.

    IMAP UIDs are small per-mailbox counters, so `folder` + `uid` alone puts
    every user's "INBOX 42" in one directory, where a file extracted for one
    user can be replaced by another's. Owner and account are part of the name
    whenever they are known. The result is always a single segment inside
    `root`, whatever `folder` and `uid` hold.
    """
    if owner or account_id:
        scope = json.dumps([str(owner or ""), str(account_id or ""), str(folder), str(uid)])
        key = hashlib.sha256(scope.encode("utf-8")).hexdigest()[:32]
    else:
        key = re.sub(r"[^A-Za-z0-9._-]", "_", f"{folder}_{uid}") or "_"
    base = Path(root).resolve()
    target = (base / key).resolve()
    if target != base and base not in target.parents:
        raise ValueError("Invalid attachment location")
    return target
