"""In-process approval store for Phase 3 agent write-file gates.

When the agent loop intercepts an approval-gated tool call (write_file, edit_file),
it stores a pending approval here and emits a `tool_approval_request` SSE event.
The user approves or rejects via the thread/approve endpoint.  On approval the
tool is executed immediately and the result stored; on the next send_message the
result is injected into the conversation so the agent can continue.

Thread-safe.  Approvals expire after _TTL_SECONDS (1 hour by default).

A request that is still waiting is also kept in the `pending_approvals` table,
so a restart doesn't lose it.  Only waiting requests are kept: the row is
deleted before the tool runs, and if that delete fails the approval is refused.
So a decided request can never come back as undecided and run a second time.
The clock isn't reset by a restart either.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from typing import Dict, Optional

logger = logging.getLogger(__name__)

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
    owner: str = "",
) -> str:
    request_id = str(uuid.uuid4())
    entry = {
        "request_id": request_id,
        "owner": owner or "",
        "agent_id": agent_id,
        "thread_id": thread_id,
        "tool_name": tool_name,
        "tool_args": tool_args,
        "preview": preview,
        "status": "pending",
        "result": None,
        "created_at": time.time(),
    }
    with _lock:
        _store[request_id] = entry
    _save_row(entry)
    # Best-effort mobile push so the operator hears about the pending
    # approval when they're away from the desktop. Resolution + dispatch
    # are wrapped — every failure path is swallowed so the approval store
    # write (the only thing the caller actually needs) never breaks.
    _notify_owner_of_pending_approval(agent_id, tool_name, preview)
    return request_id


def _notify_owner_of_pending_approval(
    agent_id: str, tool_name: str, preview: str,
) -> None:
    try:
        from core.database import CerberusAgent, SessionLocal
        from src.push_notifications import send_push_notification

        owner = None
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


def get_pending(request_id: str) -> Optional[dict]:
    with _lock:
        entry = _store.get(request_id)
        if entry is None:
            return None
        if time.time() - entry["created_at"] > _TTL_SECONDS:
            del _store[request_id]
            return None
        return dict(entry)


def approve(request_id: str) -> Optional[dict]:
    """Mark a pending approval as approved.

    Returns the entry, or None if it is unknown, expired or already decided.
    Raises RuntimeError if the decision can't be written down."""
    with _lock:
        entry = _store.get(request_id)
        if not entry or entry["status"] != "pending":
            return None
        if time.time() - entry["created_at"] > _TTL_SECONDS:
            return None
        if not _delete_rows([request_id]):
            raise RuntimeError("The decision could not be saved, so nothing was run")
        entry["status"] = "approved"
        return dict(entry)


def reject(request_id: str) -> bool:
    """Mark a pending approval as rejected.  Returns True if found."""
    with _lock:
        entry = _store.get(request_id)
        if not entry or entry["status"] != "pending":
            return False
        entry["status"] = "rejected"
        _delete_rows([request_id])
    _log_outcome(request_id, "rejected")
    return True


def set_result(request_id: str, result: dict) -> None:
    """Store the executed tool result and mark status='executed'."""
    with _lock:
        if request_id in _store:
            _store[request_id]["result"] = result
            _store[request_id]["status"] = "executed"
    failed, message = outcome_of(result)
    _log_outcome(request_id, "failed" if failed else "ok", message)


def outcome_of(result: dict) -> tuple:
    """(failed, message) for a stored result, so a tool that ran and reported an
    error isn't shown as a success."""
    outer = result if isinstance(result, dict) else {}
    inner = outer.get("result") if isinstance(outer.get("result"), dict) else {}
    error = outer.get("error") or inner.get("error")
    failed = bool(error) or inner.get("success") is False or inner.get("exit_code") not in (0, None)
    text = error or inner.get("output") or inner.get("stdout") or inner.get("stderr") or ""
    return failed, str(text)[:500]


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
            and now - e["created_at"] <= _TTL_SECONDS
        ]


def _visible(entry: dict, owner: Optional[str]) -> bool:
    return not owner or not entry.get("owner") or entry["owner"] == owner


