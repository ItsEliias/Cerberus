"""Sandbox credentials — secrets agent code can use but never read.

Endpoints (all admin-only; a secret is never returned):
  GET    /api/sandbox/credentials         → stored credentials without secrets
  PUT    /api/sandbox/credentials         → create or replace one by name
  DELETE /api/sandbox/credentials/{name}  → remove one

The agent's own loopback calls are refused. A credential is only as safe as the
host it is bound to, so choosing that host has to stay with a person.

Changes apply to the next sandbox, with no restart.
"""
from __future__ import annotations

import secrets

from fastapi import APIRouter, HTTPException, Request

from core.middleware import INTERNAL_TOOL_HEADER, INTERNAL_TOOL_TOKEN, require_admin
from src.agent_tools.sandbox_credentials import (
    SandboxCredentialError,
    delete_credential,
    list_credentials,
    save_credential,
)


def _require_human_admin(request: Request) -> None:
    require_admin(request)
    header = request.headers.get(INTERNAL_TOOL_HEADER) or ""
    if (
        getattr(request.state, "current_user", None) == "internal-tool"
        or secrets.compare_digest(header.encode(), INTERNAL_TOOL_TOKEN.encode())
    ):
        raise HTTPException(403, "Agents can't manage sandbox credentials")


def setup_sandbox_credential_routes() -> APIRouter:
    router = APIRouter(prefix="/api/sandbox")

    @router.get("/credentials")
    async def get_credentials(request: Request):
        _require_human_admin(request)
        try:
            return {"credentials": list_credentials()}
        except SandboxCredentialError as exc:
            raise HTTPException(500, str(exc)) from exc

    @router.put("/credentials")
    async def put_credential(request: Request):
        _require_human_admin(request)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(400, "body must be JSON")
        if not isinstance(body, dict):
            raise HTTPException(400, "body must be a JSON object")
        try:
            return {"credential": save_credential(body)}
        except SandboxCredentialError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.delete("/credentials/{name}")
    async def remove_credential(name: str, request: Request):
        _require_human_admin(request)
        try:
            found = delete_credential(name)
        except SandboxCredentialError as exc:
            raise HTTPException(500, str(exc)) from exc
        if not found:
            raise HTTPException(404, "No credential with that name")
        return {"ok": True}

    return router
