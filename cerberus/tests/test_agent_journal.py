"""Action log, recovery after a restart, and approvals that survive one."""

import asyncio
import json
import types
from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import core.database as cdb
import routes.agent_run_routes as run_routes
import routes.gateway_status_routes as gw_status
from src import agent_approval as aa
from src import agent_journal as journal
from src.approval_details import MAX_BODY, describe
from src.tool_security import effective_approval_tool_name


@pytest.fixture
def db(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path}/t.db", connect_args={"check_same_thread": False})
    cdb.Base.metadata.create_all(engine)
    maker = sessionmaker(bind=engine)
    monkeypatch.setattr(cdb, "SessionLocal", maker)
    monkeypatch.setattr(run_routes, "SessionLocal", maker)
    monkeypatch.setattr(journal, "_shutting_down", False)
    monkeypatch.setattr(aa, "_notify_owner_of_pending_approval", lambda *a: None)
    aa._store.clear()
    yield maker
    aa._store.clear()
    engine.dispose()


def sse(**data):
    return f"data: {json.dumps(data)}\n\n"


def rows(maker, model):
    s = maker()
    try:
        return s.query(model).order_by(model.started_at).all()
    finally:
        s.close()


def collect(stream, **kw):
    async def go():
        kw.setdefault("source", "chat")
        kw.setdefault("owner", "ada")
        return [c async for c in journal.record(stream, **kw)]
    return asyncio.run(go())


# ── The log ─────────────────────────────────────────────────────────────────

def test_action_is_written_before_the_tool_runs(db):
    seen = []

    async def loop():
        yield sse(type="tool_start", tool="bash", command="rm old.txt", round=1)
        # The agent loop runs the tool here, after its tool_start was taken.
        seen.extend((a.tool, a.status) for a in rows(db, cdb.AgentAction))
        yield sse(type="tool_output", tool="bash", command="rm old.txt", output="", exit_code=0)
        yield "data: [DONE]\n\n"

    out = collect(loop(), session_id="s1", request="tidy up")
    assert seen == [("bash", "started")]
    assert len(out) == 3 and out[-1] == "data: [DONE]\n\n"
    [run], [action] = rows(db, cdb.AgentRun), rows(db, cdb.AgentAction)
    assert (run.status, run.request, run.owner) == ("done", "tidy up", "ada")
    assert (action.status, action.effect) == ("ok", "changes")


@pytest.mark.parametrize("event,status", [
    ({"exit_code": 1, "output": "no"}, "failed"),
    ({"exit_code": None, "output": "no", "failed": True}, "failed"),
    ({"exit_code": None, "output": "fine"}, "ok"),
])
def test_tool_outcomes(db, event, status):
    async def loop():
        yield sse(type="tool_start", tool="api_call", command="{}")
        yield sse(type="tool_output", tool="api_call", command="{}", **event)
    collect(loop())
    assert rows(db, cdb.AgentAction)[0].status == status


def test_refused_call_is_logged_as_blocked(db):
    async def loop():
        yield sse(type="tool_output", tool="bash", command="ls", output="disabled", exit_code=1)
    collect(loop())
    assert rows(db, cdb.AgentAction)[0].status == "blocked"


@pytest.mark.parametrize("text", [
    'curl -H "Authorization: Bearer abcdef1234567890"',
    '{"api_key": "abcdef1234567890"}',
    "DB_PASSWORD=abcdef1234567890 ./run",
    "{'client_secret': 'abcdef1234567890'}",
    '{"password": "pass\\"abcdef1234567890"}',
    "login sk-abcdef1234567890",
    "Bearer abcdef1234567890",
])
def test_secrets_are_hidden(text):
    assert "abcdef1234567890" not in journal.hide_secrets(text)


def test_ordinary_text_is_left_alone():
    text = '{"path": "notes/keyboard.md", "content": "The author secretly likes tokens."}'
    assert journal.hide_secrets(text) == text


def test_vault_calls_never_store_arguments_or_results(db):
    async def loop():
        yield sse(type="tool_start", tool="vault_get", command="my bank")
        yield sse(type="tool_output", tool="vault_get", command="my bank", output="hunter2", exit_code=0)
    collect(loop())
    a = rows(db, cdb.AgentAction)[0]
    assert "bank" not in a.arguments and "hunter2" not in a.output


def test_incognito_leaves_no_trace(db):
    async def loop():
        yield sse(type="tool_start", tool="bash", command="ls")
    assert len(collect(loop(), enabled=False)) == 1
    assert rows(db, cdb.AgentRun) == []


def test_turn_carries_on_without_a_database(monkeypatch):
    def broken():
        raise RuntimeError("disk full")
    monkeypatch.setattr(cdb, "SessionLocal", broken)

    async def loop():
        yield sse(delta="hello")
    assert collect(loop()) == [sse(delta="hello")]


