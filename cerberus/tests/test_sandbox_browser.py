"""The agent's browser runs in the sandbox or not at all.

The sandbox itself is a stand-in here. scripts/check_sandbox_browser.py tests
the real network rules against a real OpenSandbox server.
"""

import asyncio
import ipaddress
import json
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

pytest.importorskip("opensandbox")

from src.agent_tools import sandbox_backend as backend  # noqa: E402
from src.agent_tools import sandbox_browser as sb  # noqa: E402

PNG = {"type": "image", "data": "iVBO", "mimeType": "image/png"}


class FakeSandbox:
    """Answers the bridge's files the way Playwright MCP would."""

    def __init__(self, reply=None):
        self.stored, self.messages, self.commands_run = {}, [], []
        self.killed = self.closed = self.renewed = 0
        self.reply = reply or (lambda m: {"content": [{"type": "text", "text": "ok"}]})
        self.files = SimpleNamespace(
            write_file=self._write, read_file=self._read, delete_files=self._delete)
        self.commands = SimpleNamespace(run=self._run)

    async def _write(self, path, data, **_):
        self.stored[path] = data

    async def _read(self, path, **_):
        return self.stored[path]

    async def _delete(self, paths):
        for p in paths:
            del self.stored[p]

    async def _run(self, command, opts=None, **_):
        self.commands_run.append(command)
        if opts is not None and opts.background:
            return
        _, _, src, dst = command.split()
        request = json.loads(self.stored[src])
        message = request["message"]
        self.messages.append(message)
        if message["method"] == "initialize":
            out = {"status": 200, "session": "S1", "reply": {"id": message["id"], "result": {}}}
        elif "id" not in message:
            out = {"status": 202, "session": None}
        else:
            assert request["session"] == "S1"
            out = {"status": 200, "reply": {"id": message["id"], "result": self.reply(message)}}
        self.stored[dst] = json.dumps(out)

    async def kill(self):
        self.killed += 1

    async def close(self):
        self.closed += 1

    async def renew(self, _):
        self.renewed += 1


@pytest.fixture
def chats(monkeypatch):
    """call_browser_tool with stand-in sandboxes. Returns the ones it made."""
    made = []

    async def create(env=None):
        made.append(FakeSandbox())
        return made[-1]

    monkeypatch.setattr(sb, "_create", create)
    sb._open.clear()
    yield made
    sb._open.clear()


# ── Network rules ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("address", [
    "192.168.1.1", "10.0.0.5", "172.17.0.1", "172.31.255.1", "127.0.0.1",
    "100.100.1.1", "169.254.169.254", "0.250.250.254", "224.0.0.251",
    "fd00::1", "fe80::1", "::1", "64:ff9b::c0a8:101", "2002:c0a8:101::1",
])
def test_private_addresses_are_denied(address):
    ip = ipaddress.ip_address(address)
    nets = [ipaddress.ip_network(n) for n in sb.BLOCKED_NETWORKS]
    assert any(ip in n for n in nets if n.version == ip.version)


@pytest.mark.parametrize("address", ["1.1.1.1", "93.184.215.14", "2606:4700::1111"])
def test_public_addresses_are_not(address):
    ip = ipaddress.ip_address(address)
    nets = [ipaddress.ip_network(n) for n in sb.BLOCKED_NETWORKS]
    assert not any(ip in n for n in nets if n.version == ip.version)


def test_policy_has_no_allow_rules():
    policy = sb.browser_network_policy()
    assert policy.default_action == "allow"
    assert {r.target for r in policy.egress} == set(sb.BLOCKED_NETWORKS)
    assert {r.action for r in policy.egress} == {"deny"}


def _sidecar(monkeypatch, status):
    import opensandbox.api.egress.api.policy.get_policy as api

    async def fake(client):
        if isinstance(status, Exception):
            raise status
        return SimpleNamespace(to_dict=lambda: status)
    monkeypatch.setattr(api, "asyncio", fake)
    return SimpleNamespace(_egress_service=SimpleNamespace(_client=None))


def _status(mode="dns+nft", nets=sb.BLOCKED_NETWORKS, extra=()):
    rules = [{"action": "deny", "target": n} for n in nets] + list(extra)
    return {"enforcementMode": mode, "policy": {"defaultAction": "allow", "egress": rules}}


async def test_confirmed_rules_are_accepted(monkeypatch):
    await sb.verify_network_rules(_sidecar(monkeypatch, _status()))


@pytest.mark.parametrize("status", [
    _status(mode="dns"),
    _status(mode=None),
    _status(nets=sb.BLOCKED_NETWORKS[1:]),
    _status(extra=[{"action": "allow", "target": "192.168.1.1"}]),
    {},
    RuntimeError("unreachable"),
])
async def test_unconfirmed_rules_refuse_the_sandbox(monkeypatch, status):
    with pytest.raises(sb.SandboxUnavailableError):
        await sb.verify_network_rules(_sidecar(monkeypatch, status))


