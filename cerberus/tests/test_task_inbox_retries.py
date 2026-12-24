"""Scheduled tasks: automatic retries, the inbox, and how they treat a stopped run."""

import asyncio
import json
import sqlite3
import types
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import core.database as cdb
import routes.task_inbox_routes as inbox_routes
import src.agent_loop as agent_loop
import src.task_scheduler as ts
from src.task_retry import RETRY_DELAYS_S, TaskModelError, next_attempt, parse_error_event

NOW = datetime(2026, 1, 1, 9, 0)


@pytest.fixture
def db(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path}/t.db", connect_args={"check_same_thread": False})
    cdb.Base.metadata.create_all(engine)
    maker = sessionmaker(bind=engine)
    monkeypatch.setattr(cdb, "SessionLocal", maker)
    monkeypatch.setattr(inbox_routes, "SessionLocal", maker)
    # A task may only call an endpoint its owner could pick in a chat.
    with maker() as session:
        session.add(cdb.ModelEndpoint(id="m", name="m", base_url="http://m/v1", is_enabled=True))
        session.commit()
    yield maker
    engine.dispose()


def add_task(maker, tid="t1", owner="ada", **kw):
    fields = dict(name="Morning news", prompt="news?", task_type="llm", schedule="daily",
                  scheduled_time="09:00", status="active", endpoint_url="http://m/v1", model="m",
                  output_target="notification")
    s = maker()
    s.add(cdb.ScheduledTask(id=tid, owner=owner, **{**fields, **kw}))
    s.commit()
    s.close()


def read(maker, model, **where):
    s = maker()
    try:
        return s.query(model).filter_by(**where).order_by(
            model.started_at if model is cdb.TaskRun else model.id).all()
    finally:
        s.close()


def sse(**data):
    return f"data: {json.dumps(data)}\n\n"


def model_down(status=503):
    return f'event: error\ndata: {json.dumps({"error": "Cannot reach m", "status": status})}\n\n'


@pytest.fixture
def sched(db, monkeypatch):
    s = ts.TaskScheduler(None)
    s._log_to_assistant = lambda *a: None
    s.script = []

    async def loop(**kw):
        for event in s.script:
            if isinstance(event, float):
                await asyncio.sleep(event)
            else:
                yield event
        # What the real loop does after a round with no answer.
        if not any('"delta"' in str(e) or "tool_start" in str(e) for e in s.script):
            yield sse(delta="The model returned an empty response.")
        yield "data: [DONE]\n\n"

    async def simple_call(**kw):
        raise AssertionError("must not ask again without tools")

    monkeypatch.setattr(agent_loop, "stream_agent_loop", loop)
    monkeypatch.setattr("src.llm_core.llm_call_async", simple_call)
    monkeypatch.setattr("src.tool_index.get_tool_index", lambda: None)
    return s


def run(s, tid="t1"):
    asyncio.run(s._execute_task(tid))


# ── Retries ─────────────────────────────────────────────────────────────────

def test_waits_grow_then_stop():
    waits = [next_attempt(n, NOW, None) for n in range(4)]
    assert [w and (w - NOW).total_seconds() for w in waits] == [300, 900, 1800, None]


def test_the_tasks_own_schedule_wins_when_it_is_sooner():
    assert next_attempt(0, NOW, NOW + timedelta(seconds=60)) is None
    assert next_attempt(0, NOW, NOW + timedelta(days=1)) == NOW + timedelta(seconds=300)


@pytest.mark.parametrize("event,expected", [
    (model_down(), (503, "Cannot reach m")),
    ('event: error\ndata: {"status": 429, "text": "slow down"}\n\n', (429, "slow down")),
    ("event: error\ndata: nonsense\n\n", (0, "The model returned an error")),
    ("event: error\ndata: [1]\n\n", (0, "The model returned an error")),
    ('data: {"delta": "event: error"}\n\n', None),
])
def test_parse_error_event(event, expected):
    assert parse_error_event(event) == expected


