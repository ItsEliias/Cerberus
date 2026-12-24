"""The Codex cookbook bridge runs tmux and ssh on the host. Only admins may use
it, and a host or port must never reach a shell or be read as an ssh option."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import routes.codex_routes as codex_routes


class _Auth:
    is_configured = True

    def is_admin(self, user):
        return user == "root"


def _request(user=None, *, token_owner=None, scopes=()):
    state = SimpleNamespace(current_user="api" if token_owner else user)
    state.api_token = bool(token_owner)
    if token_owner:
        state.api_token_owner = token_owner
        state.api_token_scopes = list(scopes)
    return SimpleNamespace(
        state=state,
        headers={},
        client=SimpleNamespace(host="10.0.0.5"),
        app=SimpleNamespace(state=SimpleNamespace(auth_manager=_Auth()), routes=[]),
    )


def _cookbook_routes():
    return {
        (route.path, method): route.endpoint
        for route in codex_routes.setup_codex_routes().routes
        for method in route.methods
        if "/cookbook/" in route.path
    }


def _call(path, method, request, **kwargs):
    return asyncio.run(_cookbook_routes()[(f"/api/codex/cookbook/{path}", method)](request, **kwargs))


@pytest.fixture
def state_file(tmp_path, monkeypatch):
    monkeypatch.delenv("AUTH_ENABLED", raising=False)
    path = tmp_path / "cookbook_state.json"
    monkeypatch.setattr(codex_routes, "COOKBOOK_STATE_FILE", str(path))
    return path


@pytest.fixture
def spawned(monkeypatch):
    """Record argv instead of running it; any use of a shell fails the test."""
    calls = []

    class _Proc:
        returncode = 0

        async def communicate(self):
            return b"output", b""

    async def _exec(*argv, **kwargs):
        calls.append(list(argv))
        return _Proc()

    async def _shell(*args, **kwargs):
        raise AssertionError(f"shell used: {args}")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _exec)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", _shell)
    return calls


CALLS = {
    ("tasks", "GET"): {},
    ("servers", "GET"): {},
    ("presets", "GET"): {},
    ("cached", "GET"): {},
    ("output/{session_id}", "GET"): {"session_id": "serve-1"},
    ("stop/{session_id}", "POST"): {"session_id": "serve-1"},
    ("serve", "POST"): {"body": {"repo_id": "a/b", "cmd": "vllm serve a/b"}},
    ("preset/{name}", "POST"): {"name": "p"},
    ("adopt", "POST"): {"body": {"tmux_session": "s", "model": "m"}},
}


def test_every_cookbook_route_is_covered_here():
    assert {(p.rsplit("/api/codex/cookbook/")[1], m) for p, m in _cookbook_routes()} == set(CALLS)


@pytest.mark.parametrize("route", sorted(CALLS))
def test_non_admin_session_is_refused(route, state_file, spawned):
    with pytest.raises(HTTPException) as exc:
        _call(*route, _request("mallory"), **CALLS[route])
    assert exc.value.status_code == 403
    assert spawned == []


@pytest.mark.parametrize("route", sorted(CALLS))
def test_token_of_a_non_admin_is_refused(route, state_file, spawned):
    request = _request(token_owner="mallory", scopes=["cookbook:read", "cookbook:launch"])
    with pytest.raises(HTTPException) as exc:
        _call(*route, request, **CALLS[route])
    assert exc.value.status_code == 403
    assert spawned == []


def test_admin_and_admin_token_still_work(state_file, spawned):
    state_file.write_text(json.dumps({"tasks": [{"sessionId": "serve-1"}]}), encoding="utf-8")
    assert _call("tasks", "GET", _request("root"))["tasks"]
    token = _request(token_owner="root", scopes=["cookbook:read"])
    assert _call("output/{session_id}", "GET", token, session_id="serve-1")["output"] == "output"
    with pytest.raises(HTTPException):
        _call("stop/{session_id}", "POST", token, session_id="serve-1")


def test_auth_disabled_single_user_still_works(state_file, spawned, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    assert _call("tasks", "GET", _request(None)) == {"tasks": []}


@pytest.mark.parametrize("host", ["-oProxyCommand=touch pwned", "-V", "box;id", "box id", "$(id)", "box\n", "u@-V"])
def test_adopt_rejects_unsafe_host(host, state_file, spawned):
    body = {"tmux_session": "s", "model": "m", "host": host}
    if host == "box\n":  # stripped, so it is a plain host
        assert _call("adopt", "POST", _request("root"), body=body)["host"] == "box"
        return
    with pytest.raises(HTTPException) as exc:
        _call("adopt", "POST", _request("root"), body=body)
    assert exc.value.status_code == 400
    assert spawned == [] and not state_file.exists()


@pytest.mark.parametrize("route", ["output/{session_id}", "stop/{session_id}"])
@pytest.mark.parametrize("task", [
    {"remoteHost": "-V;touch pwned"},
    {"remoteHost": "box", "sshPort": "22; touch pwned"},
])
def test_stored_target_is_validated_before_use(route, task, state_file, spawned):
    state_file.write_text(json.dumps({"tasks": [{"sessionId": "serve-1", **task}]}), encoding="utf-8")
    method = "GET" if route.startswith("output") else "POST"
    with pytest.raises(HTTPException) as exc:
        _call(route, method, _request("root"), session_id="serve-1")
    assert exc.value.status_code == 400
    assert spawned == []


def test_remote_task_uses_ssh_argv(state_file, spawned):
    task = {"sessionId": "serve-1", "remoteHost": "user@box", "sshPort": 2222}
    state_file.write_text(json.dumps({"tasks": [task]}), encoding="utf-8")
    _call("stop/{session_id}", "POST", _request("root"), session_id="serve-1")
    assert spawned == [["ssh", "-p", "2222", "user@box", "tmux kill-session -t serve-1"]]
