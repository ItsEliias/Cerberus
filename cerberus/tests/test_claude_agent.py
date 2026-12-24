"""Claude subscription agent mode: who may use it, how Claude Code is started,
and that every way out deletes the sandbox.

Claude Code and the sandbox are fakes here. tests/test_agent_sandbox_live.py runs
the real ones.
"""

import asyncio
import base64
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import routes.claude_agent_routes as routes
import src.claude_agent as ca
from core.middleware import INTERNAL_TOOL_HEADER
from mcp_servers import agent_sandbox_server
from src.agent_tools import agent_sandbox, sandbox_check
from src.agent_tools.sandbox_backend import SandboxUnavailableError
from src.claude_subscription import CLAUDE_SUBSCRIPTION_SENTINEL_URL as SENTINEL
from src.prompt_security import untrusted_context_message

OWNER = "eliias"


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    monkeypatch.setattr(ca, "CLAUDE_AGENT_FILE", str(tmp_path / "claude_agent.json"))
    monkeypatch.setattr(ca, "_current", None)
    monkeypatch.setattr(ca, "_running_chat", None)
    monkeypatch.setattr(ca, "_idle_task", None)
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda user: user in (OWNER, ""))


# ── Who may use it ───────────────────────────────────────────────────────────

def _request(user=OWNER, token=False, headers=None, host="10.0.0.5"):
    return SimpleNamespace(
        state=SimpleNamespace(current_user=user, api_token=token),
        headers=headers or {}, client=SimpleNamespace(host=host),
    )


def _chat(**kwargs):
    return SimpleNamespace(**{"endpoint_url": SENTINEL, "is_gateway": False, **kwargs})


def test_off_by_default():
    assert ca.load_config()["enabled"] is False
    assert ca.allowed_for(_request(), _chat()) is False


def test_on_for_the_owner_only():
    ca.save_config(enabled=True, owner=OWNER)
    assert ca.allowed_for(_request(), _chat()) is True
    assert ca.allowed_for(_request(user="someone-else"), _chat()) is False


def test_an_owner_who_is_no_longer_admin_loses_it():
    ca.save_config(enabled=True, owner="was-admin")
    assert ca.allowed_for(_request(user="was-admin"), _chat()) is False


@pytest.mark.parametrize("request_,chat,compare", [
    (_request(), _chat(is_gateway=True), False),               # Discord, Telegram, Slack
    (_request(token=True), _chat(), False),                    # API token, as the gateway uses
    (_request(user="internal-tool"), _chat(), False),          # another agent's loopback call
    (_request(headers={INTERNAL_TOOL_HEADER: "x"}), _chat(), False),
    (_request(), _chat(endpoint_url="https://api.openai.com/v1"), False),
    (_request(), _chat(), True),                               # compare panes run side by side
])
def test_refused_even_with_the_owners_name(request_, chat, compare):
    ca.save_config(enabled=True, owner=OWNER)
    assert ca.allowed_for(request_, chat, compare_mode=compare) is False


def test_without_accounts_only_this_computer_counts():
    ca.save_config(enabled=True, owner="")
    assert ca.allowed_for(_request(user=None, host="127.0.0.1"), _chat()) is True
    assert ca.allowed_for(_request(user=None, host="192.168.1.20"), _chat()) is False
    proxied = _request(user=None, host="127.0.0.1", headers={"x-forwarded-for": "8.8.8.8"})
    assert ca.allowed_for(proxied, _chat()) is False


@pytest.mark.parametrize("content", ["{", "[]", '{"enabled": true}', '{"enabled": "yes", "owner": "eliias"}'])
def test_a_damaged_config_counts_as_off(content):
    with open(ca.CLAUDE_AGENT_FILE, "w") as f:
        f.write(content)
    assert ca.load_config()["enabled"] is False