async def test_a_sandbox_that_fails_the_check_is_deleted(monkeypatch):
    fake = FakeSandbox()
    seen = {}

    async def create(**kwargs):
        seen.update(kwargs)
        return fake

    async def refuse(_):
        raise sb.SandboxUnavailableError("no")

    monkeypatch.setattr(backend, "create_sandbox", create)
    monkeypatch.setattr(sb, "verify_network_rules", refuse)
    with pytest.raises(sb.SandboxUnavailableError):
        await sb._create()
    assert fake.killed and fake.closed
    assert "credential_proxy" not in seen and not seen["env"]


async def test_no_policy_means_no_sandbox():
    with pytest.raises(sb.SandboxUnavailableError):
        await backend.create_sandbox(image="x", policy=None)


# ── Never on the host ───────────────────────────────────────────────────────

async def test_sandbox_off_means_no_browser(monkeypatch):
    monkeypatch.setenv("CERBERUS_SANDBOX_ENABLED", "false")
    started = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: started.append(a))
    result = await sb.call_browser_tool("k", "browser_navigate", {"url": "https://example.com"})
    assert result["exit_code"] == 1 and "turned off" in result["error"]
    assert not started and not sb._open


def test_startup_registers_no_browser_process(monkeypatch):
    from src import builtin_mcp
    from src.mcp_manager import McpManager
    commands = []

    async def connect(self, **kwargs):
        commands.append([kwargs["command"], *kwargs["args"]])
        return True

    monkeypatch.setattr(McpManager, "connect_server", connect)
    monkeypatch.setattr(builtin_mcp, "MCP_DISABLED", False)
    manager = McpManager()

    async def go():
        await builtin_mcp.register_builtin_servers(manager)
        await asyncio.sleep(0)
    asyncio.run(go())
    assert commands and not any("playwright" in part or "npx" in part for c in commands for part in c)
    names = {t["qualified_name"] for t in manager.get_all_tools()}
    assert {"mcp__builtin_browser__browser_navigate", "mcp__builtin_browser__browser_snapshot"} <= names
    assert not any("run_code" in n for n in names)


def test_tools_are_not_offered_when_the_sandbox_is_off(monkeypatch):
    from src.mcp_manager import McpManager
    monkeypatch.setenv("CERBERUS_SANDBOX_ENABLED", "false")
    manager = McpManager()
    manager.register_sandbox_browser()
    assert manager.get_all_tools() == []
    assert manager.get_server_status("builtin_browser")["status"] == "error"


# ── Calls ───────────────────────────────────────────────────────────────────

async def test_call_starts_the_server_once_and_formats_results():
    fake = FakeSandbox(lambda m: {"content": [{"type": "text", "text": "page"}, PNG]})
    browser = sb.SandboxBrowser(fake)
    args = {"url": "https://example.com/?q='$(id)`"}
    first = await browser.call("browser_navigate", args)
    await browser.call("browser_snapshot")
    assert first["stdout"] == "page\n[Screenshot captured (image/png)]"
    assert first["images"] == [{"data": "iVBO", "mimeType": "image/png"}]
    assert first["exit_code"] == 0
    assert sum("cli.js" in c for c in fake.commands_run) == 1
    assert "--host 127.0.0.1" in next(c for c in fake.commands_run if "cli.js" in c)
    assert fake.messages[2]["params"] == {"name": "browser_navigate", "arguments": args}
    assert not any("$(id)" in c for c in fake.commands_run)  # never on a command line
    assert list(fake.stored) == [sb._BRIDGE_PATH]


LINKED = ("### Ran Playwright code\nawait page.goto('https://example.com');\n### Page\n"
          "- Page Title: Example\n### Snapshot r2\n- [Snapshot](page-2026.yml)\n"
          "### Snapshot changes since r1\n- old")
PAGE = "### Page\n- Page Title: Example\n### Snapshot r3\n```yaml\n- heading \"Hi\" [ref=e1]\n```"


def _playwright(snapshot):
    def reply(message):
        if message["params"]["name"] == "browser_snapshot":
            return snapshot
        return {"content": [{"type": "text", "text": LINKED}]}
    return FakeSandbox(reply)


async def test_actions_return_the_page_instead_of_a_link_to_it():
    fake = _playwright({"content": [{"type": "text", "text": PAGE}]})
    result = await sb.SandboxBrowser(fake).call("browser_navigate", {"url": "https://example.com"})
    assert result["exit_code"] == 0
    assert "page.goto" in result["stdout"]
    assert result["stdout"].endswith('### Snapshot r3\n```yaml\n- heading "Hi" [ref=e1]\n```')
    assert "page-2026.yml" not in result["stdout"]
    assert result["stdout"].count("Page Title") == 1


async def test_an_action_still_succeeds_when_the_page_cannot_be_read():
    fake = _playwright({"isError": True, "content": [{"type": "text", "text": "a dialog is open"}]})
    result = await sb.SandboxBrowser(fake).call("browser_click", {"ref": "e1"})
    assert (result["exit_code"], result["stdout"]) == (0, LINKED)


def test_page_text_is_marked_as_untrusted_in_chats():
    from src.injection_guard import is_outside_source
    for tool in sb.tool_definitions():
        assert is_outside_source(sb.TOOL_PREFIX + tool["name"]), tool["name"]


