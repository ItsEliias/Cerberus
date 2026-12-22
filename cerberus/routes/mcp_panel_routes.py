"""Interactive panels that MCP servers attach to tool results (src/mcp_panels.py).

  GET  /api/mcp-panels/{id}           the call and its result, for the page
  GET  /api/mcp-panels/{id}/view      the panel itself, in a locked-down frame
  POST /api/mcp-panels/{id}/call      run one of the same server's tools
  POST /api/mcp-panels/{id}/resource  read one of the same server's resources

Only the chat's owner can use them, from their browser. The panel can't call
these itself: it asks static/js/mcpPanel.js, which asks the user where needed.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Dict

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import AnyUrl, BaseModel, Field, ValidationError

from src import mcp_panels
from src.auth_helpers import require_user
from src.injection_guard import reject_agent_loopback
from src.tool_security import owner_is_admin_or_single_user

logger = logging.getLogger(__name__)

_CALL_TIMEOUT_S = 120
_MAX_ARGUMENT_CHARS = 200_000


class PanelCall(BaseModel):
    name: str = Field(max_length=200)
    arguments: Dict[str, Any] = Field(default_factory=dict)
    confirmed: bool = False


class PanelResource(BaseModel):
    uri: str = Field(max_length=2000)


def setup_mcp_panel_routes(mcp_manager) -> APIRouter:
    router = APIRouter(prefix="/api/mcp-panels", tags=["mcp"])

    def _panel(panel_id: str, request: Request) -> Dict[str, Any]:
        owner = require_user(request)
        reject_agent_loopback(request)
        panel = mcp_panels.get(panel_id, owner)
        if not panel:
            raise HTTPException(404, "That panel is no longer saved")
        return panel

    def _live(panel_id: str, request: Request):
        """The panel's server, for something that reaches it."""
        panel = _panel(panel_id, request)
        # Chats let only admins use MCP tools, so a panel does too.
        if not owner_is_admin_or_single_user(panel["owner"] or None):
            raise HTTPException(403, "Only an admin can use MCP tools")
        session = mcp_manager._sessions.get(panel["server_id"])
        if not session:
            raise HTTPException(409, f"{panel['server_name']} isn't connected")
        return panel, session

    @router.get("/{panel_id}")
    async def describe(panel_id: str, request: Request):
        panel = _panel(panel_id, request)
        return {key: panel.get(key) for key in
                ("tool", "arguments", "result", "server_name", "border")}

    @router.get("/{panel_id}/view")
    async def view(panel_id: str, request: Request):
        panel = _panel(panel_id, request)
        csp = mcp_panels.build_csp(panel.get("csp") or {}, request.url.hostname or "")
        return HTMLResponse(panel["html"], headers={
            "Content-Security-Policy": csp,
            "Cache-Control": "no-store",
            "Permissions-Policy": "camera=(), microphone=(), geolocation=(), clipboard-read=(), clipboard-write=()",
        })

    @router.post("/{panel_id}/call")
    async def call(panel_id: str, body: PanelCall, request: Request):
        from src.agent_loop import _load_mcp_disabled_map
        from src.mcp_manager import mcp_tool_is_readonly

        panel, session = _live(panel_id, request)
        server_id = panel["server_id"]
        tool = mcp_manager._find_tool(server_id, body.name)
        if not tool or not mcp_panels.panel_may_use(tool):
            raise HTTPException(404, f"This panel can't use {body.name}")
        if body.name in _load_mcp_disabled_map().get(server_id, set()):
            raise HTTPException(403, f"{body.name} is switched off in Settings")
        if len(json.dumps(body.arguments)) > _MAX_ARGUMENT_CHARS:
            raise HTTPException(413, "That's too much to send to a tool")
        if not body.confirmed and not mcp_tool_is_readonly(tool):
            return JSONResponse({"needs_confirm": True})
        try:
            result = await asyncio.wait_for(
                session.call_tool(body.name, body.arguments), _CALL_TIMEOUT_S)
        except Exception as exc:
            logger.warning("panel call %s failed: %s", body.name, exc)
            raise HTTPException(502, f"{body.name} failed: {exc or type(exc).__name__}") from exc
        return {"result": mcp_panels.wire_result(result)}

    @router.post("/{panel_id}/resource")
    async def resource(panel_id: str, body: PanelResource, request: Request):
        _, session = _live(panel_id, request)
        try:
            uri = AnyUrl(body.uri)
        except ValidationError as exc:
            raise HTTPException(400, "That isn't a resource address") from exc
        try:
            result = await asyncio.wait_for(session.read_resource(uri), _CALL_TIMEOUT_S)
        except Exception as exc:
            raise HTTPException(502, f"Couldn't read it: {exc or type(exc).__name__}") from exc
        return {"result": mcp_panels.wire_result(result)}

    return router
