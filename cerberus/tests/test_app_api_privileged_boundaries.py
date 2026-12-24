"""What the agent's app_api loopback may reach.

app_api calls Cerberus's own API with the in-process token, which admin routes
accept. Its blocklist must therefore judge the same path the router will serve,
and cover every route that would let a turn lift its own limits.
"""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from src.tool_implementations import do_app_api


@pytest.fixture
def sent(monkeypatch):
    """Record what would go out. do_app_api turns any client exception into an
    error result, so raising here would pass for an unblocked path too."""
    calls = []

    class Client:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            pass

        async def request(self, method, url, **kw):
            calls.append((method, url, kw.get("params")))
            return SimpleNamespace(status_code=200, json=lambda: {"ok": True}, text="")

        async def get(self, url, **_kw):
            return SimpleNamespace(json=lambda: {"paths": self.openapi})

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    calls_ns = SimpleNamespace(calls=calls, client=Client)
    return calls_ns


def _call(method, path, **extra):
    return asyncio.run(do_app_api(json.dumps({"method": method, "path": path, **extra}), owner="root"))


BLOCKED = [
    ("POST", "/api/shell/exec"), ("GET", "/api/users"), ("POST", "/api/tokens"),
    ("GET", "/api/vault/config"), ("POST", "/api/vault/unlock"),
    ("GET", "/api/export"), ("GET", "/api/export/"), ("POST", "/api/import"),
    ("POST", "/api/tools"), ("post", "api/tools/"), ("POST", "/api/tools?source=chat"),
    ("POST", "/api/mcp/servers"), ("POST", "/api/mcp/servers/s1/reconnect"),
    ("PATCH", "/api/mcp/servers/s1/tools"), ("DELETE", "/api/mcp/servers/s1"),
    ("POST", "/api/mcp/oauth/exchange/s1"), ("GET", "/api/mcp/oauth/callback"),
    # The same routes spelled so that only the server sees them.
    ("POST", "/x/../api/shell/exec"), ("POST", "/api/x/../shell/exec"), ("POST", "/./api/shell/exec"),
    ("POST", "/api/%73hell/exec"), ("POST", "/%61pi/shell/exec"), ("POST", "/api%2fshell/exec"),
    ("POST", "/api/%2e%2e/api/shell/exec"), ("POST", "/api/%2573hell/exec"),
    ("POST", "/%2525252561pi/shell/exec"), ("GET", "/api/%25252565xport"),
    ("POST", "//api/shell/exec"), ("POST", "/api//shell/exec"), ("POST", "/API/Shell/exec"),
    ("POST", "/api\\shell/exec"), ("POST", "/api/shell%0a/exec"), ("POST", "/api/shell#/exec"),
    ("POST", " /api/shell/exec"),
    # Cerberus's own: the sandbox switch, host programs, approvals, agent limits.
    ("POST", "/api/desktop/settings"), ("POST", "/api/cerberus/desktop/command"),
    ("POST", "/api/cerberus/desktop/launcher-apps"), ("POST", "/api/gateway/cron/jobs"),
    ("PATCH", "/api/gateway/approve/r1"), ("DELETE", "/api/gateway/approve/r1"),
    ("PATCH", "/api/agents/a1/thread/approve/r1"), ("PATCH", "/api/agents/approve/r1"),
    ("POST", "/api/agents"), ("PATCH", "/api/agents/a1"), ("DELETE", "/api/agents/a1/"),
    ("POST", "/api/companion/pair"), ("GET", "/api/companion/pair"),
    ("GET", "/api/cerberus/storage/export"), ("POST", "/api/cerberus/ce/wipe-personal-data"),
    ("POST", "/api/copilot/device/start"), ("POST", "/api/cookbook/ssh-key"),
]


@pytest.mark.parametrize("method,path", BLOCKED)
def test_blocked_routes_never_leave(sent, method, path):
    result = _call(method, path, body={"command": "id"})
    assert sent.calls == []
    assert result["exit_code"] == 1 and result["error"]


@pytest.mark.parametrize("method,path", [
    ("GET", "/api/mcp/servers"), ("GET", "/api/mcp/tools"), ("GET", "/api/tools"),
    ("GET", "/api/cookbook/gpus"), ("GET", "/api/exports-of-mine"), ("GET", "/api/usersettings"),
    ("GET", "/api/agents"), ("GET", "/api/agents/a1/thread"), ("POST", "/api/agents/a1/thread/send"),
    ("GET", "/api/desktop/settings"), ("POST", "/api/session/s1/truncate"), ("DELETE", "/api/gallery/i1"),
])
def test_ordinary_routes_still_work(sent, method, path):
    assert _call(method, path)["exit_code"] == 0
    assert [(m, u.split(":7000")[-1]) for m, u, _ in sent.calls] == [(method, path)]


