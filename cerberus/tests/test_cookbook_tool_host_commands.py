"""Agent tools and scheduled jobs build tmux/ssh commands from tool arguments
and saved state. Unsafe hosts, ports and session names must stop before that."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

import src.builtin_actions as builtin_actions
import src.cookbook_serve_lifecycle as lifecycle
import src.tool_implementations as tools


@pytest.fixture
def app(monkeypatch):
    """Fake app API: serves `state` and records commands sent to shell/exec."""
    fake = SimpleNamespace(state={}, commands=[])

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, **kwargs):
            return httpx.Response(200, json=fake.state)

        async def post(self, url, json=None, **kwargs):
            if url.endswith("/api/shell/exec"):
                fake.commands.append(json["command"])
            return httpx.Response(200, json={"exit_code": 0, "stdout": "log", "stderr": ""})

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    return fake


def _run(coro):
    return asyncio.run(coro)


INJECTED_SESSION = "x'; touch pwned; '"
OPTION_HOST = "-oProxyCommand=touch pwned"
TOOLS = [tools.do_stop_served_model, tools.do_cancel_download, tools.do_tail_serve_output]


def _adopt(**args):
    return tools.do_adopt_served_model(json.dumps({"model": "m", "add_endpoint": False, **args}))


@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize("args", [
    {"session_id": INJECTED_SESSION, "host": "box"},
    {"session_id": INJECTED_SESSION},
    {"session_id": "serve-1", "host": OPTION_HOST},
    {"session_id": "serve-1", "host": "box", "ssh_port": "-oProxyCommand=id"},
])
def test_unsafe_tool_arguments_run_nothing(tool, args, app):
    result = _run(tool(json.dumps(args)))
    assert result["exit_code"] == 1 and result["error"]
    assert app.commands == []


@pytest.mark.parametrize("tool", TOOLS)
def test_unsafe_saved_host_runs_nothing(tool, app):
    app.state = {"tasks": [{"sessionId": "serve-1", "remoteHost": OPTION_HOST}]}
    assert _run(tool('{"session_id": "serve-1"}'))["exit_code"] == 1
    assert app.commands == []


@pytest.mark.parametrize("args", [
    {"tmux_session": INJECTED_SESSION, "host": "box"},
    {"tmux_session": "s", "host": OPTION_HOST},
])
def test_adopt_refuses_unsafe_arguments(args, app):
    assert _run(_adopt(**args))["exit_code"] == 1
    assert app.commands == []


def test_ordinary_remote_and_local_targets_still_run(app):
    app.state = {"tasks": [{"sessionId": "serve-1", "remoteHost": "me@box", "sshPort": 2222}]}
    assert _run(tools.do_stop_served_model('{"session_id": "serve-1"}'))["exit_code"] == 0
    assert app.commands[-1].endswith("-p 2222 me@box 'tmux kill-session -t serve-1'")
    assert _run(tools.do_tail_serve_output('{"session_id": "serve-2", "ssh_port": 22}'))["exit_code"] == 0
    assert "ssh" not in app.commands[-1]
    assert _run(_adopt(tmux_session="s1", host="box"))["exit_code"] == 0


def test_scheduled_stop_validates_saved_state(app):
    assert _run(lifecycle._stop_serve("serve-1", "me@box", "2222")) is True
    app.commands.clear()
    assert _run(lifecycle._stop_serve(INJECTED_SESSION, "me@box")) is False
    assert _run(lifecycle._stop_serve("serve-1", OPTION_HOST)) is False
    assert app.commands == []


def test_scheduled_ssh_actions_refuse_option_hosts(monkeypatch):
    calls = []

    async def _record(argv, **kwargs):
        calls.append(argv)
        return "ok", True

    monkeypatch.setattr(builtin_actions, "_run_subprocess", _record)
    assert _run(builtin_actions.action_ssh_command("o", command="ls", host=OPTION_HOST))[1] is False
    assert _run(builtin_actions.action_run_script("o", script="ls", host=OPTION_HOST))[1] is False
    assert calls == []
    assert _run(builtin_actions.action_run_script("o", script="ls", host="me@box")) == ("ok", True)
    assert calls == [["ssh", "me@box", "ls"]]
