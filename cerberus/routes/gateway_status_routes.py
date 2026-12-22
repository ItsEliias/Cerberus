"""Gateway status route — snapshot of inbound-gateway state for the CC HUD.

  GET /api/gateway/status      — counts + recent activity (no per-request detail)
  GET /api/gateway/approvals   — per-pending request_id/tool/preview/created_at,
                                 the source-of-truth for the CC approval cards

Both endpoints are owner-only (require_user) and no-op tolerant — every
section degrades to a safe default rather than 500ing the dashboard.
"""

from __future__ import annotations

import datetime as _dt
import json as _json
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Query, Request

from src.auth_helpers import require_user

logger = logging.getLogger(__name__)


# Platforms surfaced in the status block. Order = display order in the HUD.
_PLATFORM_ENVS = (
    ("discord", "DISCORD_BOT_TOKEN"),
    ("telegram", "TELEGRAM_BOT_TOKEN"),
    ("slack", "SLACK_BOT_TOKEN"),
)


def _platform_state() -> Dict[str, str]:
    """Map platform -> 'configured' | 'not_configured' based on bot tokens."""
    out: Dict[str, str] = {}
    for name, env in _PLATFORM_ENVS:
        out[name] = "configured" if os.environ.get(env, "").strip() else "not_configured"
    return out


def _allowlist_count() -> int:
    """Count of distinct addresses in GATEWAY_EMAIL_ALLOWLIST (zero when unset).

    Lowercased + de-duped to match the parsing in the approve endpoint."""
    raw = os.environ.get("GATEWAY_EMAIL_ALLOWLIST", "").strip()
    if not raw:
        return 0
    addrs = {p.strip().lower() for p in raw.split(",") if p.strip()}
    return len(addrs)


def _ago(seconds: float) -> str:
    """Render a "Xs/m/h/d ago" string for the activity feed."""
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s ago"
    if s < 3600:
        return f"{s // 60}m ago"
    if s < 86400:
        return f"{s // 3600}h ago"
    return f"{s // 86400}d ago"


def _serialize_recent(entries: List[dict]) -> List[Dict[str, Any]]:
    """Convert agent_approval entries into the dashboard activity-feed shape."""
    from src.agent_approval import outcome_of
    now = time.time()
    items: List[Dict[str, Any]] = []
    for e in entries:
        try:
            items.append({
                "tool": e.get("tool_name") or "",
                "status": e.get("status") or "",
                "failed": outcome_of(e.get("result") or {})[0],
                "ago": _ago(now - float(e.get("created_at") or now)),
            })
        except Exception:
            # Never let a single malformed entry 500 the whole dashboard fetch.
            continue
    return items


def _serialize_pending(entries: List[dict]) -> List[Dict[str, Any]]:
    """Convert pending agent_approval entries into the card-list shape.

    Returns request_id + tool + preview + created_at (ISO UTC, no offset)
    per entry. The preview is truncated to 2000 chars at store time; we
    cap again here at 400 so even a runaway preview can't blow up the
    SSE/HTTP body. Malformed entries are silently skipped — never let a
    single bad row 500 the whole approvals fetch."""
    from src import agent_approval as _aa
    from src.approval_details import describe
    items: List[Dict[str, Any]] = []
    for e in entries:
        try:
            ts = float(e.get("created_at") or 0)
            iso = (
                _dt.datetime.utcfromtimestamp(ts).isoformat() + "Z"
                if ts else ""
            )
            content = (e.get("tool_args") or {}).get("content") or ""
            preview = e.get("preview") or ""
            if isinstance(preview, str) and len(preview) > 400:
                preview = preview[:400] + "…"
            items.append({
                "request_id": e.get("request_id") or "",
                "tool": e.get("tool_name") or "",
                "preview": preview,
                "origin": e.get("origin") or "",
                "reason": e.get("reason") or "",
                "created_at": iso,
                "expires_at": (
                    _dt.datetime.utcfromtimestamp(ts + (e.get("ttl") or _aa._TTL_SECONDS)).isoformat() + "Z"
                    if ts else ""
                ),
                # Together with `origin`, says which endpoint decides this one.
                "agent_id": e.get("agent_id") or "",
                "details": describe(e.get("tool_name") or "", content),
            })
        except Exception:
            continue
    return items


def _own_approvals(entries: List[dict], owner: str) -> List[dict]:
    """Keep approvals raised by this user's sessions or agents.

    The store is process-wide and a preview holds the file or email the agent
    wants to write, so one account must not see another's. An empty owner is
    single-user mode, where everything belongs to the caller."""
    if not owner:
        return entries
    recorded = [e for e in entries if e.get("owner")]
    unrecorded = [e for e in entries if not e.get("owner")]
    keep = {id(e) for e in recorded if e["owner"] == owner} | {
        id(e) for e in _owned_through_db(unrecorded, owner)
    }
    return [e for e in entries if id(e) in keep]