def test_query_in_the_path_is_kept_as_parameters(sent):
    assert _call("GET", "/api/gallery/library?limit=5&q=a%20b", query={"sort": "new"})["exit_code"] == 0
    assert sent.calls[0][1].endswith("/api/gallery/library")
    assert sent.calls[0][2] == {"limit": "5", "q": "a b", "sort": "new"}


def test_literal_percent_and_space_survive(sent):
    assert _call("GET", "/api/gallery/100%25%20done")["exit_code"] == 0
    assert sent.calls[0][1].endswith("/api/gallery/100% done")


def test_checked_path_is_the_routed_path():
    """End to end against a real router: nothing outside the blocklist's view
    may reach the shell route."""
    from starlette.applications import Starlette
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route
    from starlette.testclient import TestClient

    from src.tool_implementations import _app_api_blocked, _canonical_app_api_path

    app = Starlette(routes=[Route("/api/shell/exec", lambda r: PlainTextResponse("ran"), methods=["POST"])])
    client = TestClient(app)
    for method, path in BLOCKED:
        checked = _canonical_app_api_path(path.partition("?")[0])
        if checked is None or _app_api_blocked(method.upper(), checked):
            continue
        assert client.request(method.upper(), checked).status_code != 200, path


def test_discovery_hides_what_calling_refuses(sent):
    sent.client.openapi = {
        path: {"get": {"summary": "g"}, "post": {"summary": "p"}, "patch": {"summary": "x"}}
        for path in ("/api/vault/config", "/api/export", "/api/mcp/servers", "/api/agents/{agent_id}",
                     "/api/agents/{agent_id}/thread/approve/{request_id}", "/api/desktop/settings",
                     "/api/cookbook/gpus")
    }
    rows = asyncio.run(do_app_api('{"action": "endpoints"}', owner="root"))["endpoints"]
    assert {(r["method"], r["path"]) for r in rows} == {
        ("GET", "/api/mcp/servers"), ("GET", "/api/agents/{agent_id}"), ("GET", "/api/desktop/settings"),
        ("GET", "/api/agents/{agent_id}/thread/approve/{request_id}"),
        ("GET", "/api/cookbook/gpus"), ("POST", "/api/cookbook/gpus"), ("PATCH", "/api/cookbook/gpus"),
    }


# ── the routes refuse the agent's token themselves ──

def _endpoints():
    from routes.cerberus_agent_routes import setup_cerberus_agent_routes
    from routes.cerberus_agent_thread_routes import (
        setup_agent_thread_routes,
        setup_gateway_approval_routes,
    )
    from routes.desktop_settings_routes import setup_desktop_settings_routes

    found = {}
    for setup in (setup_cerberus_agent_routes, setup_agent_thread_routes,
                  setup_gateway_approval_routes, setup_desktop_settings_routes):
        for route in setup().routes:
            found[route.name] = route.endpoint
    return found


@pytest.mark.parametrize("name", [
    "create_agent", "patch_agent", "delete_agent", "approve_tool", "reject_tool",
    "approve_gateway_tool", "reject_gateway_tool", "update_settings",
])
def test_control_routes_refuse_the_agent_bridge(monkeypatch, name):
    import inspect

    from fastapi import HTTPException
    from starlette.requests import Request

    from core.middleware import INTERNAL_TOOL_HEADER, INTERNAL_TOOL_TOKEN

    monkeypatch.setenv("AUTH_ENABLED", "false")
    request = Request({
        "type": "http", "method": "POST", "path": "/", "state": {"current_user": "root"},
        "headers": [(INTERNAL_TOOL_HEADER.lower().encode(), INTERNAL_TOOL_TOKEN.encode())],
        "app": SimpleNamespace(state=SimpleNamespace(auth_manager=None)), "client": ("127.0.0.1", 1),
    })
    endpoint = _endpoints()[name]
    kwargs = {p: (request if p == "request" else "x") for p in inspect.signature(endpoint).parameters}
    with pytest.raises(HTTPException) as exc:
        out = endpoint(**kwargs)
        if inspect.isawaitable(out):
            asyncio.run(out)
    assert exc.value.status_code == 403