def list_all_pending(owner: Optional[str] = None) -> list:
    """Return ALL non-expired pending approvals, newest first.

    With `owner`, leave out other users' requests: a preview can hold the text
    of their email or file.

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
            and now - e["created_at"] <= _TTL_SECONDS
            and _visible(e, owner)
        ]
    pending.sort(key=lambda e: e["created_at"], reverse=True)
    return pending


def _cleanup_expired() -> None:
    now = time.time()
    with _lock:
        expired = [
            rid for rid, e in _store.items()
            if now - e["created_at"] > _TTL_SECONDS
        ]
        for rid in expired:
            del _store[rid]


# ── Kept across a restart ────────────────────────────────────────────────────

def _save_row(entry: dict) -> None:
    """Best effort: without the row the request still works until a restart."""
    try:
        from core.database import PendingApproval, SessionLocal
        db = SessionLocal()
        try:
            db.add(PendingApproval(
                request_id=entry["request_id"], owner=entry["owner"],
                agent_id=entry["agent_id"], thread_id=entry["thread_id"],
                tool_name=entry["tool_name"], created_at=entry["created_at"],
                payload=json.dumps({"tool_args": entry["tool_args"], "preview": entry["preview"]}),
            ))
            # Set first: a decision made while this commits must still delete it.
            entry["saved"] = True
            db.commit()
        finally:
            db.close()
    except Exception as exc:
        entry["saved"] = False
        logger.warning("Approval request won't survive a restart: %s", exc)


def _delete_rows(request_ids: list) -> bool:
    """Forget saved requests. False only if a saved row may still be there."""
    saved = [rid for rid in request_ids if (_store.get(rid) or {}).get("saved")]
    if not saved:
        return True
    try:
        from core.database import PendingApproval, SessionLocal
        db = SessionLocal()
        try:
            db.query(PendingApproval).filter(
                PendingApproval.request_id.in_(saved)).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()
        return True
    except Exception as exc:
        logger.warning("Could not clear saved approval requests: %s", exc)
        return False


def restore_pending() -> int:
    """Load the requests still waiting when Cerberus stopped. Call at startup."""
    try:
        from core.database import PendingApproval, SessionLocal
        cutoff = time.time() - _TTL_SECONDS
        db = SessionLocal()
        try:
            expired = [r.request_id for r in db.query(PendingApproval.request_id).filter(
                PendingApproval.created_at < cutoff)]
            if expired:
                db.query(PendingApproval).filter(
                    PendingApproval.request_id.in_(expired)).delete(synchronize_session=False)
                db.commit()
            restored = {}
            for row in db.query(PendingApproval).all():
                try:
                    payload = json.loads(row.payload)
                    restored[row.request_id] = {
                        "request_id": row.request_id, "owner": row.owner,
                        "agent_id": row.agent_id, "thread_id": row.thread_id,
                        "tool_name": row.tool_name, "tool_args": payload["tool_args"],
                        "preview": payload["preview"], "status": "pending",
                        "result": None, "created_at": row.created_at, "saved": True,
                    }
                except (ValueError, KeyError, TypeError):
                    # Unreadable (for example the encryption key changed), so
                    # nobody could check what they would be approving.
                    logger.warning("Skipped an unreadable approval request")
        finally:
            db.close()
        with _lock:
            for rid, entry in restored.items():
                _store.setdefault(rid, entry)
        for rid in expired:
            _log_outcome(rid, "expired")
        return len(restored)
    except Exception as exc:
        logger.warning("Could not restore approval requests: %s", exc)
        return 0


def _log_outcome(request_id: str, status: str, message: str = "") -> None:
    from src import agent_journal
    agent_journal.settle_approval(request_id, status, message)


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


def count_pending(owner: Optional[str] = None) -> int:
    """Total non-expired pending approvals across all sessions/agents.

    Used by the gateway status endpoint for the dashboard badge."""
    now = time.time()
    with _lock:
        return sum(
            1
            for e in _store.values()
            if e["status"] == "pending"
            and now - e["created_at"] <= _TTL_SECONDS
            and _visible(e, owner)
        )


def list_recent_executed(limit: int = 5, owner: Optional[str] = None) -> list:
    """Return up to `limit` recently-executed approvals, newest first.

    Each entry is a shallow copy of the stored dict — caller may safely
    mutate or serialize without affecting the live store."""
    with _lock:
        executed = [
            dict(e) for e in _store.values()
            if e["status"] == "executed" and _visible(e, owner)
        ]
    executed.sort(key=lambda e: e["created_at"], reverse=True)
    return executed[: max(0, int(limit))]
