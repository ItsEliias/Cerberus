"""Invalid truncation requests must leave saved chat history intact."""
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import routes.history_routes as history


class _Manager:
    def __init__(self):
        self.calls = []

    def truncate_messages(self, session_id, keep_count):
        self.calls.append(keep_count)
        return True


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(history, "_verify_session_owner", lambda request, sid: None)
    manager = _Manager()
    app = FastAPI()
    app.include_router(history.setup_history_routes(manager))
    with TestClient(app) as c:
        yield c, manager


@pytest.mark.parametrize("payload", [
    {}, {"unrelated": 1}, {"keep_count": None}, {"keep_count": False}, {"keep_count": True},
    {"keep_count": 1.9}, {"keep_count": -1}, {"keep_count": "bad"}, {"keep_count": ""},
    {"keep_count": "-1"}, {"keep_count": []}, {"keep_count": {}}, [], None, "two", 2,
])
def test_invalid_count_deletes_nothing(client, payload):
    c, manager = client
    r = c.post("/api/session/s/truncate", content=json.dumps(payload))
    assert r.status_code == 400
    assert manager.calls == []


def test_malformed_json_deletes_nothing(client):
    c, manager = client
    assert c.post("/api/session/s/truncate", content="{").status_code == 400
    assert manager.calls == []


@pytest.mark.parametrize("count,expected", [(0, 0), (2, 2), ("2", 2)])
def test_explicit_count_still_works(client, count, expected):
    c, manager = client
    assert c.post("/api/session/s/truncate", json={"keep_count": count}).status_code == 200
    assert manager.calls == [expected]
