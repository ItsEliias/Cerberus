"""Incognito ("Nobody") chats are never written down, and cleaning them up
can't take a real chat with it."""
import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import core.database as cdb
import core.models as models
import core.session_manager as sm_module
from core.models import ChatMessage
from core.session_manager import SessionManager
from src import session_actions


@pytest.fixture
def manager(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path}/t.db", connect_args={"check_same_thread": False})
    cdb.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False)
    import routes.session_routes as session_routes
    for module in (cdb, sm_module, session_routes):
        monkeypatch.setattr(module, "SessionLocal", factory)
    mgr = SessionManager()
    monkeypatch.setattr(models, "_SESSION_MANAGER_INSTANCE", mgr)
    yield mgr
    engine.dispose()


def _stored(sid):
    with cdb.SessionLocal() as db:
        return [m.content for m in db.query(cdb.ChatMessage).filter_by(session_id=sid).order_by(cdb.ChatMessage.timestamp)]


def _ids():
    with cdb.SessionLocal() as db:
        return {s.id for s in db.query(cdb.Session)}


def _make(manager, sid, name, owner="alice", idle_minutes=0, messages=()):
    manager.create_session(sid, name, "http://e/v1", "m", owner=owner)
    for text in messages:
        manager.sessions[sid].add_message(ChatMessage("user", text))
    past = cdb.utcnow_naive() - timedelta(minutes=idle_minutes)
    with cdb.SessionLocal() as db:
        db.query(cdb.Session).filter_by(id=sid).update({
            "created_at": past, "updated_at": past, "last_accessed": past,
            "last_message_at": past if messages else None,
        })
        db.commit()


def test_incognito_turns_stay_in_memory(manager):
    _make(manager, "s", "Nobody")
    sess = manager.get_session("s")
    sess.incognito = True
    sess.add_message(ChatMessage("user", "private question"))
    manager.add_message("s", ChatMessage("assistant", "private answer"))
    assert _stored("s") == []
    # The conversation still has its context.
    assert [m.content for m in manager.get_session("s").history] == ["private question", "private answer"]


def test_compacting_an_incognito_chat_does_not_store_it(manager):
    _make(manager, "s", "Nobody")
    sess = manager.get_session("s")
    sess.incognito = True
    sess.add_message(ChatMessage("user", "private"))
    assert manager.replace_messages("s", [ChatMessage("system", "summary of private")])
    assert _stored("s") == []
    assert [m.content for m in manager.get_session("s").history] == ["summary of private"]


def test_turning_incognito_off_saves_from_then_on(manager):
    _make(manager, "s", "Nobody")
    sess = manager.get_session("s")
    sess.incognito = True
    sess.add_message(ChatMessage("user", "private"))
    sess.incognito = False
    sess.add_message(ChatMessage("user", "keep this"))
    assert _stored("s") == ["keep this"]
    assert session_actions.purge_incognito_sessions(manager, startup=True) == 0


def test_purge_spares_a_real_chat_that_was_renamed_nobody(manager):
    _make(manager, "real", "Nobody", idle_minutes=600, messages=["important"])
    _make(manager, "real2", "Incognito", idle_minutes=600, messages=["important"])
    _make(manager, "ghost", "Nobody", idle_minutes=600)
    assert session_actions.purge_incognito_sessions(manager, startup=True) == 1
    assert _ids() == {"real", "real2"}
    assert _stored("real") == ["important"]


def test_purge_while_running_is_scoped_and_leaves_live_chats(manager, monkeypatch):
    from src import agent_runs
    _make(manager, "idle", "Nobody", idle_minutes=30)
    _make(manager, "live", "Nobody", idle_minutes=2)
    _make(manager, "running", "Nobody", idle_minutes=30)
    _make(manager, "bobs", "Nobody", owner="bob", idle_minutes=30)
    _make(manager, "unowned", "Nobody", owner=None, idle_minutes=30)
    monkeypatch.setattr(agent_runs, "is_active", lambda sid: sid == "running")
    assert session_actions.purge_incognito_sessions(manager, "alice") == 1
    assert _ids() == {"live", "running", "bobs", "unowned"}
    assert session_actions.purge_incognito_sessions(manager, None) == 1
    assert _ids() == {"live", "running", "bobs"}


def test_session_list_shows_a_kept_chat_and_hides_incognito_ones(manager):
    from routes.session_routes import setup_session_routes
    _make(manager, "real", "Nobody", idle_minutes=600, messages=["important"])
    _make(manager, "live", "Nobody")
    router = setup_session_routes(manager, {})
    # The router is shared, so take the route registered last, for this manager.
    endpoint = [r.endpoint for r in router.routes if r.path.endswith("/sessions") and "GET" in r.methods][-1]
    request = SimpleNamespace(state=SimpleNamespace(current_user="alice"), query_params={}, cookies={}, headers={})
    assert [s["id"] for s in endpoint(request)] == ["real"]
    assert "live" in _ids()


def test_tidying_does_not_delete_a_chat_named_incognito(manager):
    long_text = "a real conversation with plenty of words in it, " * 20
    _make(manager, "real", "Incognito", idle_minutes=600, messages=[long_text] * 6)
    asyncio.run(session_actions.run_auto_sort("alice", skip_llm=True))
    assert _ids() == {"real"}


@pytest.mark.parametrize("flag, expected", [("true", True), ("false", False), (None, False)])
def test_chat_route_marks_the_session_before_anything_is_stored(manager, monkeypatch, flag, expected):
    from routes import chat_routes
    _make(manager, "s", "Nobody")
    manager.get_session("s").incognito = not expected  # left over from the previous turn
    monkeypatch.setattr(chat_routes, "_verify_session_owner", lambda *a: None)
    seen = []

    def stop(sess, owner=None):
        seen.append(sess.incognito)
        raise HTTPException(418)
    monkeypatch.setattr(chat_routes, "_clear_orphaned_session_endpoint", stop)

    form = {"message": "hi", "session": "s"}
    if flag is not None:
        form["incognito"] = flag

    class Request:
        headers = {"content-type": "application/x-www-form-urlencoded"}
        state = SimpleNamespace(current_user="alice")

        async def form(self):
            return form

    router = chat_routes.setup_chat_routes(manager, None, None, None, None, None)
    endpoint = next(r.endpoint for r in router.routes if r.path == "/api/chat_stream")
    with pytest.raises(HTTPException) as err:
        asyncio.run(endpoint(Request()))
    assert err.value.status_code == 418
    assert seen == [expected]