def test_unreachable_model_is_retried_quietly_then_reported(db, sched):
    add_task(db)
    sched.script = [model_down()]
    for attempt, delay in enumerate(RETRY_DELAYS_S, start=1):
        before = ts._utcnow()
        run(sched)
        [task] = read(db, cdb.ScheduledTask)
        assert task.retry_count == attempt
        assert abs((task.next_run - before).total_seconds() - delay) < 5
        latest = read(db, cdb.TaskRun)[-1]
        assert latest.status == "error" and latest.inbox_at is None
        assert f"({attempt} of 3)" in latest.error
        assert sched._pending_notifications == []

    run(sched)
    [task], last = read(db, cdb.ScheduledTask), read(db, cdb.TaskRun)[-1]
    assert task.retry_count == 0 and task.next_run > ts._utcnow() + timedelta(seconds=1800)
    assert last.status == "error" and last.error == "Cannot reach m" and last.inbox_at
    [note] = sched._pending_notifications
    assert (note["task_name"], note["status"]) == ("Morning news", "error")


def test_success_starts_the_count_again(db, sched):
    add_task(db, retry_count=2)
    sched.script = [sse(delta="All quiet.")]
    run(sched)
    assert read(db, cdb.ScheduledTask)[0].retry_count == 0
    [done] = read(db, cdb.TaskRun)
    assert (done.status, done.result) == ("success", "All quiet.") and done.inbox_at and not done.read_at


def test_never_repeated_once_a_tool_has_run(db, sched):
    add_task(db)
    sched.script = [sse(delta="Sending it. "), sse(type="tool_start", tool="send_email"),
                    sse(type="tool_output", tool="send_email", output="sent"), model_down()]
    run(sched)
    [task], [failed] = read(db, cdb.ScheduledTask), read(db, cdb.TaskRun)
    assert task.retry_count == 0 and failed.status == "error" and failed.inbox_at
    assert failed.result == "Sending it."


def test_never_repeated_while_an_action_waits_for_approval(db, sched):
    """A second try would ask again, and approving both would send it twice."""
    add_task(db)
    sched.script = [sse(type="tool_approval_request", request_id="r1", tool="send_email"),
                    sse(delta="Waiting for your approval: send an email"), model_down()]
    run(sched)
    [task], [failed] = read(db, cdb.ScheduledTask), read(db, cdb.TaskRun)
    assert task.retry_count == 0 and failed.status == "error"


def test_other_model_errors_are_not_repeated():
    assert not TaskModelError("bad key", status=401).can_retry
    assert not TaskModelError("too long", status=400).can_retry
    assert TaskModelError("down", status=502).can_retry
    assert not TaskModelError("down", status=502, tools_ran=True).can_retry


def test_error_the_loop_recovered_from_is_ignored(db, sched):
    add_task(db)
    sched.script = [model_down(), sse(type="tool_start", tool="web_search"),
                    sse(type="tool_output", tool="web_search", output="x"), sse(delta="Here it is.")]
    run(sched)
    [ok] = read(db, cdb.TaskRun)
    assert (ok.status, ok.result) == ("success", "Here it is.")


def test_one_off_task_is_retried(db, sched):
    add_task(db, schedule="once", scheduled_date=ts._utcnow() - timedelta(minutes=1))
    sched.script = [model_down()]
    run(sched)
    [task] = read(db, cdb.ScheduledTask)
    assert task.status == "active" and task.next_run and task.retry_count == 1


# ── Stopping a run ──────────────────────────────────────────────────────────

def test_stopping_a_running_task_ends_it_for_good(db, sched):
    add_task(db)
    sched.script = [sse(delta="Working"), 30.0]

    async def go():
        assert await sched.run_task_now("t1")
        for _ in range(100):
            await asyncio.sleep(0.02)
            if any(r.status == "running" for r in read(db, cdb.TaskRun)):
                break
        assert await sched.stop_task("t1")
        await asyncio.sleep(0.05)
    asyncio.run(go())
    [stopped], [task] = read(db, cdb.TaskRun), read(db, cdb.ScheduledTask)
    assert stopped.status == "aborted" and stopped.inbox_at is None
    assert task.retry_count == 0 and task.next_run > ts._utcnow() + timedelta(seconds=30)


