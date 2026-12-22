"""Approve or reject actions the assistant is holding for the user.

  GET    /api/approvals[?session_id=…]  what is waiting for this user
  PATCH  /api/approvals/{request_id}    run the held action, once
  DELETE /api/approvals/{request_id}    drop it

Covers chats, scheduled tasks and skill tests. Agent threads and gateway
sessions keep their own endpoints, which add allowlist and rate-limit checks.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List

from fastapi import APIRouter, HTTPException, Request

from src import agent_approval
from src.auth_helpers import require_user
from src.injection_guard import base_name, describe_action, reject_agent_loopback

logger = logging.getLogger(__name__)

_OWN_ENDPOINT_ORIGINS = ("agent", "gateway")
# Long enough for any real email. The card says so if something was cut.
_MAX_BODY_CHARS = 20_000


def _details(content: str) -> Dict[str, Any]:
    """Split tool arguments into short labelled fields and one long body.

    Every argument is shown. The user is approving exactly this call, so
    hiding a field (a bcc, say) would defeat the point.
    """
    try:
        args = json.loads(content or "{}")
    except (TypeError, ValueError):
        args = None
    if not isinstance(args, dict):
        fields: List[List[str]] = []
        body = str(content or "")
    else:
        body = str(args.pop("body", "") or "")
        fields = [
            [str(key), value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)]
            for key, value in args.items() if value not in (None, "", [], {})
        ]
    return {
        "fields": fields,
        "body": body[:_MAX_BODY_CHARS],
        "truncated": len(body) > _MAX_BODY_CHARS,
    }


def _failure(result: Dict[str, Any]) -> str:
    """The error text if the action failed, else "".

    MCP servers often report a failure as ordinary text with exit code 0, so
    the text is checked too. Saying "done" about an unsent email is worse
    than an occasional false alarm.
    """
    text = str(result.get("output") or result.get("stdout") or "").strip()
    if result.get("error"):
        return str(result["error"])
    if result.get("exit_code") not in (None, 0):
        return text or f"exit code {result['exit_code']}"
    if text.lower().startswith(("error", "failed", "failure")) or '"success": false' in text.lower():
        return text
    return ""


def serialize(entry: Dict[str, Any]) -> Dict[str, Any]:
    content = (entry.get("tool_args") or {}).get("content", "")
    return {
        "request_id": entry["request_id"],
        "session_id": entry.get("thread_id") or "",
        "origin": entry.get("origin") or "",
        "tool": base_name(entry.get("tool_name")),
        "summary": describe_action(entry.get("tool_name"), content),
        "reason": entry.get("reason") or "",
        "created_at": entry.get("created_at"),
        **_details(content),
    }


def _note_in_chat(entry: Dict[str, Any], line: str) -> None:
    """Record the decision in the chat so the model knows the outcome."""
    session_id = entry.get("thread_id")
    if not session_id:
        return
    try:
        from core.models import ChatMessage, get_session_manager_instance
        manager = get_session_manager_instance()
        if manager and manager.get_session(session_id):
            manager.add_message(session_id, ChatMessage(
                "assistant", line, metadata={"approval": entry["request_id"]},
            ))
            manager.save_sessions()
    except Exception as exc:
        logger.warning("could not record the approval in the chat: %s", exc)


def setup_approval_routes() -> APIRouter:
    router = APIRouter(prefix="/api/approvals", tags=["approvals"])

    def _own_pending(request_id: str, request: Request) -> tuple[Dict[str, Any], str]:
        owner = require_user(request)
        reject_agent_loopback(request)
        entry = agent_approval.get_pending(request_id)
        # Same answer for "not yours" and "not there": don't confirm ids.
        if (
            not entry
            or entry["status"] != "pending"
            or (entry.get("owner") or "") != owner
        ):
            raise HTTPException(404, "Approval request not found or already decided")
        if entry.get("origin") in _OWN_ENDPOINT_ORIGINS:
            raise HTTPException(403, "Decide on this one from its agent or gateway view")
        return entry, owner

    @router.get("")
    def list_approvals(request: Request, session_id: str = "") -> Dict[str, Any]:
        owner = require_user(request)
        return {"pending": [
            serialize(e)
            for e in agent_approval.list_pending_for_owner(owner, session_id)
            if e.get("origin") not in _OWN_ENDPOINT_ORIGINS
        ]}

    @router.patch("/{request_id}")
    async def approve(request_id: str, request: Request) -> Dict[str, Any]:
        _, owner = _own_pending(request_id, request)
        entry = agent_approval.approve(request_id)  # atomic: a second click loses
        if not entry:
            raise HTTPException(404, "Approval request not found or already decided")

        from src.agent_tools import ToolBlock, execute_tool_block
        content = entry["tool_args"].get("content", "")
        summary = describe_action(entry["tool_name"], content)
        try:
            desc, result = await execute_tool_block(
                ToolBlock(entry["tool_name"], content),
                session_id=entry["thread_id"] or None,
                owner=owner or None,
            )
        except Exception as exc:
            logger.exception("approved action failed")
            desc, result = entry["tool_name"], {"error": str(exc), "exit_code": 1}
        agent_approval.set_result(request_id, {"desc": desc, "result": result})

        error = _failure(result)
        _note_in_chat(entry, f"{'Approved, but it failed' if error else 'Approved and done'}: {summary}")
        return {
            "approved": True,
            "ok": not error,
            "request_id": request_id,
            "summary": summary,
            "error": error[:500],
        }

    @router.delete("/{request_id}")
    def reject(request_id: str, request: Request) -> Dict[str, Any]:
        entry, _ = _own_pending(request_id, request)
        if not agent_approval.reject(request_id):
            raise HTTPException(404, "Approval request not found or already decided")
        summary = describe_action(entry["tool_name"], entry["tool_args"].get("content", ""))
        _note_in_chat(entry, f"You rejected this, so it was not done: {summary}")
        return {"rejected": True, "request_id": request_id, "summary": summary}

    return router
