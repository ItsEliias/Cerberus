"""A tool that a person switched off, or left off an agent's allowlist, must
stay off for the agent: under every name the tool has, in every kind of run,
and with no way for a turn to switch it back on."""

import asyncio
import json
from types import SimpleNamespace

import pytest

import src.agent_loop as al
import src.settings as settings_mod
import src.tool_execution as te
from src.tool_implementations import do_manage_settings
from src.tool_policy import build_effective_tool_policy
from src.tool_security import (
    BUILTIN_EMAIL_TOOLS,
    GATEWAY_APPROVAL_GATED_TOOLS,
    GATEWAY_TOOL_ALLOWLIST,
    tool_in,
)


# ── one tool, two names ──

@pytest.mark.parametrize("tool,entry,expected", [
    ("mcp__email__send_email", "send_email", True),
    ("send_email", "mcp__email__send_email", True),
    ("mcp__memory__manage_memory", "manage_memory", True),
    ("mcp__image_gen__generate_image", "generate_image", True),
    ("mcp__builtin_browser__browser_navigate", "builtin_browser", True),
    ("mcp__email__read_email", "send_email", False),
    # A third-party server does not inherit a built-in tool's name.
    ("mcp__1a2b3c4d__send_email", "send_email", False),
    ("mcp__1a2b3c4d__bash", "bash", False),
    ("bash", "python", False),
])
def test_tool_in_matches_both_spellings(tool, entry, expected):
    assert tool_in(tool, {entry}) is expected


def test_dispatcher_refuses_a_disabled_tool_under_its_mcp_name(monkeypatch):
    called = []

    class Mcp:
        async def call_tool(self, name, args):
            called.append(name)
            return {"stdout": "", "stderr": "", "exit_code": 0}

    monkeypatch.setattr(te, "get_mcp_manager", lambda: Mcp())
    monkeypatch.setattr(te, "owner_is_admin_or_single_user", lambda owner: True)

    def run(tool, disabled):
        block = SimpleNamespace(tool_type=tool, content="{}")
        return asyncio.run(te.execute_tool_block(block, disabled_tools=disabled, owner="root"))[1]

    assert run("mcp__email__send_email", {"send_email"})["exit_code"] == 1
    assert run("mcp__builtin_browser__browser_navigate", {"builtin_browser"})["exit_code"] == 1
    assert run("mcp__memory__manage_memory", {"manage_memory"})["exit_code"] == 1
    assert called == []
    assert run("mcp__email__send_email", {"bash"})["exit_code"] == 0


# ── allowlists cover names nobody can enumerate ──

def _gateway_policy(**kw):
    return build_effective_tool_policy(
        agent_allowlist=GATEWAY_TOOL_ALLOWLIST,
        approval_gated_tools=GATEWAY_APPROVAL_GATED_TOOLS, **kw,
    )


@pytest.mark.parametrize("tool", [
    "mcp__email__delete_email", "mcp__email__read_email", "mcp__email__list_emails",
    "mcp__builtin_browser__browser_navigate", "mcp__rag__manage_rag",
    "mcp__1a2b3c4d__anything", "a_tool_added_next_year",
])
def test_gateway_messages_cannot_reach_unlisted_mcp_tools(tool):
    assert _gateway_policy().blocks(tool)


def test_gateway_keeps_its_own_tools():
    policy = _gateway_policy()
    for tool in GATEWAY_TOOL_ALLOWLIST - {"manage_calendar_write"}:
        assert not policy.blocks(tool), tool
    assert not tool_in("mcp__email__send_email", policy.all_disabled_names())


def test_a_switched_off_tool_beats_the_allowlist():
    assert _gateway_policy(disabled_tools={"send_email"}).blocks("mcp__email__send_email")


def test_no_allowlist_leaves_mcp_tools_alone():
    assert not build_effective_tool_policy().blocks("mcp__1a2b3c4d__anything")


# ── the global switch reaches every run, not just chat ──

