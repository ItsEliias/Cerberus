"""Switch and status for the Claude subscription's sandboxed agent mode.

Endpoints:
  GET  /api/claude-agent         → is it on, whose is it, what is missing
  PUT  /api/claude-agent         → turn it on or off for the caller's account
  POST /api/claude-agent/check   → start the sandboxes, test their walls, delete them

Only an admin in their own browser session can use these. Turning it on binds it
to that account, because the Claude login behind it belongs to one person.
"""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, HTTPException, Request

from core.middleware import require_admin
from src import claude_agent
from src.agent_tools.agent_sandbox import IMAGE
from src.agent_tools.sandbox_check import check_all, passed
from src.auth_helpers import get_current_user, owner_account_gone

logger = logging.getLogger(__name__)


def _require_person(request: Request) -> str:
    require_admin(request)
    if not claude_agent.is_personal_request(request):
        raise HTTPException(403, "Only a signed-in admin can change this, not an agent or a token")
    return get_current_user(request) or ""


def setup_claude_agent_routes() -> APIRouter:
    router = APIRouter(prefix="/api/claude-agent", tags=["claude-agent"])

    def _taken(config: dict, user: str) -> bool:
        """Is it on for another account? One that was deleted or renamed doesn't count."""
        return config["enabled"] and config["owner"] != user and not owner_account_gone(config["owner"])

    async def _status(user: str) -> dict:
        config = claude_agent.load_config()
        ready = await asyncio.to_thread(claude_agent.preflight)
        return {
            "enabled": config["enabled"] and config["owner"] == user,
            "other_owner": _taken(config, user),
            "minutes": config["minutes"],
            "ready": ready["ok"],
            "error": None if ready["ok"] else f"{ready['error']} {ready.get('action', '')}".strip(),
            "claude_version": ready.get("version"),
            "image": IMAGE,
            "running": claude_agent.running_chat() is not None,
        }

    @router.get("")
    async def get_status(request: Request):
        return await _status(_require_person(request))

    @router.put("")
    async def put_status(request: Request):
        user = _require_person(request)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(400, "body must be JSON")
        if not isinstance(body, dict) or not isinstance(body.get("enabled"), bool):
            raise HTTPException(400, "enabled must be true or false")
        config = claude_agent.load_config()
        if _taken(config, user):
            raise HTTPException(409, "Another account turned this on. It has to turn it off first.")
        claude_agent.save_config(
            enabled=body["enabled"], owner=user, minutes=body.get("minutes", config["minutes"]),
        )
        if not body["enabled"]:
            await claude_agent.stop()
        return await _status(user)

    @router.post("/check")
    async def check(request: Request):
        """Do the sandboxes start here, with a browser and working walls?"""
        _require_person(request)
        checks = await check_all()
        return {"ok": passed(checks), "checks": checks}

    return router
