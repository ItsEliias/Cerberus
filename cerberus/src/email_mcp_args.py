"""Tell the built-in email MCP server which user a tool call runs for.

The server is one subprocess shared by every user, and its tools take their
arguments from the model. So the app itself stamps the acting user onto each
call, and drops the same keys when the model supplied them.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

EMAIL_TOOL_PREFIX = "mcp__email__"
OWNER_ARG = "_cerberus_owner"
SINGLE_USER_ARG = "_cerberus_single_user"


def with_email_owner(tool: str, args: Dict[str, Any], owner: Optional[str]) -> Dict[str, Any]:
    """Return `args` for `tool` with the acting user stamped on, email tools only."""
    if not tool.startswith(EMAIL_TOOL_PREFIX):
        return args
    out = {k: v for k, v in args.items() if not str(k).startswith("_cerberus_")}
    if owner:
        out[OWNER_ARG] = owner
    else:
        from src.auth_helpers import _auth_disabled
        if _auth_disabled():
            out[SINGLE_USER_ARG] = True
    return out
