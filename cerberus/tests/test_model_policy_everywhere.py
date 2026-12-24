"""An account's model limits and agent privileges hold on every route that
lets it pick a model, not only in chat."""
import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import core.database as cdb
from core.auth import AuthManager
from src import model_policy


@pytest.fixture
def env(tmp_path, monkeypatch):
    """bob may use only cheap-mini; one shared endpoint also serves big-model."""
    monkeypatch.setenv("AUTH_ENABLED", "true")
    path = str(tmp_path / "auth.json")
    mgr = AuthManager(path)
    mgr.setup("admin", "admin-password")
    mgr.create_user("bob", "bob-password")
    mgr.set_privileges("bob", {"allowed_models": ["cheap-mini"]})
    real = AuthManager
    monkeypatch.setattr(sys.modules["core.auth"], "AuthManager", lambda *a: real(path))

    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    cdb.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    import routes.cerberus_agent_routes as agents
    import routes.cerberus_agent_thread_routes as threads
    import routes.chat_helpers as chat_helpers
    import routes.compare_routes as compare
    import routes.conference_room_routes as rooms
    import routes.task_routes as tasks
    import src.database as sdb
    import src.endpoint_resolver as resolver
    for mod in (cdb, sdb, agents, threads, chat_helpers, compare, rooms, tasks, resolver):
        monkeypatch.setattr(mod, "SessionLocal", factory)
    with factory() as db:
        db.add(cdb.ModelEndpoint(
            id="shared", name="Shared", base_url="http://llm.test/v1", api_key="sk-shared",
            is_enabled=True, model_type="llm", cached_models='["big-model", "cheap-mini"]',
        ))
        for owner in ("bob", "admin"):
            db.add(cdb.CerberusAgent(id=f"a-{owner}", owner=owner, name="A", model_alias="big", system_prompt=""))
            db.add(cdb.ConferenceRoom(id=f"r-{owner}", owner=owner, name="r", participant_ids=f'["a-{owner}"]'))
        db.commit()

    app = FastAPI()
    app.state.auth_manager = mgr

    @app.middleware("http")
    async def who(request, call_next):
        request.state.current_user = request.headers.get("x-user", "bob")
        return await call_next(request)

    from routes.research_routes import setup_research_routes
    research = MagicMock()
    for router in (compare.setup_compare_routes(MagicMock()), setup_research_routes(research),
                   tasks.setup_task_routes(MagicMock()), agents.setup_cerberus_agent_routes(),
                   threads.setup_agent_thread_routes(), rooms.setup_conference_room_routes()):
        app.include_router(router)
    return SimpleNamespace(client=TestClient(app), mgr=mgr, db=factory, research=research,
                           agents=agents, resolver=resolver)


TASK = {"name": "t", "prompt": "do x", "task_type": "llm", "trigger_type": "webhook"}


@pytest.mark.parametrize("model,status", [("big-model", 403), (" Cheap-Mini ", 200)])
def test_routes_that_take_a_model(env, model, status):
    c = env.client
    got = {
        "research": c.post("/api/research/start", json={"query": "q", "endpoint_id": "shared", "model": model}).status_code,
        "task": c.post("/api/tasks", json={**TASK, "model": model}).status_code,
        "compare": c.post("/api/compare/start", data={
            "prompt": "x", "model_a": "cheap-mini", "model_b": model,
            "endpoint_a_id": "shared", "endpoint_b_id": "shared"}).status_code,
    }
    assert got == {k: status for k in got}
    assert env.research.start_research.called is (status == 200)


def test_editing_a_task_is_held_to_the_same_limit(env):
    tid = env.client.post("/api/tasks", json=TASK).json()["id"]
    assert env.client.put(f"/api/tasks/{tid}", json={"model": "big-model"}).status_code == 403
    assert env.client.put(f"/api/tasks/{tid}", json={"model": "cheap-mini"}).status_code == 200


def test_admin_is_not_limited(env):
    resp = env.client.post("/api/tasks", json={**TASK, "model": "big-model"}, headers={"x-user": "admin"})
    assert resp.status_code == 200
    assert env.agents._resolve_agent_endpoint("big", "admin")[1] == "big-model"