def test_only_the_chat_route_can_start_it():
    """Scheduled jobs, swarms and the gateway have no path to this module."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    users = set()
    for folder in ("src", "routes", "gateway", "services", "core"):
        for base, _, files in os.walk(os.path.join(root, folder)):
            for name in files:
                if name.endswith(".py"):
                    path = os.path.join(base, name)
                    with open(path, encoding="utf-8") as f:
                        if "stream_task(" in f.read():
                            users.add(os.path.relpath(path, root).replace(os.sep, "/"))
    assert users == {"src/claude_agent.py", "routes/chat_routes.py"}


def test_other_agents_never_get_the_tool_server():
    from src import builtin_mcp
    assert not any("agent_sandbox" in script for script, _ in builtin_mcp._BUILTIN_SERVERS.values())
    from src.tool_implementations import _APP_API_BLOCKLIST_PREFIXES
    assert "/api/claude-agent" in _APP_API_BLOCKLIST_PREFIXES


@pytest.mark.parametrize("path", ["/api/claude-agent", "/api/claude-agent/check", "/api/claude-subscription/status"])
def test_api_tokens_cannot_reach_it(path):
    from src.api_token_policy import api_token_denial
    assert api_token_denial(path, ["chat", "cookbook:write"])


@pytest.mark.parametrize("method,path", [
    ("get", "/status"), ("post", "/provision"), ("delete", "/remove"),
])
def test_only_an_admin_can_add_the_owners_claude_login(method, path):
    from routes.claude_subscription_routes import setup_claude_subscription_routes
    app = FastAPI()
    app.state.auth_manager = SimpleNamespace(is_configured=True, is_admin=lambda user: False)

    @app.middleware("http")
    async def who(request, call_next):
        request.state.current_user = "a-guest"
        return await call_next(request)

    app.include_router(setup_claude_subscription_routes())
    assert getattr(TestClient(app), method)(f"/api/claude-subscription{path}").status_code == 403


def test_agents_cannot_read_claudes_login_file():
    from src.tool_execution import _is_sensitive_path
    assert _is_sensitive_path("/Users/me/.claude/.credentials.json")


# ── The switch ───────────────────────────────────────────────────────────────

def _client(monkeypatch, user=OWNER, token=False):
    app = FastAPI()

    @app.middleware("http")
    async def who(request, call_next):
        request.state.current_user = user
        request.state.api_token = token
        return await call_next(request)

    monkeypatch.setattr(routes, "require_admin", lambda request: None)
    monkeypatch.setattr(ca, "preflight", lambda: {"ok": True, "binary": "claude", "version": "2.1.354"})
    app.include_router(routes.setup_claude_agent_routes())
    return TestClient(app)


def test_turning_it_on_binds_it_to_the_caller(monkeypatch):
    client = _client(monkeypatch)
    assert client.get("/api/claude-agent").json()["enabled"] is False
    reply = client.put("/api/claude-agent", json={"enabled": True, "minutes": 500})
    assert reply.status_code == 200
    assert reply.json()["enabled"] is True
    assert ca.load_config() == {"enabled": True, "owner": OWNER, "minutes": ca.MAX_MINUTES}
    if os.name != "nt":
        assert stat.S_IMODE(os.stat(ca.CLAUDE_AGENT_FILE).st_mode) == 0o600


def test_another_admin_cannot_take_it_over(monkeypatch):
    ca.save_config(enabled=True, owner=OWNER)
    monkeypatch.setattr(routes, "owner_account_gone", lambda owner: False)
    client = _client(monkeypatch, user="second-admin")
    assert client.get("/api/claude-agent").json()["other_owner"] is True
    assert client.put("/api/claude-agent", json={"enabled": True}).status_code == 409
    assert ca.load_config()["owner"] == OWNER

    # Unless that account is gone, or nobody could ever change it again.
    monkeypatch.setattr(routes, "owner_account_gone", lambda owner: owner == OWNER)
    assert client.put("/api/claude-agent", json={"enabled": True}).status_code == 200
    assert ca.load_config()["owner"] == "second-admin"


@pytest.mark.parametrize("user,token", [("internal-tool", False), (OWNER, True)])
def test_agents_and_tokens_cannot_switch_it_on(monkeypatch, user, token):
    client = _client(monkeypatch, user=user, token=token)
    assert client.put("/api/claude-agent", json={"enabled": True}).status_code == 403
    assert client.post("/api/claude-agent/check").status_code == 403
    assert ca.load_config()["enabled"] is False


# ── Starting Claude Code ─────────────────────────────────────────────────────

def test_child_env_holds_no_keys(monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "OPENAI_API_KEY",
                 "SANDBOX_API_KEY", "CERBERUS_ADMIN_PASSWORD", "CLAUDE_CODE_USE_BEDROCK"):
        monkeypatch.setenv(name, "secret")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/somewhere")
    env = ca.child_env()
    assert "secret" not in env.values()
    assert env["CLAUDE_CONFIG_DIR"] == "/somewhere"
    assert env["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"


def test_command_turns_everything_else_off():
    cmd = ca.build_command("claude", "/tmp/mcp.json", "opus")

    def after(flag):
        return cmd[cmd.index(flag) + 1]

    assert after("--tools") == ""
    assert after("--setting-sources") == ""
    assert after("--permission-mode") == "dontAsk"
    assert after("--permission-prompts") == "none"
    assert after("--mcp-config") == "/tmp/mcp.json"
    assert after("--allowedTools").split(",") == list(ca.ALLOWED_TOOLS)
    assert after("--model") == "opus"
    assert {"--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence"} <= set(cmd)
    assert not any("dangerously" in part for part in cmd)


def test_server_key_is_in_a_private_file_and_not_on_the_command_line(monkeypatch, tmp_path):
    # The key this install's sandbox server made for itself.
    (tmp_path / "sandbox_api_key").write_text("the-server-key")
    monkeypatch.setattr(ca.sandbox_backend, "SANDBOX_API_KEY", "")
    monkeypatch.setattr(ca.sandbox_backend, "SANDBOX_API_KEY_FILE", str(tmp_path / "sandbox_api_key"))
    path = ca.write_mcp_config(str(tmp_path), "sbx-1")
    server = json.load(open(path))["mcpServers"]["sandbox"]
    assert server["env"]["CERBERUS_AGENT_SANDBOX_ID"] == "sbx-1"
    assert server["env"]["SANDBOX_API_KEY"] == "the-server-key"
    assert os.path.exists(server["args"][0])
    assert "the-server-key" not in " ".join(ca.build_command("claude", path, None))
    if os.name != "nt":
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


@pytest.mark.parametrize("version,ok", [((2, 1, 353), False), ((), False), ((2, 1, 354), True), ((2, 2, 0), True)])
def test_preflight_needs_a_tested_claude(monkeypatch, version, ok):
    monkeypatch.setattr(ca.claude_subscription, "preflight_check", lambda: {"ok": True, "binary": "claude"})
    monkeypatch.setattr(ca, "_claude_version", lambda _: version)
    assert ca.preflight()["ok"] is ok


_INIT = {"tools": list(ca.ALLOWED_TOOLS), "apiKeySource": "none"}


@pytest.mark.parametrize("change,words", [
    ({"tools": [*ca.ALLOWED_TOOLS, "Bash"]}, "outside the sandbox"),
    ({"tools": [*ca.ALLOWED_TOOLS, "mcp__gmail__send"]}, "outside the sandbox"),
    ({"tools": []}, "didn't load"),
    ({"apiKeySource": "ANTHROPIC_API_KEY"}, "API key"),
])
def test_startup_report_is_checked(change, words):
    ca.check_init(_INIT)
    with pytest.raises(ca.ClaudeAgentError, match=words):
        ca.check_init({**_INIT, **change})


# ── What Claude is told ──────────────────────────────────────────────────────

def test_first_prompt_leaves_out_what_cerberus_added():
    history = [
        {"role": "system", "content": "MEMORY: the owner's address"},
        {"role": "user", "content": "earlier question"},
        {"role": "assistant", "content": "earlier answer"},
    ]
    prompt = ca.first_prompt(history, "new question")
    assert "MEMORY" not in prompt
    assert "earlier answer" in prompt
    assert prompt.endswith("new question")
    assert ca.first_prompt([], "new question") == "new question"
    assert ca.first_prompt(history[:1], "new question") == "new question"


# ── Running a task ───────────────────────────────────────────────────────────

# Speaks enough of Claude Code's stream-json protocol for one test each.
_FAKE_CLAUDE = r'''
import json, sys, time
mode = sys.argv[1]
TOOLS = sys.argv[2].split(",")
def out(**e): print(json.dumps(e), flush=True)
def text(t): out(type="stream_event", event={"type": "content_block_delta", "delta": {"type": "text_delta", "text": t}})
def call(i, name, args): out(type="assistant", message={"content": [{"type": "tool_use", "id": i, "name": name, "input": args}]})
def reply(i, t, err=False): out(type="user", message={"content": [{"type": "tool_result", "tool_use_id": i, "is_error": err, "content": [{"type": "text", "text": t}]}]})
if mode == "dies": sys.stderr.write("something broke\n"); sys.exit(3)
n = 0
for line in sys.stdin:
    n += 1
    said = json.loads(line)["message"]["content"]
    if mode == "early": text("hello before init")
    out(type="system", subtype="init", tools=TOOLS + (["Bash"] if mode == "bash" else []), apiKeySource="none")
    if mode == "hangs": time.sleep(60)
    if mode == "overage": out(type="rate_limit_event", rate_limit_info={"isUsingOverage": True}); time.sleep(60)
    if mode == "limit": out(type="result", is_error=True, result="You've hit your limit"); continue
    text(f"turn {n}: ")
    call("a", TOOLS[0], {"command": "echo one"}); call("b", "mcp__sandbox__browser_navigate", {"url": "https://example.com"})
    reply("b", "page"); reply("a", "[exit code 1]\nno", True)
    text(said[-20:])
    out(type="result", is_error=False, result="x", usage={"input_tokens": 3, "output_tokens": 4})
'''


class _FakeSandbox:
    made = []

    def __init__(self):
        self.id, self.killed, self.extended = f"sbx-{len(self.made)}", 0, 0
        self.made.append(self)

    @classmethod
    async def create(cls, lifetime_s):
        return cls()

    async def extend(self, lifetime_s):
        self.extended += 1

    async def kill(self):
        self.killed += 1
        return True


@pytest.fixture
def agent(monkeypatch, tmp_path):
    """Run stream_task against the fake Claude in the given mode."""
    script = tmp_path / "fake_claude.py"
    script.write_text(_FAKE_CLAUDE)
    _FakeSandbox.made = []
    monkeypatch.setattr(ca, "AgentSandbox", _FakeSandbox)
    monkeypatch.setattr(ca, "preflight", lambda: {"ok": True, "binary": "claude"})
    state = SimpleNamespace(mode="works", sandboxes=_FakeSandbox.made)
    monkeypatch.setattr(ca, "build_command", lambda *_: [
        sys.executable, str(script), state.mode, ",".join(ca.ALLOWED_TOOLS)])

    async def run(message="hello", chat="chat-1", model=None):
        return [chunk async for chunk in ca.stream_task(chat, message, [], model)]

    state.run = run
    return state


def _payloads(chunks):
    return [json.loads(c.split("data: ", 1)[1]) for c in chunks if "[DONE]" not in c]


def _error(chunks):
    assert chunks[-1].startswith("event: error")
    return _payloads(chunks)[-1]["error"]


async def test_a_task_shows_its_work_in_order(agent):
    chunks = await agent.run()
    events = _payloads(chunks)
    assert chunks[-1] == "data: [DONE]\n\n"
    assert [(e["type"], e["tool"]) for e in events if e.get("type") in ("tool_start", "tool_output")] == [
        ("tool_start", "sandbox"), ("tool_output", "sandbox"),
        # Results came back in the other order; the chat has one running card.
        ("tool_start", "sandbox_run"), ("tool_output", "sandbox_run"),
        ("tool_start", "sandbox_browser_navigate"), ("tool_output", "sandbox_browser_navigate"),
    ]
    cards = {e["tool"]: e for e in events if e.get("type") == "tool_output"}
    assert cards["sandbox_run"]["exit_code"] == 1
    assert "".join(e.get("delta", "") for e in events) == "turn 1: hello"
    metrics = next(e["data"] for e in events if e.get("type") == "metrics")
    assert metrics["output_tokens"] == 4
    assert [e["tool"] for e in metrics["tool_events"]] == ["sandbox_run", "sandbox_browser_navigate"]
    await ca.shutdown()


def test_the_page_picture_is_shown_once():
    session = ca._Session("chat", None)
    assert session.take_screenshot() is None
    with tempfile.TemporaryDirectory() as folder:
        session.folder = folder
        path = os.path.join(folder, ca.SCREENSHOT_NAME)
        with open(path, "wb") as f:
            f.write(b"\xff\xd8\xffpicture")
        assert session.take_screenshot().startswith("data:image/jpeg;base64,")
        assert session.take_screenshot() is None
        with open(path, "wb") as f:
            f.write(b"<svg>")
        assert session.take_screenshot() is None


async def test_a_follow_up_keeps_the_sandbox_and_stop_deletes_it(agent):
    await agent.run("first")
    folder = ca._current.folder
    second = _payloads(await agent.run("second"))
    assert "turn 2: " in [e.get("delta") for e in second]
    assert len(agent.sandboxes) == 1 and agent.sandboxes[0].extended == 1
    assert await ca.stop("another-chat") is False
    assert agent.sandboxes[0].killed == 0
    assert await ca.stop("chat-1") is True
    assert agent.sandboxes[0].killed == 1
    assert not os.path.exists(folder)


async def test_another_chat_gets_a_fresh_sandbox(agent):
    await agent.run(chat="chat-1")
    await agent.run(chat="chat-2")
    assert [s.killed for s in agent.sandboxes] == [1, 0]
    await ca.shutdown()
    assert [s.killed for s in agent.sandboxes] == [1, 1]


async def test_an_idle_sandbox_is_deleted(agent, monkeypatch):
    monkeypatch.setattr(ca, "IDLE_SECONDS", 0.05)
    await agent.run()
    await asyncio.sleep(0.3)
    assert agent.sandboxes[0].killed == 1
    assert ca._current is None


@pytest.mark.parametrize("mode,words", [
    ("bash", "outside the sandbox"),
    ("early", "start-up report"),
    ("dies", "something broke"),
    ("overage", "paid extra usage"),
    ("limit", "hit your limit"),
])
async def test_every_failure_deletes_the_sandbox(agent, mode, words):
    agent.mode = mode
    assert words in _error(await agent.run())
    assert agent.sandboxes[0].killed == 1
    assert ca._current is None and ca.running_chat() is None


async def test_the_time_limit_ends_the_task(agent, monkeypatch):
    agent.mode = "hangs"
    monkeypatch.setattr(ca, "load_config", lambda: {"minutes": 1 / 60})
    assert "limit" in _error(await agent.run())
    assert agent.sandboxes[0].killed == 1


async def test_cancelling_deletes_the_sandbox_and_ends_claude(agent):
    """What the chat's Stop button does to the running stream."""
    agent.mode = "hangs"
    task = asyncio.create_task(agent.run())
    while ca._current is None or not ca._current.alive:
        await asyncio.sleep(0.01)
    proc = ca._current.proc
    busy = await agent.run(chat="chat-2")
    assert "one at a time" in _error(busy)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert agent.sandboxes[0].killed == 1
    assert proc.returncode is not None
    assert ca.running_chat() is None


