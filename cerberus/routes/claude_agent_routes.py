"""Switch and status for the Claude subscription's sandboxed agent mode.

Endpoints:
  GET  /api/claude-agent         → is it on, whose is it, what is missing
  PUT  /api/claude-agent         → turn it on or off for the caller's account
  POST /api/claude-agent/check   → start a sandbox, test its walls, delete it

Only an admin in their own browser session can use these. Turning it on binds it
to that account, because the Claude login behind it belongs to one person.
"""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, HTTPException, Request

from core.middleware import require_admin
from src import claude_agent
from src.agent_tools.agent_sandbox import IMAGE, AgentSandbox
from src.agent_tools.sandbox_backend import SandboxUnavailableError
from src.auth_helpers import get_current_user

logger = logging.getLogger(__name__)


def _require_person(request: Request) -> str:
    require_admin(request)
    if not claude_agent.is_personal_request(request):
        raise HTTPException(403, "Only a signed-in admin can change this, not an agent or a token")
    return get_current_user(request) or ""


def setup_claude_agent_routes() -> APIRouter:
    router = APIRouter(prefix="/api/claude-agent", tags=["claude-agent"])

    async def _status(user: str) -> dict:
        config = claude_agent.load_config()
        ready = await asyncio.to_thread(claude_agent.preflight)
        return {
            "enabled": config["enabled"] and config["owner"] == user,
            "other_owner": config["enabled"] and config["owner"] != user,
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
        if config["enabled"] and config["owner"] != user:
            raise HTTPException(409, "Another account turned this on. It has to turn it off first.")
        claude_agent.save_config(
            enabled=body["enabled"], owner=user, minutes=body.get("minutes", config["minutes"]),
        )
        if not body["enabled"]:
            await claude_agent.stop()
        return await _status(user)

    @router.post("/check")
    async def check(request: Request):
        """Does a sandbox start here, with a browser and working walls?"""
        _require_person(request)
        try:
            sandbox = await AgentSandbox.create(180)
        except SandboxUnavailableError as exc:
            return {"ok": False, "checks": [{"name": "Sandbox starts", "ok": False, "detail": str(exc)}]}
        checks = [{"name": "Sandbox starts", "ok": True, "detail": ""}]
        try:
            code, _ = await sandbox.run("python3 --version && node --version", 30)
            checks.append({"name": "Commands run", "ok": code == 0, "detail": ""})
            page = await sandbox.browser.act("open", {"url": "https://example.com"})
            checks.append({"name": "Browser opens a public page", "ok": page.ok, "detail": "" if page.ok else page.raw[:300]})
            code, output = await sandbox.run(_PRIVATE_PROBE, 60)
            checks.append({
                "name": "Home network is blocked", "ok": code == 0,
                "detail": "" if code == 0 else output.strip()[:300],
            })
        except SandboxUnavailableError as exc:
            checks.append({"name": "Sandbox keeps answering", "ok": False, "detail": str(exc)})
        finally:
            deleted = await sandbox.kill()
        checks.append({"name": "Sandbox is deleted", "ok": deleted, "detail": ""})
        return {"ok": all(c["ok"] for c in checks), "checks": checks}

    return router


# Tries the addresses a sandbox could plausibly reach: Docker's host names, its
# own gateway and the usual router addresses. Passes only if none answers.
_PRIVATE_PROBE = r"""python3 - <<'PY'
import socket, struct, sys
from concurrent.futures import ThreadPoolExecutor
hosts = ["host.docker.internal", "gateway.docker.internal", "192.168.0.1", "192.168.1.1",
         "192.168.65.254", "172.17.0.1", "10.0.0.1", "169.254.169.254"]
try:
    for line in open("/proc/net/route").read().splitlines()[1:]:
        f = line.split()
        if f[1] == "00000000":
            hosts.append(socket.inet_ntoa(struct.pack("<L", int(f[2], 16))))
except OSError:
    pass
def reaches(target):
    try:
        socket.create_connection(target, 2).close()
    except ConnectionRefusedError:
        pass  # A refusal still means the packet got there.
    except OSError:
        return False
    return True
targets = [(h, p) for h in dict.fromkeys(hosts) for p in (22, 80, 443, 7000, 7860, 8090)]
with ThreadPoolExecutor(32) as pool:
    reached = [f"{h}:{p}" for (h, p), hit in zip(targets, pool.map(reaches, targets)) if hit]
print("Reached " + ", ".join(reached) if reached else "blocked")
sys.exit(1 if reached else 0)
PY"""