def test_agent_never_resolves_to_a_blocked_model(env, monkeypatch):
    assert env.agents._resolve_agent_endpoint("cheap", "bob")[1] == "cheap-mini"
    monkeypatch.setattr(env.resolver, "resolve_endpoint", lambda *a, **k: ("http://x", "big-model", {}))
    assert env.agents._resolve_agent_endpoint("big", "bob") == (None, None, None)
    assert env.agents._resolve_agent_endpoint("default", "bob") == (None, None, None)


@pytest.mark.parametrize("path,body", [
    ("/api/agents/a-bob/invoke", {"prompt": "hi"}),
    ("/api/agents/a-bob/thread/send", {"message": "hi"}),
    ("/api/rooms/r-bob/send", {"message": "hi"}),
    ("/api/rooms/r-bob/continue", None),
])
def test_agent_routes_honour_privileges_and_the_daily_cap(env, path, body):
    env.mgr.set_privileges("bob", {"can_use_agent": False})
    assert env.client.post(path, json=body).status_code == 403
    env.mgr.set_privileges("bob", {"can_use_agent": True, "block_all_models": True})
    assert env.client.post(path, json=body).status_code == 403
    env.mgr.set_privileges("bob", {"block_all_models": False, "max_messages_per_day": 2})
    with env.db() as db:
        db.add(cdb.AgentThread(id="t", agent_id="a-bob", owner="bob"))
        db.add(cdb.AgentMessage(id="m1", thread_id="t", role="user", content="1"))
        db.add(cdb.RoomMessage(id="m2", room_id="r-bob", role="user", content="2"))
        db.commit()
    assert env.client.post(path, json=body).status_code == 429


@pytest.mark.parametrize("tool,content", [
    ("do_chat_with_model", "big-model\nhello"),
    ("do_ask_teacher", "big-model\nhelp"),
    ("do_second_opinion", "big-model\nfocus"),
    ("do_pipeline", '{"steps": [{"model": "big-model", "instruction": "x"}]}'),
    ("do_create_session", "name\nbig-model"),
])
def test_model_tools(env, monkeypatch, tool, content):
    import src.ai_interaction as ai
    llm = AsyncMock(return_value="answer")
    monkeypatch.setattr("src.llm_core.llm_call_async", llm)
    monkeypatch.setattr(ai, "_session_manager", MagicMock())
    monkeypatch.setattr(ai, "_resolve_model", lambda spec, owner=None: ("http://llm.test/v1", "big-model", {}))
    result = asyncio.run(getattr(ai, tool)(content, owner="bob"))
    assert "not allowed" in result["error"]
    assert not llm.called


def test_own_default_and_fallback_picks_cannot_step_around_the_limit(env, monkeypatch):
    prefs = {"default_endpoint_id": "shared", "default_model": "big-model",
             "default_model_fallbacks": [{"endpoint_id": "shared", "model": "big-model"},
                                         {"endpoint_id": "shared", "model": "cheap-mini"}]}
    monkeypatch.setattr("routes.prefs_routes._load_for_user", lambda user: prefs if user in ("bob", "admin") else {})
    monkeypatch.setattr("src.settings.load_settings", lambda: {})
    assert env.resolver.resolve_endpoint("default", owner="bob")[1] is None
    assert env.resolver.resolve_endpoint("default", owner="admin")[1] == "big-model"
    assert [m for _, m, _ in env.resolver.resolve_chat_fallback_candidates("bob")] == ["cheap-mini"]
    assert [m for _, m, _ in env.resolver.resolve_chat_fallback_candidates("admin")] == ["big-model", "cheap-mini"]
    prefs["default_model"] = "cheap-mini"
    assert env.resolver.resolve_endpoint("default", owner="bob")[1] == "cheap-mini"


def test_no_limit_without_accounts(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    assert model_policy.model_denial("bob", "anything") is None
    assert model_policy.model_denial(None, "anything") is None