# ── What reaches the inbox ──────────────────────────────────────────────────

@pytest.mark.parametrize("kw", [{"notifications_enabled": False}, {"task_type": "action", "action": "tidy_sessions"}])
def test_quiet_tasks_stay_out(kw):
    assert not ts._wants_result(types.SimpleNamespace(**{"task_type": "llm", "notifications_enabled": True, **kw}))


def test_run_cut_off_by_a_restart_is_reported(db, sched, monkeypatch):
    add_task(db)
    s = db()
    s.add(cdb.TaskRun(id="r1", task_id="t1", status="running", started_at=NOW))
    s.add(cdb.TaskRun(id="r2", task_id="t1", status="queued", started_at=NOW))
    s.commit()
    s.close()

    async def go():
        await sched.start()
        await sched.stop()
    asyncio.run(go())
    found = {r.id: r for r in read(db, cdb.TaskRun)}
    assert found["r1"].inbox_at and "restarted" in found["r1"].error
    assert found["r2"].inbox_at is None


@pytest.fixture
def client(db, monkeypatch):
    user = types.SimpleNamespace(name="ada")
    monkeypatch.setattr(inbox_routes, "require_user", lambda r: user.name)
    add_task(db)
    add_task(db, tid="t2", owner="bob", name="Bob's")
    s = db()
    for i, (tid, status) in enumerate([("t1", "success"), ("t1", "error"), ("t2", "success")]):
        s.add(cdb.TaskRun(id=f"r{i}", task_id=tid, status=status, result=f"result {i}", started_at=NOW,
                          error="it broke" if status == "error" else None, inbox_at=NOW + timedelta(minutes=i)))
    s.add(cdb.TaskRun(id="old", task_id="t1", status="success", result="before the upgrade", started_at=NOW))
    s.commit()
    s.close()
    app = FastAPI()
    app.include_router(inbox_routes.setup_task_inbox_routes())
    c = TestClient(app)
    c.user = user
    return c


def test_inbox_lists_newest_first_for_its_owner(client):
    data = client.get("/api/task-inbox").json()
    assert [(i["id"], i["failed"], i["preview"]) for i in data["items"]] == [
        ("r1", True, "it broke"), ("r0", False, "result 0")]
    assert data["unread"] == 2
    assert client.get("/api/task-inbox/r1").json()["error"] == "it broke"
    assert client.get("/api/task-inbox/r2").status_code == 404
    assert client.get("/api/task-inbox/old").status_code == 404


def test_read_state(client):
    assert client.post("/api/task-inbox/read", json={"ids": ["r0", "r2"]}).json() == {"changed": 1}
    data = client.get("/api/task-inbox?unread=true").json()
    assert [i["id"] for i in data["items"]] == ["r1"] and data["unread"] == 1
    client.post("/api/task-inbox/read", json={"ids": ["r0"], "read": False})
    assert client.post("/api/task-inbox/read", json={"all": True}).json() == {"changed": 2}
    client.user.name = "bob"
    assert client.get("/api/task-inbox").json()["unread"] == 1


def test_existing_database_gets_the_columns(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE task_runs (id TEXT)")
    con.execute("CREATE TABLE scheduled_tasks (id TEXT)")
    con.execute("INSERT INTO task_runs VALUES ('r')")
    con.execute("INSERT INTO scheduled_tasks VALUES ('t')")
    con.commit()
    monkeypatch.setattr(cdb, "DATABASE_URL", f"sqlite:///{path}")
    cdb._migrate_add_task_inbox_columns()
    cdb._migrate_add_task_inbox_columns()
    assert con.execute("SELECT inbox_at, read_at FROM task_runs").fetchone() == (None, None)
    assert con.execute("SELECT retry_count FROM scheduled_tasks").fetchone() == (0,)
    con.close()