def _owned_through_db(entries: List[dict], owner: str) -> List[dict]:
    """For approvals stored without an owner: look up whose session or agent it was."""
    from core.database import AgentThread, CerberusAgent, Session as DbSession, SessionLocal
    thread_ids = {e.get("thread_id") for e in entries if e.get("thread_id")}
    agent_ids = {e.get("agent_id") for e in entries if e.get("agent_id")}
    mine = set()
    db = SessionLocal()
    try:
        for model, ids in ((DbSession, thread_ids), (AgentThread, thread_ids), (CerberusAgent, agent_ids)):
            if ids:
                mine.update(r[0] for r in db.query(model.id).filter(model.id.in_(ids), model.owner == owner))
    finally:
        db.close()
    return [e for e in entries if e.get("thread_id") in mine or e.get("agent_id") in mine]


def _mask_channel_id(raw: Optional[str]) -> str:
    """Replace the middle portion of a channel/chat ID with asterisks.

    Keeps the first 3 and last 3 characters visible so the log is useful
    for cross-referencing without exposing the full numeric ID.
    """
    if not raw:
        return ""
    s = str(raw)
    if len(s) <= 6:
        return "*" * len(s)
    return s[:3] + "*" * (len(s) - 6) + s[-3:]


def setup_gateway_status_routes() -> APIRouter:
    """Factory for the gateway-status router. Mounted on /api/gateway/status."""

    router = APIRouter(prefix="/api/gateway", tags=["gateway-status"])

    @router.get("/status")
    def gateway_status(request: Request) -> Dict[str, Any]:
        # Owner-only — the status snapshot includes config-state and pending
        # action counts; not for anonymous callers.
        owner = require_user(request)

        platforms = _platform_state()
        gateway_enabled = any(v == "configured" for v in platforms.values())
        email_count = _allowlist_count()

        # Approval store reads degrade to zero/empty on any failure so the
        # dashboard always renders something.
        try:
            from src import agent_approval as _aa
            pending = len(_own_approvals(_aa.list_all_pending(), owner))
            recent = _serialize_recent(_own_approvals(_aa.list_recent_executed(limit=50), owner)[:5])
        except Exception as exc:
            logger.warning("gateway_status: approval store read failed: %s", exc)
            pending = 0
            recent = []

        return {
            "gateway_enabled": gateway_enabled,
            "platforms": platforms,
            "email_allowlist_count": email_count,
            "email_enabled": email_count > 0,
            "pending_approvals": pending,
            "recent_approvals": recent,
        }

    @router.get("/approvals")
    def gateway_approvals(request: Request) -> Dict[str, Any]:
        """Full list of pending gateway approvals, newest first.

        Returns request_id + tool + preview + created_at per pending entry,
        plus `details` (what the action would do, in plain words) and
        `expires_at`. Requests from other users are left out.

        A card with no `agent_id` is decided with PATCH/DELETE
        `/api/gateway/approve/{request_id}`, and one with an `agent_id` at
        `/api/agents/{agent_id}/thread/approve/{request_id}`.
        """
        owner = require_user(request)
        try:
            from src import agent_approval as _aa
            pending = _serialize_pending(_own_approvals(_aa.list_all_pending(), owner))
        except Exception as exc:
            logger.warning("gateway_approvals: approval store read failed: %s", exc)
            pending = []
        return {"pending": pending}

    @router.get("/messages")
    def gateway_messages(
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
    ) -> Dict[str, Any]:
        """Recent inbound gateway messages, owner-scoped, newest first.

        channel_id is masked in the response (middle digits replaced with *)
        so raw platform IDs are never returned over the API.
        """
        owner = require_user(request)
        try:
            from core.database import SessionLocal, GatewayMessage
            db = SessionLocal()
            try:
                rows = (
                    db.query(GatewayMessage)
                    .filter(GatewayMessage.owner == owner)
                    .order_by(GatewayMessage.timestamp.desc())
                    .limit(limit)
                    .all()
                )
                messages = []
                for row in rows:
                    try:
                        tool_calls = _json.loads(row.tool_calls_triggered or "[]")
                    except Exception:
                        tool_calls = []
                    ts = row.timestamp
                    iso = (ts.isoformat() + "Z") if ts else ""
                    messages.append({
                        "id": row.id,
                        "platform": row.platform or "",
                        "channel_id": _mask_channel_id(row.channel_id),
                        "sender": row.sender or "",
                        "message_preview": row.message_preview or "",
                        "agent_response_preview": row.agent_response_preview or "",
                        "tool_calls_triggered": tool_calls,
                        "was_approved": row.was_approved,
                        "timestamp": iso,
                    })
            finally:
                db.close()
        except Exception as exc:
            logger.warning("gateway_messages: read failed: %s", exc)
            messages = []
        return {"messages": messages}

    return router
