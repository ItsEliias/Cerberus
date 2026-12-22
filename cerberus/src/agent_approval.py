"""In-process approval store for Phase 3 agent write-file gates.

When the agent loop intercepts a tool call that needs approval (src/tool_policy.py,
src/injection_guard.py),
it stores a pending approval here and emits a `tool_approval_request` SSE event.
The user approves or rejects via the thread/approve endpoint.  On approval the
tool is executed immediately and the result stored; on the next send_message the
result is injected into the conversation so the agent can continue.

Thread-safe.  Approvals expire after _TTL_SECONDS (1 hour by default).  Server
restart clears all pending approvals — callers must re-trigger the write.
"""

from __future__ import annotations

import threading
import time
import uuid
from typing import Dict, Optional

_TTL_SECONDS: float = 3600.0

_store: Dict[str, dict] = {}
_lock = threading.Lock()


def store_pending(
    *,
    agent_id: str,
    thread_id: str,
    tool_name: str,
    tool_args: dict,
    preview: str,
    owner: Optional[str] = None,
    origin: str = "",
    reason: str = "",
    ttl: Optional[float] = None,
) -> str:
    """Queue a tool call for the user's decision and return its request id.

    ``origin`` says where the call came from (``chat``, ``task``, ``skill``,
    ``agent`` or ``gateway``) so the UI and the endpoints can tell them apart.
    ``ttl`` overrides the default lifetime for runs nobody is watching.
    """
    request_id = str(uuid.uuid4())
    with _lock:
        _store[request_id] = {
            "request_id": request_id,
            "agent_id": agent_id,
            "thread_id": thread_id,
            "tool_name": tool_name,
            "tool_args": tool_args,
            "preview": preview,
            "owner": owner or "",
            "origin": origin or ("agent" if agent_id else "gateway"),
            "reason": reason,
            "ttl": ttl,
            "status": "pending",
            "result": None,
            "created_at": time.time(),
        }
    # Best-effort mobile push so the operator hears about the pending
    # approval when they're away from the desktop. Resolution + dispatch
    # are wrapped — every failure path is swallowed so the approval store
    # write (the only thing the caller actually needs) never breaks.
    _notify_owner_of_pending_approval(agent_id, tool_name, preview, owner)
    return request_id


def _notify_owner_of_pending_approval(
    agent_id: str, tool_name: str, preview: str, owner: Optional[str] = None,
) -> None:
    try:
        from core.database import CerberusAgent, SessionLocal
        from src.push_notifications import send_push_notification

        if not owner:
            db = SessionLocal()
            try:
                agent = (
                    db.query(CerberusAgent)
                    .filter(CerberusAgent.id == agent_id)
                    .first()
                )
                if agent is not None:
                    owner = agent.owner
            finally:
                try:
                    db.close()
                except Exception:
                    pass
        if not owner:
            return
        body_preview = (preview or "").strip()
        if len(body_preview) > 140:
            body_preview = body_preview[:139] + "…"
        send_push_notification(
            owner,
            title="Cerberus — approval needed",
            body=f"{tool_name}: {body_preview}",
            data={"kind": "approval", "tool_name": tool_name},
        )
    except Exception:
        # Notifications are auxiliary — never let a logging blip break the
        # approval store. No re-raise, no log noise from here either; the
        # push helper logs its own warnings already.
        pass


def _expired(entry: dict, now: float) -> bool:
    ttl = entry.get("ttl") or _TTL_SECONDS
    return now - entry["created_at"] > ttl


def get_pending(request_id: str) -> Optional[dict]:
    with _lock:
        entry = _store.get(request_id)
        if entry is None:
            return None
        if _expired(entry, time.time()):
            del _store[request_id]
            return None
        return dict(entry)


def approve(request_id: str) -> Optional[dict]:
    """Mark a pending approval as approved.  Returns the entry or None if not found."""
    with _lock:
        entry = _store.get(request_id)
        if not entry or entry["status"] != "pending":
            return None
        entry["status"] = "approved"
        return dict(entry)


def reject(request_id: str) -> bool:
    """Mark a pending approval as rejected.  Returns True if found."""
    with _lock:
        entry = _store.get(request_id)
        if not entry or entry["status"] != "pending":
            return False
        entry["status"] = "rejected"
        return True


