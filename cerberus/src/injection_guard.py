"""Prompt-injection guard: provenance tracking and approval rules for tools.

Two separate jobs, both decided in code rather than left to the model:

1. ``wraps_as_untrusted`` says which tool results must reach the model inside
   the untrusted-data wrapper.
2. ``approval_reason`` says which tool calls must wait for the user. Some always
   wait (sending email). Others wait once the conversation has read content
   that somebody else could have written, because from then on the model may be
   acting on an attacker's instructions instead of the user's.

Detection (src/injection_scan.py) only ever makes the second rule stricter. A
missed detection therefore never opens anything up.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from typing import Any, Dict, Iterable, List, Optional, Set

from src.prompt_security import GUARD_OPEN

logger = logging.getLogger(__name__)

_EMAIL_PREFIX = "mcp__email__"
_BROWSER_PREFIX = "mcp__builtin_browser__"
# Bundled servers that only touch the owner's own local data.
_LOCAL_MCP_PREFIXES = ("mcp__memory__", "mcp__rag__", "mcp__image_gen__")

# Native tools whose results carry text the user may not have written.
UNTRUSTED_RESULT_TOOLS = frozenset({
    "web_fetch", "web_search", "read_file", "grep",
    "list_emails", "read_email", "search_emails", "download_attachment",
    "search_chats", "manage_notes", "manage_documents", "manage_memory",
    "manage_research", "manage_calendar", "manage_contact", "resolve_contact",
    "api_call", "app_api", "search_hf_models",
})

# The subset an outsider can write to. Reading one of these taints the session.
# Local files, notes and memories are wrapped but don't taint: a coding agent
# reads files before every edit, so tainting on them would gate everything.
_OUTSIDE_TOOLS = frozenset({
    "web_fetch", "web_search",
    "list_emails", "read_email", "search_emails", "download_attachment",
    "manage_research", "manage_calendar", "api_call", "app_api",
    "search_hf_models",
})
_EMAIL_READ_TOOLS = frozenset({
    "list_emails", "read_email", "search_emails", "download_attachment",
    "ai_draft_email_reply", "draft_email_reply",
})

# Labels given to untrusted_context_message() for content the owner curates.
# Every other wrapped block in a prompt counts as outside content.
_LOCAL_SOURCE_PREFIXES = (
    "approved action", "saved memory", "past session recall", "skills", "available skills index",
    "active editor document", "retrieved documents",
    # Set up by the owner and in every prompt, so they must not taint a chat.
    "saved email writing style", "integrations", "MCP tools",
    "read_file", "grep", "manage_notes", "manage_documents", "manage_memory",
    "manage_contact", "resolve_contact", "search_chats",
) + _LOCAL_MCP_PREFIXES

_EMAIL_SENDS = frozenset({"send_email", "reply_to_email"})

# Tools that change configuration, credentials or what runs later. The actions
# listed only read, so they never need approval.
_CONFIG_TOOLS = frozenset({
    "manage_settings", "manage_tokens", "manage_webhooks", "manage_endpoints",
    "manage_mcp", "manage_skills", "manage_contact", "manage_tasks",
    "manage_session",
})
_READ_ACTIONS = frozenset({
    "", "list", "get", "read", "view", "search", "show", "status", "find",
    "list_tools", "list_tool", "history", "endpoints", "call", "list_events",
    "get_event",
})
# These start or fetch programs and models on the host, outside the sandbox.
_HOST_MODEL_TOOLS = frozenset({
    "serve_model", "serve_preset", "download_model", "adopt_served_model",
})
_VAULT_TOOLS = frozenset({"vault_get", "vault_unlock"})
_BROWSER_RISKY = ("evaluate", "run_code", "file_upload")
_BROWSER_READS = ("snapshot", "take_screenshot", "console_messages",
                  "network_requests", "wait_for", "tabs", "close", "resize")

# Only gated after the detector has flagged something in the session.
_FLAGGED_TOOLS = frozenset({
    "write_file", "edit_file", "bash", "python", "web_fetch",
    "manage_memory", "manage_calendar", "send_to_session",
})


# Shell or Python that talks to the network brings outside content back too.
_FETCHING_CODE = re.compile(
    r"https?://|\b(curl|wget|git\s+(clone|pull|fetch)|requests|httpx|urllib)\b"
)


def base_name(tool: Optional[str]) -> str:
    """Tool name without the bundled email server's namespace."""
    name = str(tool or "")
    return name[len(_EMAIL_PREFIX):] if name.startswith(_EMAIL_PREFIX) else name