@pytest.mark.parametrize("restarting,run_status", [(False, "stopped"), (True, "interrupted")])
def test_cancel_marks_the_open_action_as_unclear(db, restarting, run_status):
    closed = []

    async def loop():
        try:
            yield sse(delta="working")
            yield sse(type="tool_start", tool="send_email", command="{}")
            await asyncio.sleep(60)
        finally:
            closed.append(True)

    async def go():
        async def drain():
            async for _ in journal.record(loop(), source="chat", owner="ada"):
                pass
        task = asyncio.create_task(drain())
        await asyncio.sleep(0.05)
        if restarting:
            journal.begin_shutdown()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert closed == [True]
    assert rows(db, cdb.AgentRun)[0].status == run_status
    assert rows(db, cdb.AgentAction)[0].status == "unknown"


# ── After a restart ─────────────────────────────────────────────────────────

def crashed_run(maker, owner="ada", session_id="s1", boot="old"):
    s = maker()
    s.add(cdb.AgentRun(id="r1", owner=owner, source="chat", session_id=session_id,
                       request="book it", partial="I added the", status="running", boot_id=boot))
    s.flush()
    for seq, (tool, effect, status) in enumerate([
        ("web_search", "reads", "ok"),
        ("manage_calendar", "changes", "ok"),
        ("send_email", "changes", "started"),
    ]):
        s.add(cdb.AgentAction(run_id="r1", seq=seq, tool=tool, effect=effect, status=status,
                              arguments=f"args of {tool}", output=f"OUTPUT of {tool}"))
    s.commit()
    s.close()


def test_recovery_labels_and_never_reruns(db):
    crashed_run(db)
    assert journal.recover_interrupted() == 1
    assert rows(db, cdb.AgentRun)[0].status == "interrupted"
    assert {a.tool: a.status for a in rows(db, cdb.AgentAction)}["send_email"] == "unknown"
    assert journal.recover_interrupted() == 0


def test_recovery_leaves_this_process_alone(db):
    crashed_run(db, boot=journal.BOOT_ID)
    assert journal.recover_interrupted() == 0
    assert rows(db, cdb.AgentRun)[0].status == "running"


def test_old_entries_are_dropped(db):
    crashed_run(db)
    s = db()
    s.query(cdb.AgentRun).update({"started_at": cdb.utcnow_naive() - timedelta(days=journal.KEEP_DAYS + 1)})
    s.commit()
    s.close()
    journal.recover_interrupted()
    assert rows(db, cdb.AgentRun) == [] and rows(db, cdb.AgentAction) == []


@pytest.fixture
def client(db, monkeypatch):
    user = types.SimpleNamespace(name="ada")
    monkeypatch.setattr(run_routes, "require_user", lambda r: user.name)
    monkeypatch.setattr(gw_status, "require_user", lambda r: user.name)
    app = FastAPI()
    app.include_router(run_routes.setup_agent_run_routes())
    app.include_router(gw_status.setup_gateway_status_routes())
    c = TestClient(app)
    c.user = user
    return c


def test_resume_lists_what_happened_and_works_once(db, client):
    crashed_run(db)
    journal.recover_interrupted()
    run = client.get("/api/agent-runs/interrupted?session_id=s1").json()["run"]
    assert run["id"] == "r1" and len(run["steps"]) == 3

    message = client.post("/api/agent-runs/r1/resume").json()["message"]
    done, unsure = message.split("never reported back")
    assert "manage_calendar" in done and "send_email" not in done
    assert "send_email" in unsure and "check whether" in unsure
    assert "OUTPUT" not in message          # tool output is not the user's words
    assert "web_search" not in message      # reading again is safe
    assert client.post("/api/agent-runs/r1/resume").status_code == 409
    assert client.get("/api/agent-runs/interrupted?session_id=s1").json()["run"] is None


def test_no_offer_once_the_conversation_moved_on(db, client):
    crashed_run(db)
    journal.recover_interrupted()

    async def loop():
        yield sse(delta="a newer turn")
    collect(loop(), session_id="s1")
    assert client.get("/api/agent-runs/interrupted?session_id=s1").json()["run"] is None


def test_no_offer_after_a_plain_chat_message(db, client):
    crashed_run(db)
    journal.recover_interrupted()
    s = db()
    s.add(cdb.Session(id="s1", name="T", endpoint_url="http://x", model="m"))
    s.flush()
    s.add(cdb.ChatMessage(id="m1", session_id="s1", role="user", content="never mind",
                          timestamp=cdb.utcnow_naive() + timedelta(seconds=1)))
    s.commit()
    s.close()
    assert client.get("/api/agent-runs/interrupted?session_id=s1").json()["run"] is None


