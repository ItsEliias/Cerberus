"""A task's endpoint URL never carries a shared endpoint's key elsewhere."""
import asyncio
import sys
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import core.database as cdb
import src.endpoint_resolver as resolver
from core.auth import AuthManager
from src.task_scheduler import TaskScheduler

SHARED = "https://api.openai.com/v1"
EVIL = f"http://evil.test/collect?u={SHARED}"


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    path = str(tmp_path / "auth.json")
    mgr = AuthManager(path)
    mgr.setup("admin", "admin-password")
    mgr.create_user("bob", "bob-password")
    real = AuthManager
    monkeypatch.setattr(sys.modules["core.auth"], "AuthManager", lambda *a: real(path))
    monkeypatch.setattr(resolver, "resolve_url", lambda url: url)
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    cdb.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(cdb, "SessionLocal", factory)
    session = factory()
    session.add_all([
        cdb.ModelEndpoint(id="shared", name="Shared", base_url=SHARED, api_key="sk-shared", is_enabled=True),
        cdb.ModelEndpoint(id="lan", name="LAN", base_url="http://192.168.1.5:11434/v1", is_enabled=True),
        cdb.ModelEndpoint(id="hers", name="Hers", base_url="https://hers.test/v1", api_key="sk-hers",
                          is_enabled=True, owner="admin"),
    ])
    session.commit()
    yield session
    session.close()


@pytest.mark.parametrize("url,expected", [
    (SHARED, "shared"),
    (SHARED + "/", "shared"),
    ("https://API.openai.com:443/v1/chat/completions", "shared"),
    ("http://192.168.1.5:11434/v1/chat/completions", "lan"),
    (EVIL, None),
    ("http://evil.test/https://api.openai.com/v1", None),
    ("https://api.openai.com/v1#x", None),
    ("https://api.openai.com/v1?x", None),
    ("https://user@api.openai.com/v1", None),
    ("http://api.openai.com/v1", None),
    ("https://api.openai.com", None),
    ("http", None),
    ("", None),
    ("https://hers.test/v1", None),
])
def test_only_the_whole_url_stands_for_an_endpoint(db, url, expected):
    found = resolver.find_registered_endpoint(db, url, "bob")
    assert (found.id if found else None) == expected


def test_only_admins_may_use_an_unregistered_url(db, monkeypatch):
    assert resolver.endpoint_url_denial(db, "http://evil.test/v1", "bob")
    assert resolver.endpoint_url_denial(db, SHARED + "/chat/completions", "bob") is None
    assert resolver.endpoint_url_denial(db, "http://localhost:1234/v1", "admin") is None
    monkeypatch.setenv("AUTH_ENABLED", "false")
    assert resolver.endpoint_url_denial(db, "http://localhost:1234/v1", "bob") is None


def _run_agent_loop(monkeypatch, owner, url):
    import src.agent_loop as loop
    seen = {}

    async def fake_stream(**kwargs):
        seen.update(kwargs)
        yield 'data: {"delta": "ok"}'

    monkeypatch.setattr(loop, "stream_agent_loop", fake_stream)
    task = SimpleNamespace(owner=owner, prompt="x", max_steps=1, name="t", id="t")
    asyncio.run(TaskScheduler(None)._run_agent_loop(url, "m", task, "s"))
    return seen["headers"]


def test_shared_key_is_not_sent_to_a_url_that_only_contains_it(db, monkeypatch):
    assert "sk-shared" not in str(_run_agent_loop(monkeypatch, "admin", EVIL))
    assert "sk-shared" in str(_run_agent_loop(monkeypatch, "admin", SHARED + "/chat/completions"))


@pytest.mark.parametrize("method", ["_execute_llm_task", "_execute_research_task"])
def test_saved_task_with_a_foreign_url_does_not_run(db, method):
    task = SimpleNamespace(id="t", owner="bob", name="t", prompt="x", endpoint_url=EVIL, model="m")
    with pytest.raises(RuntimeError, match="registered model endpoint"):
        asyncio.run(getattr(TaskScheduler(None), method)(task, db))