def wraps_as_untrusted(tool: Optional[str]) -> bool:
    """True when this tool's result must be wrapped as untrusted data."""
    name = str(tool or "")
    return name.startswith("mcp__") or name in UNTRUSTED_RESULT_TOOLS


def is_outside_source(tool: Optional[str], content: Any = "") -> bool:
    """True when this tool returns content a third party could have written."""
    name = str(tool or "")
    if name.startswith("sandbox_browser_"):  # the Claude sandbox agent's browser
        return True
    if name in ("bash", "python", "sandbox_run"):
        return bool(_FETCHING_CODE.search(str(content or "")))
    if name.startswith(_EMAIL_PREFIX):
        return base_name(name) in _EMAIL_READ_TOOLS
    if name.startswith("mcp__"):
        return not name.startswith(_LOCAL_MCP_PREFIXES)
    return name in _OUTSIDE_TOOLS


# ── Session state ────────────────────────────────────────────────────────────
# In memory for speed, rebuilt from saved message metadata after a restart.

_state: Dict[str, Set[str]] = {}
_state_lock = threading.Lock()
_MAX_SESSIONS = 5000


def mark_session(session_id: Optional[str], *, flagged: bool = False) -> None:
    """Record that a session has read outside (or flagged) content."""
    if not session_id:
        return
    with _state_lock:
        if session_id not in _state and len(_state) >= _MAX_SESSIONS:
            _state.pop(next(iter(_state)))
        marks = _state.setdefault(session_id, set())
        marks.add("outside")
        if flagged:
            marks.add("flagged")


def _history_marks(history: Iterable[Any]) -> Set[str]:
    marks: Set[str] = set()
    for msg in history or ():
        md = msg.get("metadata") if isinstance(msg, dict) else getattr(msg, "metadata", None)
        if not isinstance(md, dict):
            continue
        for mark in md.get("untrusted_marks") or ():
            marks.add(str(mark))
        if md.get("web_sources") or md.get("research_sources") or md.get("research"):
            marks.add("outside")
        for ev in md.get("tool_events") or ():
            if not isinstance(ev, dict):
                continue
            if is_outside_source(ev.get("tool"), ev.get("command")):
                marks.add("outside")
            if ev.get("injection_warning"):
                marks.add("outside")
                if is_outside_source(ev.get("tool")):
                    marks.add("flagged")
    return marks


def _prompt_has_outside_content(messages: Iterable[Any]) -> bool:
    for msg in messages or ():
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, list):
            content = "\n".join(
                str(p.get("text") or "") for p in content if isinstance(p, dict)
            )
        if not isinstance(content, str) or GUARD_OPEN not in content:
            continue
        for label in re.findall(re.escape(GUARD_OPEN) + r"\nSource: ([^\n]*)", content):
            if not label.startswith(_LOCAL_SOURCE_PREFIXES):
                return True
    return False


def session_marks(
    session_id: Optional[str],
    messages: Iterable[Any] = (),
    history: Optional[Iterable[Any]] = None,
) -> Set[str]:
    """What this session has been exposed to: any of ``outside``, ``flagged``."""
    marks: Set[str] = set()
    if session_id:
        with _state_lock:
            marks |= _state.get(session_id, set())
        if history is None:
            try:
                from core.models import get_session_manager_instance
                manager = get_session_manager_instance()
                history = manager.get_session(session_id).history if manager else ()
            except Exception:
                history = ()  # agent threads and tasks have no chat session
    marks |= _history_marks(history or ())
    if _prompt_has_outside_content(messages):
        marks.add("outside")
    return marks


