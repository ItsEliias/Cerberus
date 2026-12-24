"""Deleting an account stops its work; its name and data go to nobody else.
Renaming an account takes all of its data along."""
import asyncio
import json
import sqlite3
import sys
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.auth import AuthManager
from src.rate_limiter import RateLimiter

PW = "bob-password"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    import core.database as cdb
    import routes.auth_routes as ar
    import routes.email_helpers as helpers
    import routes.email_pollers as pollers
    import routes.prefs_routes as prefs
    from src.research_handler import ResearchHandler
    from src.task_scheduler import TaskScheduler
    from src.upload_handler import UploadHandler

    path = str(tmp_path / "auth.json")
    mgr = AuthManager(path)
    mgr.setup("admin", "admin-password")
    mgr.create_user("bob", PW)
    mgr.signup_enabled = True
    real = AuthManager
    monkeypatch.setattr(sys.modules["core.auth"], "AuthManager", lambda *a: real(path))

    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    cdb.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(cdb, "SessionLocal", factory)

    for name, value in {"DATA_DIR": tmp_path, "DEEP_RESEARCH_DIR": tmp_path / "dr",
                        "MEMORY_FILE": tmp_path / "memory.json", "SKILLS_DIR": tmp_path / "skills"}.items():
        monkeypatch.setattr(ar, name, str(value), raising=False)
    prefs_store = {}
    monkeypatch.setattr(prefs, "_load", lambda: prefs_store)
    monkeypatch.setattr(prefs, "_save", lambda p: None)
    monkeypatch.setattr(RateLimiter, "check", lambda self, key: True)
    mail_db = tmp_path / "mail.db"
    monkeypatch.setattr(helpers, "SCHEDULED_DB", mail_db)
    monkeypatch.setattr(pollers, "SCHEDULED_DB", mail_db)
    helpers._init_scheduled_db()

    (tmp_path / "base").mkdir()
    (tmp_path / "up").mkdir()
    app = FastAPI()
    app.state.auth_manager = mgr
    app.state.upload_handler = UploadHandler(str(tmp_path / "base"), str(tmp_path / "up"))
    app.state.research_handler = ResearchHandler.__new__(ResearchHandler)
    app.state.research_handler._active_tasks = {}
    app.state.task_scheduler = TaskScheduler(None)
    app.state.personal_docs_manager = SimpleNamespace(rag_manager=MagicMock())
    app.include_router(ar.setup_auth_routes(mgr))
    client = TestClient(app)
    client.cookies.set("cerberus_session", mgr.create_session_trusted("admin"))
    return SimpleNamespace(client=client, mgr=mgr, db=factory, cdb=cdb, app=app, tmp=tmp_path,
                           mail_db=mail_db, pollers=pollers, prefs=prefs_store, path=path)


def _delete(env, name="bob"):
    resp = env.client.request("DELETE", "/api/auth/users", json={"username": name})
    assert resp.status_code == 200, resp.text


def _signup(env, name="bob"):
    return env.client.post("/api/auth/signup", json={"username": name, "password": "new-password"}).status_code


def _task(env, tid, owner):
    with env.db() as db:
        db.add(env.cdb.ScheduledTask(id=tid, owner=owner, name=tid, prompt="x", task_type="llm",
                                     status="active", next_run=datetime(2020, 1, 1)))
        db.commit()


def _mail(env, sid, owner):
    with sqlite3.connect(env.mail_db) as conn:
        conn.execute("INSERT INTO scheduled_emails (id, to_addr, body, send_at, created_at, owner) "
                     "VALUES (?, 'x@example.test', 'b', '2020-01-01', '2020-01-01', ?)", (sid, owner))


# --- who may take a name that was in use ---------------------------------

def test_a_stranger_cannot_sign_up_as_a_deleted_or_renamed_user(env):
    _delete(env)
    assert _signup(env, " BOB ") == 409
    env.mgr.create_user("carol", PW)
    assert env.client.put("/api/auth/users/carol/rename", json={"username": "caroline"}).status_code == 200
    assert _signup(env, "carol") == 409
    assert AuthManager(env.path).former_name("bob") == "deleted"  # survives a restart
    assert _signup(env, "dave") == 200


