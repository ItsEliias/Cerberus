"""Which saved endpoint a task's raw endpoint URL belongs to.

A match decides which API key is attached to the request, so a URL that merely
contains another endpoint's base must not match, and signed-in non-admins may
only store URLs of endpoints they can see.
"""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import core.database as database
from core.database import CrewMember, ModelEndpoint, ScheduledTask
from src import endpoint_resolver
from src.endpoint_resolver import endpoint_url_matches

OPENAI = "https://api.openai.com/v1"


@pytest.fixture(autouse=True)
def _no_tailscale(monkeypatch):
    monkeypatch.setattr(endpoint_resolver, "resolve_url", lambda url: url)


@pytest.mark.parametrize("url", [
    OPENAI, OPENAI + "/", OPENAI + "/chat/completions", "https://API.openai.com:443/v1/chat/completions",
    "https://api.openai.com",
])
def test_matching_urls(url):
    assert endpoint_url_matches(url, OPENAI) is True


@pytest.mark.parametrize("url", [
    "https://evil.example/https://api.openai.com/v1",
    "https://evil.example/?u=https://api.openai.com/v1",
    "https://evil.example/#https://api.openai.com/v1",
    "https://api.openai.com@evil.example/v1",
    "https://api.openai.com.evil.example/v1",
    "https://api.openai.com:8443/v1",
    "http://api.openai.com/v1",
    "https://api.openai.com/v1x/chat/completions",
    "https", "https://", "h", "", None, "https://api.openai.com:port/v1",
])
def test_lookalike_urls_do_not_match(url):
    assert endpoint_url_matches(url, OPENAI) is False


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    database.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", Session)
    session = Session()
    session.add(ModelEndpoint(id="shared", name="OpenAI", base_url=OPENAI, api_key="sk-admin", is_enabled=True))
    session.add(ModelEndpoint(id="bob", name="Bob", base_url="https://bob.example/v1", api_key="sk-bob",
                              is_enabled=True, owner="bob"))
    session.commit()
    yield Session
    session.close()


def _headers_sent(monkeypatch, endpoint_url):
    """Headers the scheduler hands to the agent loop for a task by alice."""
    import src.agent_loop as agent_loop
    from src.task_scheduler import TaskScheduler
    seen = {}

    async def fake_loop(**kwargs):
        seen.update(kwargs)
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(agent_loop, "stream_agent_loop", fake_loop)
    task = SimpleNamespace(id="t", owner="alice", prompt="hi", max_steps=1, name="n", session_id="s",
                           output_target="session", crew_member_id=None, task_type="llm", action=None)
    scheduler = TaskScheduler.__new__(TaskScheduler)
    try:
        asyncio.run(scheduler._run_agent_loop(endpoint_url, "m", task, "s"))
    except Exception:
        assert seen, "the agent loop was never reached"
    assert seen["endpoint_url"] == endpoint_url
    return str(seen["headers"])


def test_task_does_not_send_another_endpoints_key(db, monkeypatch):
    assert "sk-admin" in _headers_sent(monkeypatch, OPENAI + "/chat/completions")
    assert "sk-" not in _headers_sent(monkeypatch, "https://evil.example/https://api.openai.com/v1")


def _request(user, admin=False):
    auth = SimpleNamespace(is_admin=lambda u: admin, is_configured=True)
    return SimpleNamespace(state=SimpleNamespace(current_user=user),
                           app=SimpleNamespace(state=SimpleNamespace(auth_manager=auth)))


def _endpoint(router, path, method):
    return next(r.endpoint for r in router.routes if r.path == path and method in r.methods)


@pytest.fixture
def update_task(db, monkeypatch):
    import core.auth
    from routes import task_routes
    monkeypatch.setattr(task_routes, "SessionLocal", db)
    monkeypatch.setattr(core.auth, "AuthManager", lambda: SimpleNamespace(
        is_configured=True, is_admin=lambda u: u == "admin"))
    with db() as session:
        for owner in ("alice", "admin"):
            session.add(ScheduledTask(id=owner, owner=owner, name="n", prompt="p", schedule="daily",
                                      endpoint_url="http://old.example/v1"))
        session.commit()
    router = task_routes.setup_task_routes(SimpleNamespace())
    handler = _endpoint(router, "/api/tasks/{task_id}", "PUT")
    return lambda user, url: asyncio.run(
        handler(_request(user), user, task_routes.TaskUpdate(endpoint_url=url)))


def test_task_endpoint_url_rules(update_task):
    for url in ("http://169.254.169.254/latest", "https://evil.example/https://api.openai.com/v1",
                "https://bob.example/v1"):  # another user's private endpoint
        with pytest.raises(HTTPException) as exc:
            update_task("alice", url)
        assert exc.value.status_code == 403
    assert update_task("alice", "http://old.example/v1")  # unchanged value still saves
    assert update_task("alice", OPENAI + "/chat/completions")
    assert update_task("alice", "")
    assert update_task("admin", "http://192.168.1.5:8000/v1")


def test_assistant_endpoint_url_rules(db, monkeypatch):
    from routes import assistant_routes
    monkeypatch.setattr(assistant_routes, "SessionLocal", db)
    with db() as session:
        session.add(CrewMember(id="c", owner="alice", name="Assistant", is_default_assistant=True))
        session.commit()
    router = assistant_routes.setup_assistant_routes(SimpleNamespace(ensure_assistant_defaults=lambda *a, **k: None))
    handler = _endpoint(router, "/api/assistant/settings", "PATCH")
    update = assistant_routes.AssistantSettingsUpdate
    with pytest.raises(HTTPException) as exc:
        asyncio.run(handler(update(endpoint_url="https://evil.example/https://api.openai.com/v1"), _request("alice")))
    assert exc.value.status_code == 403
    asyncio.run(handler(update(endpoint_url=OPENAI), _request("alice")))
    asyncio.run(handler(update(endpoint_url="http://192.168.1.5/v1"), _request("alice", admin=True)))