def set_result(request_id: str, result: dict) -> None:
    """Store the executed tool result and mark status='executed'."""
    with _lock:
        if request_id in _store:
            _store[request_id]["result"] = result
            _store[request_id]["status"] = "executed"


def take_chat_results(session_id: str) -> list:
    """Executed chat approvals whose result the model hasn't seen yet.

    Entries stay in the store (recent activity reads them) but are handed
    out only once."""
    with _lock:
        fresh = [
            e for e in _store.values()
            if e["thread_id"] == session_id
            and e["status"] == "executed"
            and e.get("origin") not in ("agent", "gateway")
            and not e.get("delivered")
        ]
        for entry in fresh:
            entry["delivered"] = True
        return [dict(e) for e in fresh]


def pop_executed(agent_id: str, thread_id: str) -> Optional[dict]:
    """Return and remove the first executed approval for this agent thread."""
    with _lock:
        for rid, entry in list(_store.items()):
            if (
                entry["agent_id"] == agent_id
                and entry["thread_id"] == thread_id
                and entry["status"] == "executed"
            ):
                del _store[rid]
                return entry
        return None


def list_pending_for_agent(agent_id: str) -> list:
    """Return all pending (not yet decided) approvals for an agent."""
    now = time.time()
    with _lock:
        return [
            dict(e) for e in _store.values()
            if e["agent_id"] == agent_id
            and e["status"] == "pending"
            and not _expired(e, now)
        ]


def list_pending_for_owner(owner: str, session_id: str = "") -> list:
    """Pending approvals this user may decide on, newest first.

    An entry with no recorded owner predates owner tracking or comes from
    single-user mode, so only a caller without a username sees it."""
    return [
        e for e in list_all_pending()
        if (e.get("owner") or "") == (owner or "")
        and (not session_id or e["thread_id"] == session_id)
    ]


def list_all_pending() -> list:
    """Return ALL non-expired pending approvals, newest first.

    Gateway-origin approvals are stored with `agent_id=""`, so
    `list_pending_for_agent` won't surface them; the CC gateway tab uses
    this helper to render approval cards regardless of origin. Each entry
    is a shallow copy — caller may safely serialize or mutate without
    affecting the live store."""
    now = time.time()
    with _lock:
        pending = [
            dict(e) for e in _store.values()
            if e["status"] == "pending"
            and not _expired(e, now)
        ]
    pending.sort(key=lambda e: e["created_at"], reverse=True)
    return pending


def _cleanup_expired() -> None:
    now = time.time()
    with _lock:
        expired = [
            rid for rid, e in _store.items()
            if _expired(e, now)
        ]
        for rid in expired:
            del _store[rid]


# ── V4 Phase 4a: per-session rate limiting for gateway-approved tool calls ──

def count_executed_today(agent_id: str, thread_id: str, tool_name: str) -> int:
    """Count `executed` approvals for this (agent_id, thread_id, tool_name)
    triple in the trailing 24 hours.

    Used by the gateway approval endpoint to cap side-effecting actions per
    session (e.g. 3 emails or 10 calendar writes per Discord channel per day).
    The store is in-process and cleared on restart, so a restart effectively
    resets the per-session window — that's intentional (the per-channel
    `!reset` already invalidates the upstream session cache and any rate
    cap with it)."""
    cutoff = time.time() - 86400.0
    with _lock:
        return sum(
            1
            for e in _store.values()
            if e["agent_id"] == agent_id
            and e["thread_id"] == thread_id
            and e["tool_name"] == tool_name
            and e["status"] == "executed"
            and e["created_at"] >= cutoff
        )


def count_pending() -> int:
    """Total non-expired pending approvals across all sessions/agents.

    Used by the gateway status endpoint for the dashboard badge."""
    now = time.time()
    with _lock:
        return sum(
            1
            for e in _store.values()
            if e["status"] == "pending"
            and not _expired(e, now)
        )


def list_recent_executed(limit: int = 5) -> list:
    """Return up to `limit` recently-executed approvals, newest first.

    Each entry is a shallow copy of the stored dict — caller may safely
    mutate or serialize without affecting the live store."""
    with _lock:
        executed = [
            dict(e) for e in _store.values() if e["status"] == "executed"
        ]
    executed.sort(key=lambda e: e["created_at"], reverse=True)
    return executed[: max(0, int(limit))]