@pytest.mark.parametrize("events,marks", [
    ([sse(type="tool_start", tool="bash", command="ls")], set()),
    ([sse(type="tool_start", tool="web_fetch", command="https://a.test")], {"outside"}),
    ([sse(type="tool_start", tool="read_file", command="notes.txt"),
      sse(type="tool_output", tool="read_file", output="x", exit_code=0),
      sse(type="injection_warning", tool="read_file")], {"outside", "flagged"}),
])
def test_carrying_on_keeps_the_stricter_approval_rules(db, client, monkeypatch, events, marks):
    """The crashed turn never saved its reply, which is where the marks live."""
    from src import injection_guard
    monkeypatch.setattr(injection_guard, "_state", {})
    rec = journal._open("chat", "ada", "s1", None, "look this up", "m")
    for event in events:
        rec.observe(event)
    monkeypatch.setattr(journal, "BOOT_ID", "next start")
    assert journal.recover_interrupted() == 1
    assert client.post(f"/api/agent-runs/{rec.run_id}/resume").status_code == 200
    assert injection_guard.session_marks("s1") == marks


def test_other_users_see_nothing(db, client):
    crashed_run(db)
    journal.recover_interrupted()
    client.user.name = "bob"
    assert client.get("/api/agent-runs").json()["runs"] == []
    assert client.get("/api/agent-runs/interrupted?session_id=s1").json()["run"] is None
    for method, url in [("GET", "/api/agent-runs/r1"), ("POST", "/api/agent-runs/r1/resume"),
                        ("POST", "/api/agent-runs/r1/dismiss")]:
        assert client.request(method, url).status_code == 404
    assert client.delete("/api/agent-runs").json()["removed"] == 0


def test_an_agent_cannot_clear_the_log(db, client):
    from core.middleware import INTERNAL_TOOL_HEADER, INTERNAL_TOOL_TOKEN
    crashed_run(db)
    journal.recover_interrupted()
    agent = {INTERNAL_TOOL_HEADER: INTERNAL_TOOL_TOKEN}
    assert client.delete("/api/agent-runs", headers=agent).status_code == 403
    assert client.post("/api/agent-runs/r1/resume", headers=agent).status_code == 403
    assert client.delete("/api/agent-runs").json()["removed"] == 1


# ── Approvals ───────────────────────────────────────────────────────────────

def ask(owner="ada", content="notes.txt\nhello", tool="write_file", agent_id="a1"):
    return aa.store_pending(agent_id=agent_id, thread_id="t1", tool_name=tool,
                            tool_args={"content": content}, preview=content[:2000], owner=owner)


def restart():
    aa._store.clear()
    return aa.restore_pending()


def test_waiting_request_survives_a_restart_unchanged(db):
    rid = ask()
    before = aa.get_pending(rid)
    assert restart() == 1
    after = aa.get_pending(rid)
    for key in ("tool_name", "tool_args", "preview", "owner", "agent_id", "thread_id", "created_at"):
        assert after[key] == before[key]
    assert aa.approve(rid)["tool_args"] == {"content": "notes.txt\nhello"}


@pytest.mark.parametrize("decide", [aa.approve, aa.reject])
def test_decided_request_does_not_come_back(db, decide):
    rid = ask()
    assert decide(rid)
    assert restart() == 0
    assert aa.approve(rid) is None


def test_arguments_are_encrypted_on_disk(db, tmp_path):
    ask(content="notes.txt\nvery private words")
    assert b"very private words" not in (tmp_path / "t.db").read_bytes()


def test_expiry_is_not_reset_by_a_restart(db):
    rid = ask()
    s = db()
    s.query(cdb.PendingApproval).update({"created_at": aa._store[rid]["created_at"] - aa._TTL_SECONDS - 1})
    s.commit()
    s.close()
    assert restart() == 0
    assert aa.approve(rid) is None


def test_a_task_request_waits_a_day_across_a_restart(db):
    rid = aa.store_pending(agent_id="", thread_id="s1", tool_name="bash", tool_args={"content": "ls"},
                           preview="ls", owner="ada", origin="task", reason="why", ttl=86400)
    aa._store[rid]["created_at"] -= 7200
    with db() as s:
        s.query(cdb.PendingApproval).update({"created_at": aa._store[rid]["created_at"]})
        s.commit()
    assert restart() == 1
    entry = aa.get_pending(rid)
    assert (entry["origin"], entry["reason"], entry["ttl"]) == ("task", "why", 86400)
    assert [e["request_id"] for e in aa.list_pending_for_owner("ada", "s1")] == [rid]


def test_expired_request_cannot_be_approved(db):
    rid = ask()
    aa._store[rid]["created_at"] -= aa._TTL_SECONDS + 1
    assert aa.approve(rid) is None


