"""Interactive MCP panels, against a real server over stdio."""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import routes.mcp_panel_routes as panel_routes
from core.middleware import INTERNAL_TOOL_HEADER, SecurityHeadersMiddleware
from src import mcp_panels, tool_execution
from src.builtin_mcp import _BUILTIN_SERVERS
from src.mcp_manager import McpManager

ROOT = Path(__file__).resolve().parents[1]
SERVER = str(ROOT / "tests/helpers/panel_server.py")


@pytest.fixture(autouse=True)
def panel_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_panels, "PANEL_DIR", tmp_path / "panels")
    return tmp_path / "panels"


def with_demo(use):
    async def run():
        manager = McpManager()
        assert await manager.connect_server(
            "demo", "Demo", "stdio", command=sys.executable, args=[SERVER])
        try:
            return await use(manager)
        finally:
            await manager.disconnect_all()
    return asyncio.run(run())


# ── The server's side ────────────────────────────────────────────────────────

def test_a_tool_with_a_panel_brings_its_page():
    result = with_demo(lambda m: m.call_tool("mcp__demo__show_board", {"team": "red"}))
    assert result["stdout"] == 'show_board {"team": "red"}'
    assert "_raw" not in result
    panel = result["panel"]
    assert panel["html"].startswith("<!doctype html>")
    assert panel["arguments"] == {"team": "red"}
    assert panel["border"] is False  # from the resource list, as the page itself says nothing
    assert panel["result"]["_meta"] == {"note": "for the panel"}
    # The server saw that Cerberus can show panels.
    assert panel["result"]["structuredContent"]["client"]["extensions"] == {
        "io.modelcontextprotocol/ui": {"mimeTypes": ["text/html;profile=mcp-app"]}}


def test_a_panel_that_does_not_load_leaves_the_text_result():
    result = with_demo(lambda m: m.call_tool("mcp__demo__show_broken", {}))
    assert result == {"stdout": "show_broken {}", "stderr": "", "exit_code": 0}


def test_ordinary_tools_are_unchanged():
    result = with_demo(lambda m: m.call_tool("mcp__demo__list_plain", {}))
    assert result == {"stdout": "list_plain {}", "stderr": "", "exit_code": 0}


def test_tools_kept_for_the_panel_are_hidden_from_the_model():
    async def use(m):
        listed = {t["name"] for t in m.get_all_tools()}
        schemas = {s["function"]["name"] for s in m.get_all_openai_schemas()}
        return listed, schemas, m.get_tool_descriptions_for_prompt(), \
            await m.call_tool("mcp__demo__move_card", {})
    listed, schemas, prompt, refused = with_demo(use)
    assert listed == {"show_board", "show_broken", "list_plain", "get_secret"}
    assert not any("card" in name for name in schemas)
    assert "move_card" not in prompt
    assert refused["exit_code"] == 1 and "panel" in refused["error"]


@pytest.mark.parametrize("server_id", sorted(_BUILTIN_SERVERS))
def test_the_built_in_servers_still_connect_and_list_their_tools(server_id, tmp_path):
    async def run():
        script, name = _BUILTIN_SERVERS[server_id]
        manager = McpManager()
        ok = await manager.connect_server(
            server_id, name, "stdio", command=sys.executable, args=[str(ROOT / script)],
            env={"PYTHONPATH": str(ROOT), "CERBERUS_DATA_DIR": str(tmp_path)})
        tools = [t["name"] for t in manager.get_all_tools()]
        # An unknown name still reaches the server and comes back as text.
        reply = await manager.call_tool(f"mcp__{server_id}__no_such_tool", {})
        status = manager.get_server_status(server_id)
        await manager.disconnect_all()
        return ok, tools, reply, status
    ok, tools, reply, status = asyncio.run(run())
    assert ok, status
    assert tools
    assert "no_such_tool" in json.dumps(reply)


# ── In a chat ────────────────────────────────────────────────────────────────