def _run_loop(monkeypatch, tool, args, disabled, **kwargs):
    ran = []

    async def fake_stream(_candidates, messages, **_kw):
        if any(m.get("role") == "assistant" for m in messages):
            yield "data: " + json.dumps({"delta": "done"}) + "\n\n"
            return
        call = {"id": "c1", "name": tool, "arguments": json.dumps(args)}
        yield "data: " + json.dumps({"type": "tool_calls", "calls": [call]}) + "\n\n"

    async def fake_exec(block, **kw):
        if kw.get("tool_policy") and kw["tool_policy"].blocks(block.tool_type):
            return "blocked", {"error": "blocked", "exit_code": 1}
        if tool_in(block.tool_type, kw.get("disabled_tools")):
            return "blocked", {"error": "blocked", "exit_code": 1}
        ran.append(block.tool_type)
        return block.tool_type, {"output": "ok", "exit_code": 0}

    monkeypatch.setattr(settings_mod, "get_setting",
                        lambda key, default=None: disabled if key == "disabled_tools" else default)
    monkeypatch.setattr(al, "get_setting", lambda key, default=None: default)
    monkeypatch.setattr(al, "get_mcp_manager", lambda: None)
    monkeypatch.setattr(al, "estimate_tokens", lambda *a, **k: 10)
    monkeypatch.setattr(al, "blocked_tools_for_owner", lambda owner: set())
    monkeypatch.setattr(al, "stream_llm_with_fallback", fake_stream)
    monkeypatch.setattr(al, "execute_tool_block", fake_exec)

    async def go():
        return [c async for c in al.stream_agent_loop(
            "http://localhost/v1", "m", [{"role": "user", "content": "go"}],
            owner="root", relevant_tools={"bash"}, _is_teacher_run=True, max_rounds=3, **kwargs)]

    return ran, asyncio.run(go())


@pytest.mark.parametrize("disabled,expected", [([], ["bash"]), (["bash"], []), (None, ["bash"])])
def test_agent_loop_applies_the_global_switch_itself(monkeypatch, disabled, expected):
    # Scheduled tasks, agent threads and background follow-ups call the loop
    # without passing the admin's list.
    ran, _ = _run_loop(monkeypatch, "bash", {"command": "id"}, disabled)
    assert ran == expected


def test_approval_gate_matches_the_other_spelling(monkeypatch):
    import src.agent_approval as approval

    stored = []
    monkeypatch.setattr(approval, "store_pending", lambda **kw: stored.append(kw["tool_name"]) or "r1")
    policy = build_effective_tool_policy(approval_gated_tools={"send_email"})
    ran, _ = _run_loop(monkeypatch, "send_email", {"to": "a@b.c"}, [], tool_policy=policy)
    assert ran == [] and len(stored) == 1


# ── a turn can narrow the list, never widen it ──

@pytest.fixture
def store(monkeypatch):
    state = {"disabled_tools": ["bash", "manage_memory"]}
    monkeypatch.setattr(settings_mod, "load_settings", lambda: dict(state))
    monkeypatch.setattr(settings_mod, "save_settings", lambda s: (state.clear(), state.update(s)))
    monkeypatch.setattr(settings_mod, "get_setting", lambda key, default=None: state.get(key, default))
    return state


def _settings(**payload):
    return asyncio.run(do_manage_settings(json.dumps(payload), owner="root"))


@pytest.mark.parametrize("payload", [
    {"action": "enable_tool", "tool": "shell"},
    {"action": "enable_tool", "name": "bash"},
    {"action": "enable_tool"},
    {"action": "set", "key": "disabled_tools", "value": []},
    {"action": "reset", "key": "disabled_tools"},
    {"action": "delete", "key": "disabled_tools"},
])
def test_turn_cannot_widen_the_list(store, payload):
    result = _settings(**payload)
    assert result["exit_code"] == 1, result
    assert store["disabled_tools"] == ["bash", "manage_memory"]


def test_turn_can_still_narrow_and_read_the_list(store):
    assert _settings(action="disable_tool", tool="email")["exit_code"] == 0
    assert BUILTIN_EMAIL_TOOLS | {"bash", "manage_memory"} == set(store["disabled_tools"])
    assert "Settings > Agent Tools" in _settings(action="list_tools")["response"]


def test_schema_does_not_offer_enable_tool():
    import src.agent_tools  # noqa: F401
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS

    fn = next(t["function"] for t in FUNCTION_TOOL_SCHEMAS if t["function"]["name"] == "manage_settings")
    assert "enable_tool" not in json.dumps(fn)