def test_leftover_data_blocks_signup_for_accounts_deleted_before_the_upgrade(env):
    with env.db() as db:
        db.add(env.cdb.Note(id="n", owner="Erin", title="private"))
        db.commit()
    env.prefs["_users"] = {"frank": {}}
    assert _signup(env, "erin") == 409
    assert _signup(env, "frank") == 409


def test_admin_can_recreate_a_deleted_account_with_its_data(env):
    with env.db() as db:
        db.add(env.cdb.Note(id="n", owner="bob", title="keep"))
        db.commit()
    _delete(env)
    resp = env.client.post("/api/auth/users", json={"username": "bob", "password": "fresh-password"})
    assert resp.status_code == 200
    assert not env.mgr.account_gone("bob")
    with env.db() as db:
        assert db.get(env.cdb.Note, "n").owner == "bob"


def test_nobody_is_renamed_onto_a_deleted_accounts_data(env):
    env.mgr.create_user("carol", PW)
    _delete(env)
    assert env.client.put("/api/auth/users/carol/rename", json={"username": "bob"}).status_code == 409
    assert "carol" in env.mgr.users
    # A rename can still be undone.
    assert env.client.put("/api/auth/users/carol/rename", json={"username": "caz"}).status_code == 200
    assert env.client.put("/api/auth/users/caz/rename", json={"username": "carol"}).status_code == 200


# --- work of a deleted account --------------------------------------------

def test_scheduled_work_of_a_deleted_account_does_not_start(env, monkeypatch):
    scheduler = env.app.state.task_scheduler
    ran = []

    async def fake_run(self, task, db):
        ran.append(task.id)
        return "ok"
    monkeypatch.setattr(type(scheduler), "_execute_llm_task", fake_run)
    for tid, owner in (("t-bob", "bob"), ("t-admin", "admin"), ("t-none", None), ("t-tool", "internal-tool")):
        _task(env, tid, owner)
    with env.db() as db:
        db.add(env.cdb.Note(id="n", owner="bob", title="x", due_date="2020-01-01T00:00"))
        db.commit()
    assert "bob" in scheduler._known_task_owners()
    _delete(env)
    assert scheduler._known_task_owners() == ["admin", "internal-tool"]

    async def tick():
        await scheduler._check_due_tasks()
        await scheduler.run_task_now("t-bob", force=True)  # webhook, event or manual trigger
        while len(asyncio.all_tasks()) > 1:
            await asyncio.sleep(0.01)
    asyncio.run(tick())
    assert set(ran) == {"t-admin", "t-none", "t-tool"}
    with env.db() as db:
        runs = db.query(env.cdb.TaskRun).filter_by(task_id="t-bob").all()
        assert [r.status for r in runs] == ["skipped"]