def test_a_chat_gets_an_id_and_the_model_never_sees_the_page(monkeypatch):
    panel = {"html": "<b>page</b>", "tool": {"name": "show"}, "server_name": "Demo"}

    class Manager:
        async def call_tool(self, name, args):
            return {"stdout": "text", "stderr": "", "exit_code": 0, "panel": dict(panel)}

    monkeypatch.setattr(tool_execution, "get_mcp_manager", lambda: Manager())
    monkeypatch.setattr(tool_execution, "_owner_is_admin", lambda owner: True)
    block = SimpleNamespace(tool_type="mcp__demo__show", content="{}")
    desc, result = asyncio.run(tool_execution.execute_tool_block(block, owner="ana"))
    saved = mcp_panels.get(result["panel_id"], "ana")
    assert saved["html"] == "<b>page</b>" and saved["server_id"] == "demo"
    assert "panel" not in result
    text = tool_execution.format_tool_result(desc, result)
    assert "page" not in text and result["panel_id"] not in text


# ── Saved panels ─────────────────────────────────────────────────────────────

def test_panels_belong_to_their_owner_and_ids_cannot_leave_the_folder(panel_dir):
    panel_id = mcp_panels.save({"html": "x"}, owner="ana", server_id="demo")
    assert mcp_panels.get(panel_id, "ana")["html"] == "x"
    assert mcp_panels.get(panel_id, "bo") is None
    assert mcp_panels.get(panel_id, "") is None
    (panel_dir.parent / "secret.json").write_text('{"owner": "ana"}')
    assert mcp_panels.get("../secret", "ana") is None
    assert (panel_dir / f"{panel_id}.json").stat().st_mode & 0o077 == 0


def test_only_the_newest_panels_are_kept(panel_dir, monkeypatch):
    monkeypatch.setattr(mcp_panels, "MAX_SAVED", 3)
    for _ in range(5):
        mcp_panels.save({"html": "x"}, owner="", server_id="demo")
    assert len(list(panel_dir.iterdir())) == 3


# ── The policy ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("origin", [
    "http://example.com", "https://localhost", "https://192.168.1.1", "https://[::1]",
    "https://nas.local", "https://box.tail1234.ts.net", "https://*", "*", "https://com",
    "https://example.com/path", "https://a@example.com", "https://example.com; script-src *",
    "https://example.com 'self'", "https://cerberus.example.org", "https://*.example.org",
    "https://example.com:bad", "javascript:alert(1)", None, 7,
])
def test_origins_a_panel_may_not_list(origin):
    assert mcp_panels.allowed_origins([origin], "cerberus.example.org") == []


def test_listed_public_origins_get_through_and_nothing_else_does():
    csp = mcp_panels.build_csp({
        "resourceDomains": ["https://cdn.example.com", "http://192.168.1.1"],
        "connectDomains": ["wss://live.example.com:8443", "https://*.api.example.com"],
        "frameDomains": ["https://frames.example.com"],
    }, "127.0.0.1")
    rules = dict(part.split(" ", 1) for part in csp.split("; "))
    assert rules["script-src"] == "'unsafe-inline' blob: https://cdn.example.com"
    assert rules["connect-src"] == "wss://live.example.com:8443 https://*.api.example.com"
    assert rules["frame-src"] == rules["default-src"] == rules["form-action"] == "'none'"
    assert rules["sandbox"] == "allow-scripts allow-forms"
    assert "192.168" not in csp
    assert "self" not in csp.replace("frame-ancestors 'self'", "")
    assert "connect-src 'none'" in mcp_panels.build_csp({}, "127.0.0.1")


# ── The routes ───────────────────────────────────────────────────────────────

class Session:
    def __init__(self):
        self.calls = []

    async def call_tool(self, name, arguments):
        from mcp.types import CallToolResult, TextContent
        self.calls.append((name, arguments))
        return CallToolResult(content=[TextContent(type="text", text="done")])