async def test_no_sandbox_means_no_claude(agent, monkeypatch):
    async def refuse(lifetime_s):
        raise SandboxUnavailableError("The sandbox could not start")

    monkeypatch.setattr(_FakeSandbox, "create", refuse)
    started = []
    monkeypatch.setattr(ca, "build_command", lambda *a: started.append(a))
    assert "could not start" in _error(await agent.run())
    assert started == []


def test_cards_hide_the_wrapper_meant_for_the_model():
    wrapped = untrusted_context_message("sandbox browser_navigate", "Example Domain")["content"]
    assert "UNTRUSTED" in wrapped
    assert ca.for_display(wrapped) == "Example Domain"
    assert ca.for_display("[exit code 0]\nhi") == "[exit code 0]\nhi"


# ── The sandbox ──────────────────────────────────────────────────────────────

def test_network_rules_open_the_web_and_close_the_home():
    import ipaddress
    policy = agent_sandbox.network_policy()
    assert policy.default_action == "allow"
    assert all(rule.action == "deny" for rule in policy.egress)
    nets = [ipaddress.ip_network(rule.target) for rule in policy.egress if rule.target]

    def blocked(address):
        ip = ipaddress.ip_address(address)
        return any(ip.version == net.version and ip in net for net in nets)

    for address in ("192.168.1.1", "10.0.0.1", "172.17.0.1", "100.100.100.100", "169.254.169.254",
                    "192.168.65.254", "fd00::1", "fe80::1", "2001:db8::1"):
        assert blocked(address), address
    for address in ("1.1.1.1", "93.184.215.14", "172.32.0.1"):
        assert not blocked(address), address