def test_nothing_runs_when_the_decision_cannot_be_saved(db, monkeypatch):
    rid = ask()

    def broken():
        raise RuntimeError("disk full")
    monkeypatch.setattr(cdb, "SessionLocal", broken)
    with pytest.raises(RuntimeError):
        aa.approve(rid)
    assert aa.get_pending(rid)["status"] == "pending"


def test_decision_and_result_reach_the_log(db):
    ids = [ask(), ask()]

    async def loop():
        for rid in ids:
            yield sse(type="tool_approval_request", request_id=rid, tool="write_file", preview="notes.txt")
    collect(loop())
    assert rows(db, cdb.AgentRun)[0].status == "waiting"
    aa.reject(ids[0])
    assert rows(db, cdb.AgentRun)[0].status == "waiting"
    aa.approve(ids[1])
    aa.set_result(ids[1], {"desc": "", "result": {"error": "read-only disk", "exit_code": 1}})
    found = {a.request_id: a for a in rows(db, cdb.AgentAction)}
    assert found[ids[0]].status == "rejected"
    assert rows(db, cdb.AgentRun)[0].status == "done"
    assert (found[ids[1]].status, found[ids[1]].output) == ("failed", "read-only disk")


def test_requests_list_is_limited_to_the_owner(db, client):
    ask()
    ask(owner="bob", content="bob.txt\nbob's file")
    items = client.get("/api/gateway/approvals").json()["pending"]
    assert [i["details"]["body"] for i in items] == ["hello"]
    assert items[0]["agent_id"] == "a1" and items[0]["expires_at"]
    assert client.get("/api/gateway/status").json()["pending_approvals"] == 1


def test_an_agent_cannot_approve_its_own_request(db, monkeypatch):
    import routes.cerberus_agent_thread_routes as threads
    from core.middleware import INTERNAL_TOOL_HEADER, INTERNAL_TOOL_TOKEN
    monkeypatch.setattr(threads, "require_user", lambda r: "ada")
    app = FastAPI()
    app.include_router(threads.setup_agent_thread_routes())
    app.include_router(threads.setup_gateway_approval_routes())
    c = TestClient(app)
    rid = ask()
    for url in (f"/api/agents/a1/thread/approve/{rid}", f"/api/gateway/approve/{rid}"):
        for method in ("PATCH", "DELETE"):
            r = c.request(method, url, headers={INTERNAL_TOOL_HEADER: INTERNAL_TOOL_TOKEN})
            assert r.status_code == 403 and "Only the user" in r.json()["detail"]
    assert aa.get_pending(rid)["status"] == "pending"


@pytest.mark.parametrize("args", [
    {"action": "create"}, {"action": "create-event"}, {"action": " DELETE "}, {"action": "update"},
    {"events": [{"summary": "x"}]}, {"body": {"action": "create_event"}}, {"action": "brand_new_action"},
])
def test_every_spelling_of_a_calendar_write_needs_approval(args):
    assert effective_approval_tool_name("manage_calendar", json.dumps(args)) == "manage_calendar_write"


@pytest.mark.parametrize("content", ["", "{}", '{"action": "list"}', '{"action": "list-calendars"}'])
def test_calendar_reads_still_pass(content):
    assert effective_approval_tool_name("manage_calendar", content) == "manage_calendar"


# ── What a card says ────────────────────────────────────────────────────────

def test_email_card_names_everyone_who_gets_it():
    d = describe("mcp__email__send_email", json.dumps(
        {"to": "a@x.com", "bcc": ["b@x.com", "c@x.com"], "subject": "Hi", "body": "Hello", "reply_to": "z@x.com"}))
    fields = {f["label"]: f["value"] for f in d["fields"]}
    assert d["title"] == "Send an email" and d["body"] == "Hello"
    assert fields == {"To": "a@x.com", "Bcc": "b@x.com, c@x.com", "Subject": "Hi", "reply_to": "z@x.com"}


def test_card_shows_raw_arguments_it_does_not_understand():
    for tool, content in [("mcp__email__send_email", "not json"), ("edit_file", "[1]"), ("new_tool", "x=1")]:
        assert describe(tool, content)["body"] == content


def test_card_says_when_text_was_cut():
    d = describe("write_file", "big.txt\n" + "x" * (MAX_BODY + 7))
    assert d["fields"] == [{"label": "File", "value": "big.txt"}] and d["hidden_chars"] == 7


def test_batch_calendar_card_shows_every_event():
    d = describe("manage_calendar", json.dumps({"events": [{"summary": "one"}, {"summary": "two"}]}))
    assert "2 events" in d["title"] and "one" in d["body"] and "two" in d["body"]