def _tools_endpoints(monkeypatch, store):
    import routes.model_routes as routes

    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setattr(routes, "_load_settings", lambda: dict(store))
    monkeypatch.setattr(routes, "_save_settings", lambda value: store.update(value))
    router = routes.setup_model_routes(SimpleNamespace())
    return {m: r.endpoint for r in router.routes if r.path == "/api/tools" for m in r.methods}


@pytest.mark.parametrize("from_agent", [True, False])
def test_tools_route_is_for_people(store, monkeypatch, from_agent):
    from fastapi import HTTPException

    from core.middleware import INTERNAL_TOOL_HEADER, INTERNAL_TOOL_TOKEN

    post = _tools_endpoints(monkeypatch, store)["POST"]
    request = SimpleNamespace(headers={INTERNAL_TOOL_HEADER: INTERNAL_TOOL_TOKEN} if from_agent else {})
    request.state = SimpleNamespace(current_user="root")
    request.app = SimpleNamespace(state=SimpleNamespace(auth_manager=None))
    body = SimpleNamespace(disabled=[])
    if from_agent:
        with pytest.raises(HTTPException) as exc:
            post(body, request)
        assert exc.value.status_code == 403 and store["disabled_tools"]
    else:
        assert post(body, request)["ok"] and store["disabled_tools"] == []


def test_tools_page_lists_every_disabled_name(store, monkeypatch):
    # The page is the only place left to switch a tool back on.
    store["disabled_tools"] = ["builtin_browser", "bash"]
    rows = {t["id"]: t["enabled"] for t in _tools_endpoints(monkeypatch, store)["GET"]()["tools"]}
    assert rows["builtin_browser"] is False and rows["bash"] is False and rows["python"] is True


# ── per-server MCP policy at the last step ──

@pytest.fixture
def mcp(monkeypatch):
    import core.database as cdb
    import src.database as sdb
    from core.database import McpServer
    from src.mcp_manager import McpManager
    from tests.helpers.sqlite_db import make_temp_sqlite

    factory, engine, _tmp = make_temp_sqlite(cdb.Base.metadata)
    monkeypatch.setattr(sdb, "SessionLocal", factory)
    manager = McpManager()
    calls = []

    async def do_call(session, tool, args):
        calls.append(tool)
        return {"stdout": "", "stderr": "", "exit_code": 0}

    manager._do_call = do_call
    for sid in ("srv", "email"):
        manager._sessions[sid] = object()

    def configure(**fields):
        s = factory()
        s.query(McpServer).delete()
        s.add(McpServer(id="srv", name="srv", transport="stdio", command="x", **fields))
        s.commit()
        s.close()

    yield SimpleNamespace(calls=calls, configure=configure, monkeypatch=monkeypatch, sdb=sdb,
                          call=lambda name: asyncio.run(manager.call_tool(name, {})))
    engine.dispose()


@pytest.mark.parametrize("fields", [
    {"disabled_tools": '["wipe"]'},
    {"disabled_tools": '["mcp__srv__wipe"]'},
    {"disabled_tools": '{"broken": 1}'},
    {"disabled_tools": "not json"},
    {"is_enabled": False},
])
def test_mcp_call_is_refused_by_saved_policy(mcp, fields):
    mcp.configure(**fields)
    assert mcp.call("mcp__srv__wipe")["exit_code"] == 1
    assert mcp.calls == []


def test_mcp_call_is_refused_when_the_policy_cannot_be_read(mcp):
    def broken():
        raise RuntimeError("db down")

    mcp.monkeypatch.setattr(mcp.sdb, "SessionLocal", broken)
    assert "could not be verified" in mcp.call("mcp__srv__wipe")["error"]
    assert mcp.calls == []


def test_mcp_call_runs_when_allowed(mcp):
    mcp.configure(disabled_tools='["other"]')
    assert mcp.call("mcp__srv__wipe")["exit_code"] == 0
    assert mcp.call("mcp__email__list_emails")["exit_code"] == 0  # built-in: no row
    assert mcp.calls == ["wipe", "list_emails"]


# ── agent threads ──

def test_unrestricted_agent_threads_still_ask_before_writing():
    import inspect

    import routes.cerberus_agent_thread_routes as threads

    src = inspect.getsource(threads)
    assert "_P3_WRITE_TOOLS if _agent_allowlist is None" in src