async def test_tool_errors_and_unknown_tools():
    browser = sb.SandboxBrowser(FakeSandbox(
        lambda m: {"isError": True, "content": [{"type": "text", "text": "no such button"}]}))
    result = await browser.call("browser_click", {})
    assert result["exit_code"] == 1 and result["stderr"] == "no such button"
    for name in ("browser_run_code_unsafe", "rm"):
        assert (await browser.call(name))["exit_code"] == 1


async def test_each_chat_has_its_own_browser(chats):
    for key in ("a", "b", "a"):
        await sb.call_browser_tool(key, "browser_navigate", {"url": "https://example.com"})
    assert len(chats) == 2
    assert chats[0].renewed == 1
    await sb.call_browser_tool("a", "browser_close")
    assert chats[0].killed == 1 and chats[1].killed == 0


def test_keys_keep_owners_apart():
    assert sb.browser_key("s", "ann") != sb.browser_key("s", "bob")
    assert sb.browser_key(None, "ann") != sb.browser_key(None, "bob")


async def test_a_failure_deletes_the_sandbox_and_the_next_call_starts_fresh(chats):
    await sb.call_browser_tool("a", "browser_snapshot")

    async def dead(_):
        raise RuntimeError("gone")
    chats[0].renew = dead
    result = await sb.call_browser_tool("a", "browser_snapshot")
    assert result["exit_code"] == 1 and "only runs in the sandbox" in result["error"]
    assert chats[0].killed == 1
    assert (await sb.call_browser_tool("a", "browser_snapshot"))["exit_code"] == 0
    assert len(chats) == 2


async def test_simultaneous_calls_share_one_browser(chats):
    await asyncio.gather(*(sb.call_browser_tool("a", "browser_snapshot") for _ in range(5)))
    assert len(chats) == 1


async def test_the_cap_closes_the_longest_idle_browser(chats, monkeypatch):
    monkeypatch.setattr(sb, "MAX_BROWSERS", 2)
    for key in ("a", "b", "c"):
        await sb.call_browser_tool(key, "browser_snapshot")
    assert set(sb._open) == {"b", "c"}
    assert chats[0].killed == 1
    await sb.close_all_browsers()
    assert all(c.killed for c in chats) and not sb._open


@pytest.mark.parametrize("url", [
    "http://192.168.1.1/admin", "http://localhost:7000", "10.0.0.1", "http://[::1]/",
    "http://169.254.169.254/latest", "http://nas.local", "http://host.docker.internal",
])
async def test_private_urls_get_a_quick_answer(chats, url):
    result = await sb.call_browser_tool("a", "browser_navigate", {"url": url})
    assert "private address" in result["error"]
    assert chats == []


async def test_dispatch_uses_the_chats_sandbox_and_honours_the_switch(monkeypatch):
    from src.tool_execution import execute_tool_block
    from src.agent_tools import ToolBlock
    calls = []

    async def fake(key, tool, args):
        calls.append((key, tool, args))
        return {"stdout": "x", "stderr": "", "exit_code": 0}

    monkeypatch.setattr(sb, "call_browser_tool", fake)
    monkeypatch.setattr("src.tool_execution.owner_is_admin_or_single_user", lambda o: True, raising=False)
    block = ToolBlock("mcp__builtin_browser__browser_navigate", '{"url": "https://example.com"}')
    _, result = await execute_tool_block(block, session_id="s1", owner=None)
    assert result["exit_code"] == 0
    assert calls == [("/s1", "browser_navigate", {"url": "https://example.com"})]
    _, result = await execute_tool_block(
        block, session_id="s1", owner=None, disabled_tools={"builtin_browser"})
    assert result["exit_code"] == 1 and len(calls) == 1


# ── The script that runs inside the sandbox ─────────────────────────────────

@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
@pytest.mark.parametrize("sse", [True, False])
def test_bridge_script_speaks_streamable_http(tmp_path, sse):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            message = json.loads(self.rfile.read(int(self.headers["content-length"])))
            seen.append((self.headers.get("mcp-session-id"), message))
            body = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": {"n": "é\n"}})
            if sse:
                body = f"event: message\ndata: {json.dumps({'method': 'ping'})}\n\nevent: message\ndata: {body}\n\n"
            self.send_response(200)
            self.send_header("mcp-session-id", "abc")
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        script = tmp_path / "bridge.mjs"
        script.write_text(sb._BRIDGE.replace(str(sb._PORT), str(server.server_port)))
        src, dst = tmp_path / "in", tmp_path / "out"
        src.write_text(json.dumps({"session": "abc", "message": {"id": 7, "method": "x"}}))
        subprocess.run(["node", str(script), str(src), str(dst)], check=True, timeout=20)
        out = json.loads(dst.read_text())
    finally:
        server.shutdown()
    assert out == {"status": 200, "session": "abc", "reply": {"jsonrpc": "2.0", "id": 7, "result": {"n": "é\n"}}}
    assert seen == [("abc", {"id": 7, "method": "x"})]