def test_scheduled_mail_of_a_deleted_account_is_not_sent(env, monkeypatch):
    sent = []
    monkeypatch.setattr(env.pollers, "_get_email_config", lambda *a, **k: {"from_address": "f@example.test"})
    monkeypatch.setattr(env.pollers, "_send_smtp_message", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(env.pollers, "_imap", MagicMock())
    _mail(env, "m-bob", "bob")
    _mail(env, "m-admin", "admin")
    _delete(env)
    result = env.pollers._scheduled_poll_once()
    assert result["sent"] == ["m-admin"] and len(sent) == 1
    with sqlite3.connect(env.mail_db) as conn:
        assert dict(conn.execute("SELECT id, status FROM scheduled_emails")) == {"m-bob": "failed", "m-admin": "sent"}


def test_running_work_and_devices_of_a_deleted_account_stop(env, monkeypatch):
    import src.agent_runs as agent_runs
    stopped = []
    monkeypatch.setattr(agent_runs, "stop", stopped.append)
    env.app.state.session_manager = SimpleNamespace(sessions={
        "s-bob": SimpleNamespace(owner="bob"), "s-admin": SimpleNamespace(owner="admin")})
    research = env.app.state.research_handler
    research._active_tasks = {"r-bob": {"owner": "bob", "status": "running"},
                              "r-admin": {"owner": "admin", "status": "running"}}
    _task(env, "t-bob", "bob")
    handle = MagicMock(done=lambda: False)
    env.app.state.task_scheduler._task_handles["t-bob"] = handle
    with env.db() as db:
        for owner in ("bob", "admin"):
            db.add(env.cdb.PushToken(owner=owner, token="x", platform="ios", device_id=owner))
        db.commit()
    _delete(env)
    assert stopped == ["s-bob"]
    assert research._active_tasks["r-bob"]["status"] == "cancelled"
    assert research._active_tasks["r-admin"]["status"] == "running"
    handle.cancel.assert_called_once()
    with env.db() as db:
        assert [t.owner for t in db.query(env.cdb.PushToken)] == ["admin"]


def test_work_is_not_held_back_without_accounts_or_with_an_unreadable_store(env, monkeypatch):
    from src.auth_helpers import owner_account_gone
    _delete(env)
    assert owner_account_gone("bob") and owner_account_gone("Bob")
    assert not owner_account_gone("admin") and not owner_account_gone(None)
    monkeypatch.setenv("AUTH_ENABLED", "false")
    assert not owner_account_gone("bob")
    monkeypatch.setenv("AUTH_ENABLED", "true")
    (env.tmp / "auth.json").write_text("{broken")
    assert not owner_account_gone("bob")


# --- data that follows a rename -------------------------------------------

def test_rename_takes_uploads_mail_documents_and_state_along(env):
    index = env.tmp / "up" / "uploads.json"
    index.write_text(json.dumps({
        "bob:h1": {"id": "1", "hash": "h1", "owner": "Bob"},
        "robert:h1": {"id": "2", "hash": "h1", "owner": "robert"},
        "admin:h1": {"id": "3", "hash": "h1", "owner": "admin"},
    }))
    _mail(env, "m", "bob")
    with sqlite3.connect(env.mail_db) as conn:
        conn.executemany("INSERT INTO email_summaries (message_id, owner, summary, created_at) VALUES (?, ?, ?, '')",
                         [("<1>", "bob", "new"), ("<1>", "robert", "old"), ("<2>", "admin", "a")])
    (env.tmp / "note_pings_bob.json").write_text("{}")

    assert env.client.put("/api/auth/users/bob/rename", json={"username": "Robert"}).status_code == 200

    rows = json.loads(index.read_text())
    assert {k: (v["id"], v["owner"]) for k, v in rows.items()} == {
        "robert:h1:1": ("1", "robert"), "robert:h1": ("2", "robert"), "admin:h1": ("3", "admin")}
    with sqlite3.connect(env.mail_db) as conn:
        assert conn.execute("SELECT owner FROM scheduled_emails").fetchall() == [("robert",)]
        assert set(conn.execute("SELECT message_id, owner FROM email_summaries")) == {("<1>", "robert"), ("<2>", "admin")}
    assert (env.tmp / "note_pings_robert.json").exists()
    env.app.state.personal_docs_manager.rag_manager.rename_owner.assert_called_once_with("bob", "robert")


def test_rag_rename_only_changes_the_owner():
    from src.rag_vector import VectorRAG
    rag = VectorRAG.__new__(VectorRAG)
    rag._healthy, rag._lanes = True, []
    rag._collection = MagicMock()
    rag._collection.get.return_value = {"ids": ["a"], "metadatas": [{"owner": "bob", "source": "/x"}]}
    assert rag.rename_owner("bob", "robert") == 1
    rag._collection.get.assert_called_once_with(where={"owner": "bob"}, include=["metadatas"])
    rag._collection.update.assert_called_once_with(ids=["a"], metadatas=[{"owner": "robert", "source": "/x"}])