@pytest.fixture
def web(monkeypatch):
    manager = McpManager()
    session = Session()
    manager._sessions["demo"] = session
    manager._tools["demo"] = [
        {"name": "get_card", "ui": {"uri": None, "visibility": ["app"]}},
        {"name": "move_card", "ui": None},
        {"name": "get_secret", "ui": {"uri": None, "visibility": ["model"]}},
        {"name": "get_off", "ui": None},
    ]
    monkeypatch.setattr("src.agent_loop._load_mcp_disabled_map", lambda: {"demo": {"get_off"}})
    monkeypatch.setattr(panel_routes, "require_user", lambda request: request.headers.get("x-user", "ana"))
    monkeypatch.setattr(panel_routes, "owner_is_admin_or_single_user", lambda owner: owner == "ana")
    app = FastAPI()
    app.add_middleware(SecurityHeadersMiddleware)
    app.include_router(panel_routes.setup_mcp_panel_routes(manager))
    saved = {"html": "<b>hi</b>", "csp": {}, "tool": {"name": "show"}, "arguments": {}, "result": {},
             "server_name": "Demo", "border": True}
    panel_id = mcp_panels.save(saved, owner="ana", server_id="demo")
    other = mcp_panels.save(saved, owner="bo", server_id="demo")
    return SimpleNamespace(client=TestClient(app), session=session, manager=manager,
                           url=f"/api/mcp-panels/{panel_id}", other=f"/api/mcp-panels/{other}")


def test_the_page_is_served_in_a_sandbox_of_its_own(web):
    res = web.client.get(web.url + "/view")
    assert res.text == "<b>hi</b>"
    csp = res.headers["content-security-policy"]
    assert "sandbox allow-scripts allow-forms" in csp and "allow-same-origin" not in csp
    assert "x-frame-options" not in res.headers
    assert res.headers["x-content-type-options"] == "nosniff"
    assert "camera=()" in res.headers["permissions-policy"]


def test_someone_elses_panel_is_not_there(web):
    for path in ("", "/view"):
        assert web.client.get(web.url + path, headers={"x-user": "bo"}).status_code == 404
    res = web.client.get(web.other + "/view")
    assert res.status_code == 404
    assert res.headers["x-frame-options"] == "DENY"


def test_a_reading_tool_runs_and_a_changing_one_waits_for_the_user(web):
    res = web.client.post(web.url + "/call", json={"name": "get_card", "arguments": {"id": 1}})
    assert res.json()["result"]["content"][0]["text"] == "done"
    res = web.client.post(web.url + "/call", json={"name": "move_card"})
    assert res.json() == {"needs_confirm": True}
    assert web.session.calls == [("get_card", {"id": 1})]
    web.client.post(web.url + "/call", json={"name": "move_card", "confirmed": True})
    assert web.session.calls[-1] == ("move_card", {})


@pytest.mark.parametrize("name,status", [("get_secret", 404), ("get_off", 403), ("rm", 404)])
def test_tools_a_panel_may_not_use(web, name, status):
    res = web.client.post(web.url + "/call", json={"name": name, "confirmed": True})
    assert res.status_code == status
    assert web.session.calls == []


def test_the_agent_cannot_press_run_for_the_user(web):
    res = web.client.post(web.url + "/call", json={"name": "move_card", "confirmed": True},
                          headers={INTERNAL_TOOL_HEADER: "token"})
    assert res.status_code == 403
    assert web.session.calls == []


def test_only_admins_reach_the_server_and_a_closed_server_says_so(web):
    res = web.client.post(web.other + "/call", json={"name": "get_card"}, headers={"x-user": "bo"})
    assert res.status_code == 403
    web.manager._sessions.clear()
    res = web.client.post(web.url + "/call", json={"name": "get_card"})
    assert res.status_code == 409 and "Demo isn't connected" in res.json()["detail"]