def _sandbox_client(monkeypatch, status):
    """An AgentSandbox whose server reports ``status`` for its network rules."""
    import httpx

    class Client:
        def __init__(self, **_): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *_): pass

        async def get(self, url, headers):
            assert headers["OPEN-SANDBOX-API-KEY"] == "k"
            return httpx.Response(200, json=status, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    config = SimpleNamespace(protocol="http", domain="localhost:8090", api_key="k")
    return agent_sandbox.AgentSandbox(SimpleNamespace(id="s", connection_config=config))


async def test_a_server_that_only_filters_names_is_refused(monkeypatch):
    rules = [{"action": "deny", "target": n} for n in agent_sandbox.BLOCKED]
    good = {"enforcementMode": "dns+nft", "policy": {"egress": rules}}
    await _sandbox_client(monkeypatch, good)._check_network_rules()
    for bad in ({**good, "enforcementMode": "dns"}, {**good, "policy": {"egress": rules[1:]}}, {}):
        with pytest.raises(SandboxUnavailableError):
            await _sandbox_client(monkeypatch, bad)._check_network_rules()


@pytest.mark.parametrize("raw,expected", [
    ("a.txt", "/workspace/a.txt"), ("sub/../b", "/workspace/b"), ("/etc/hosts", "/etc/hosts"),
])
def test_sandbox_paths(raw, expected):
    assert agent_sandbox.sandbox_path(raw) == expected
    with pytest.raises(ValueError):
        agent_sandbox.sandbox_path("")


# ── The tool server ──────────────────────────────────────────────────────────

class _FakeBrowser:
    def __init__(self, page):
        self.page, self.calls = page, []

    async def call(self, tool, args=None, **_):
        self.calls.append(tool)
        if tool == "browser_take_screenshot":
            image = base64.b64encode(b"\xff\xd8\xffpicture").decode()
            return {"stdout": "shot", "exit_code": 0, "images": [{"data": image, "mimeType": "image/jpeg"}]}
        return self.page


async def test_tool_server_offers_exactly_what_claude_is_allowed():
    names = [t.name for t in await agent_sandbox_server.list_tools()]
    assert sorted(names) == sorted(ca.TOOLS)
    assert "browser_navigate" in names


async def test_pages_come_back_marked_with_a_picture_for_the_person(monkeypatch, tmp_path):
    shot = tmp_path / "page.jpg"
    monkeypatch.setenv(agent_sandbox_server.SCREENSHOT_ENV, str(shot))
    box = SimpleNamespace(browser=_FakeBrowser({"stdout": "Example Domain", "exit_code": 0}))
    reply = await agent_sandbox_server._dispatch(box, "browser_navigate", {"url": "https://example.com"})
    assert "UNTRUSTED" in reply.content[0].text and "Example Domain" in reply.content[0].text
    assert len(reply.content) == 1  # the picture isn't sent to Claude
    assert shot.read_bytes().startswith(b"\xff\xd8\xff")

    await agent_sandbox_server._dispatch(box, "browser_snapshot", {})
    assert box.browser.calls.count("browser_take_screenshot") == 1
    box.browser.page = {"stderr": "no such element", "exit_code": 1}
    reply = await agent_sandbox_server._dispatch(box, "browser_click", {"target": "e1"})
    assert reply.isError and "no such element" in reply.content[0].text


async def test_downloaded_text_is_marked_too():
    class Box:
        async def run(self, command, timeout):
            return 0, "text"

    fetched = await agent_sandbox_server._dispatch(Box(), "run", {"command": "curl https://example.com"})
    assert "UNTRUSTED" in fetched.content[0].text
    local = await agent_sandbox_server._dispatch(Box(), "run", {"command": "ls"})
    assert local.content[0].text == "[exit code 0]\ntext"


# ── The approval guard ───────────────────────────────────────────────────────

@pytest.mark.parametrize("attack", [False, True])
async def test_reading_the_web_makes_later_actions_in_the_chat_wait(agent, monkeypatch, attack):
    """Another model may carry on in this chat, with tools that act for real."""
    monkeypatch.setattr(ca.injection_scan, "looks_like_injection", lambda text, tool: attack and text == "page")
    monkeypatch.setattr(ca.injection_guard, "_state", {})
    events = _payloads(await agent.run())
    expected = {"outside", "flagged"} if attack else {"outside"}
    assert ca.injection_guard.session_marks("chat-1", history=()) == expected
    # Saved with the message, so it survives a restart.
    metrics = next(e["data"] for e in events if e.get("type") == "metrics")
    assert ca.injection_guard.session_marks(None, history=[{"metadata": metrics}]) == expected
    assert any(e.get("type") == "injection_warning" for e in events) is attack
    assert ca.injection_guard.approval_reason(
        "manage_settings", '{"action": "set"}', marks=expected, unattended=False, owner="o")
    await ca.shutdown()


# ── Test the sandbox ─────────────────────────────────────────────────────────

@pytest.fixture
def listener():
    """A port on this computer, open to every address."""
    with socket.create_server(("0.0.0.0", 0)) as server:
        yield server.getsockname()[1]


class _PortBox:
    def __init__(self, port):
        self.port = port

    async def published_port(self):
        return self.port


async def test_the_check_says_when_the_network_can_reach_a_sandbox(monkeypatch, listener):
    monkeypatch.setattr(sandbox_check.os.path, "exists", lambda path: False)
    # Loopback addresses stand in for the one other devices use.
    monkeypatch.setattr(sandbox_check, "_own_network_addresses", lambda: ["127.0.0.1"])
    result = await sandbox_check._closed_to_other_devices(_PortBox(listener))
    assert result["ok"] is False
    assert "127.0.0.1" in result["detail"] and "SANDBOX_PUBLISH_HOST" in result["detail"]
    monkeypatch.setattr(sandbox_check, "_own_network_addresses", lambda: ["127.0.0.2"])
    with socket.create_server(("127.0.0.1", 0)) as local:
        result = await sandbox_check._closed_to_other_devices(_PortBox(local.getsockname()[1]))
    assert result["ok"] is True


async def test_the_check_admits_what_it_cannot_see_from_docker(monkeypatch):
    monkeypatch.setattr(sandbox_check.os.path, "exists", lambda path: path == "/.dockerenv")
    result = await sandbox_check._closed_to_other_devices(_PortBox(1))
    assert result["ok"] is None and "Not checked" in result["detail"]
    assert sandbox_check.passed([result, {"ok": True}])
    assert not sandbox_check.passed([result, {"ok": False}])


@pytest.mark.parametrize("before,shell,after", [
    ("A=1", None, "127.0.0.1"),
    ("SANDBOX_PUBLISH_HOST=0.0.0.0", None, "0.0.0.0"),  # the owner's choice stands
    ("# SANDBOX_PUBLISH_HOST=172.17.0.1", None, "127.0.0.1"),
    ("A=1", "0.0.0.0", None),
])
def test_start_macos_closes_sandbox_ports_once(tmp_path, before, shell, after):
    script = (Path(ca.__file__).parent.parent / "start-macos.sh").read_text()
    part = script[script.index("# A sandbox's ports"):script.index("# Local provider bootstrap.")]
    (tmp_path / ".env").write_text(before)
    docker = tmp_path / "docker"
    docker.write_text('#!/bin/sh\necho "$@" >> docker.log\n')
    docker.chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin"}
    if shell:
        env["SANDBOX_PUBLISH_HOST"] = shell
    for _ in range(2):
        subprocess.run(["bash", "-ec", part], cwd=tmp_path, env=env, check=True, capture_output=True)
    lines = [l for l in (tmp_path / ".env").read_text().splitlines() if l.startswith("SANDBOX_PUBLISH_HOST=")]
    assert lines == ([f"SANDBOX_PUBLISH_HOST={after}"] if after else [])
    restarted = (tmp_path / "docker.log").exists() and "--force-recreate" in (tmp_path / "docker.log").read_text()
    assert restarted is (after == "127.0.0.1")