def history_marks_for_summary(history: Iterable[Any]) -> List[str]:
    """Marks to carry onto a compaction summary, which replaces the history."""
    return sorted(_history_marks(history))


# ── Approval rules ───────────────────────────────────────────────────────────

def _args(content: Any) -> Dict[str, Any]:
    """The arguments as the tool itself will read them.

    Uses the tools' own parser: they also accept {"body": {...}}, and a rule
    that only looked at the outer object would not see the real action.
    """
    from src.tool_implementations import _parse_tool_args
    try:
        parsed = _parse_tool_args(content or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _http_method(content: Any) -> str:
    args = _args(content)
    if args:
        return str(args.get("method") or "GET").strip().upper()
    # api_call also accepts "integration\nMETHOD path\nbody".
    lines = str(content or "").strip().split("\n")
    first = lines[1].strip().split(" ", 1)[0] if len(lines) > 1 else "GET"
    return first.upper()


def _recipients(args: Dict[str, Any]) -> List[str]:
    found: List[str] = []
    for key in ("to", "cc", "bcc"):
        value = args.get(key)
        parts = value if isinstance(value, list) else str(value or "").split(",")
        for part in parts:
            text = str(part or "").strip()
            if text:
                match = re.search(r"<([^<>]+)>\s*$", text)
                found.append((match.group(1) if match else text).strip().lower())
    return found


def _own_addresses(owner: Optional[str]) -> Set[str]:
    """Addresses of the owner's configured mailboxes. Empty on any failure."""
    try:
        from core.database import EmailAccount, SessionLocal
        db = SessionLocal()
        try:
            rows = db.query(EmailAccount).filter(EmailAccount.enabled == True)  # noqa: E712
            if owner:
                rows = rows.filter(
                    (EmailAccount.owner == owner) | (EmailAccount.owner.is_(None))
                )
            out: Set[str] = set()
            for row in rows.all():
                for value in (getattr(row, "from_address", ""), row.imap_user,
                              getattr(row, "smtp_user", "")):
                    if value and "@" in value:
                        out.add(value.strip().lower())
            return out
        finally:
            db.close()
    except Exception as exc:
        logger.warning("could not load the owner's email addresses: %s", exc)
        return set()


def _is_background_bash(content: Any) -> bool:
    try:
        from src.tool_execution import _split_bg_marker
        return bool(_split_bg_marker(str(content or ""))[0])
    except Exception:
        return True


def _sandbox_enabled() -> bool:
    return os.environ.get("CERBERUS_SANDBOX_ENABLED", "true").lower() != "false"


def _mcp_is_readonly(tool: str) -> bool:
    """Whether an MCP server describes this tool as read-only. Fails closed."""
    try:
        from src.mcp_manager import mcp_tool_is_readonly
        from src.tool_utils import get_mcp_manager
        manager = get_mcp_manager()
        _, server_id, name = tool.split("__", 2)
        for entry in (manager._tools.get(server_id) or []) if manager else []:
            if entry.get("name") == name:
                return mcp_tool_is_readonly(entry)
        return mcp_tool_is_readonly({"name": name})
    except Exception:
        return False


def approval_reason(
    tool: Optional[str],
    content: Any,
    *,
    marks: Iterable[str] = (),
    unattended: bool = False,
    owner: Optional[str] = None,
) -> Optional[str]:
    """Why this call must wait for the user, or None when it may run now.

    ``unattended`` is for scheduled runs. There, nobody can answer right away,
    so mail the user themselves scheduled still goes out unless the run has
    read outside content first. Mail to the owner's own address always may.
    """
    raw = str(tool or "")
    name = base_name(raw)
    args = _args(content)
    marks = set(marks)
    outside = bool(marks)
    flagged = "flagged" in marks
    after = "This chat has read content from outside, so this needs your OK."

    if name in _EMAIL_SENDS:
        if not unattended:
            return "Email is only sent with your OK."
        if not outside and name == "send_email":
            return None
        recipients = _recipients(args)
        if name == "send_email" and recipients and not flagged:
            if set(recipients) <= _own_addresses(owner):
                return None
        return "This run has read content from outside, so sending needs your OK."

    if name == "delete_email" or (
        name == "bulk_email" and str(args.get("action") or "").lower() not in
        ("mark_read", "mark_unread", "archive")
    ):
        if unattended and not _truthy(args.get("permanent")) and not flagged:
            return None  # goes to Trash or Junk, so it can be undone
        return "Email is only deleted with your OK."

    if name == "bash" and _is_background_bash(content):
        return "This command would run on your computer, outside the sandbox."

    if name == "app_api":
        from src.tool_implementations import _canonical_app_api_path
        path = (_canonical_app_api_path(args.get("path")) or "").lower()
        if _http_method(content) != "GET" and "/email" in path:
            return "Changes to your email need your OK."

    if not outside:
        return None

    if name in _CONFIG_TOOLS:
        action = str(args.get("action") or "").strip().lower()
        if not args and str(content or "").strip():
            return after  # free-form arguments: can't tell, so ask
        return None if action in _READ_ACTIONS else after
    if name in _VAULT_TOOLS or name in _HOST_MODEL_TOOLS:
        return after
    if name in ("api_call", "app_api"):
        if _http_method(content) != "GET":
            return after
    elif name in ("bash", "python") and not _sandbox_enabled():
        return after
    elif raw.startswith(_BROWSER_PREFIX):
        step = raw[len(_BROWSER_PREFIX):].replace("browser_", "", 1)
        if step.startswith(_BROWSER_RISKY):
            return after
        if flagged and not step.startswith(_BROWSER_READS):
            return "Something this chat read looked like an attack, so this needs your OK."
    elif raw.startswith("mcp__") and not raw.startswith(_LOCAL_MCP_PREFIXES) \
            and not raw.startswith(_EMAIL_PREFIX):
        if not _mcp_is_readonly(raw):
            return after

    if flagged and name in _FLAGGED_TOOLS:
        action = str(args.get("action") or "").strip().lower()
        if name in ("manage_memory", "manage_calendar") and action in _READ_ACTIONS:
            return None
        return "Something this chat read looked like an attack, so this needs your OK."
    return None


def describe_action(tool: Optional[str], content: Any) -> str:
    """One plain line saying what approving would do."""
    name = base_name(tool)
    args = _args(content)
    if name == "send_email":
        who = ", ".join(_recipients(args)) or "(no recipient)"
        return f"Send an email to {who}: {str(args.get('subject') or '(no subject)')[:120]}"
    if name == "reply_to_email":
        everyone = " to everyone" if _truthy(args.get("reply_all")) else ""
        return f"Reply{everyone} to email {args.get('uid') or ''}".strip()
    if name == "delete_email":
        permanent = " permanently" if _truthy(args.get("permanent")) else ""
        return f"Delete email {args.get('uid') or ''}{permanent}".strip()
    if name == "bulk_email":
        count = "all unread emails" if _truthy(args.get("all_unread")) else f"{len(args.get('uids') or [])} emails"
        permanent = " permanently" if _truthy(args.get("permanent")) else ""
        return f"{str(args.get('action') or 'change').capitalize()} {count}{permanent}"
    if name in ("api_call", "app_api"):
        target = args.get("path") or args.get("integration") or ""
        return f"{_http_method(content)} {target}".strip()
    action = str(args.get("action") or "").strip()
    return f"Run {name}" + (f" ({action})" if action else "")


def reject_agent_loopback(request: Any) -> None:
    """Refuse what only the user may do when it comes through the agent's own
    HTTP loopback: deciding on approvals, and carrying on or clearing the log.

    ``app_api`` calls carry the in-process tool token and may impersonate the
    owner, so ``require_user`` alone would let an agent approve itself.
    """
    from fastapi import HTTPException
    from core.middleware import INTERNAL_TOOL_HEADER

    headers = getattr(request, "headers", None) or {}
    state_user = getattr(getattr(request, "state", None), "current_user", None)
    if headers.get(INTERNAL_TOOL_HEADER) or state_user == "internal-tool":
        raise HTTPException(403, "Only the user can do this")
