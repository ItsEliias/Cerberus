"""Research files are only read, changed or deleted inside the research folder."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

import routes.research_routes as rr

SID = "rp-link12345678"


@pytest.fixture
def env(tmp_path, monkeypatch):
    data = tmp_path / "deep_research"
    data.mkdir()
    monkeypatch.setattr(rr, "DEEP_RESEARCH_DIR", str(data))
    handler = MagicMock()
    handler._active_tasks = {}
    handler.get_result.return_value = None
    handler.get_sources.return_value = []
    router = rr.setup_research_routes(handler, session_manager=MagicMock())
    routes = {
        (method, r.path): r.endpoint
        for r in router.routes for method in getattr(r, "methods", ())
    }

    def call(method, path, **kw):
        request = SimpleNamespace(state=SimpleNamespace(current_user="alice"))
        return asyncio.run(routes[(method, path)](request=request, **kw))

    return data, call


READERS = [
    ("GET", "/api/research/detail/{session_id}"),
    ("GET", "/api/research/report/{session_id}"),
    ("GET", "/api/research/status/{session_id}"),
    ("POST", "/api/research/result-peek/{session_id}"),
    ("POST", "/api/research/spinoff/{session_id}"),
    ("DELETE", "/api/research/{session_id}"),
]


@pytest.fixture
def linked_outside(env, tmp_path):
    data, call = env
    target = tmp_path / "outside.json"
    target.write_text(json.dumps({"owner": "alice", "query": "q", "result": "private"}))
    (data / f"{SID}.json").symlink_to(target)
    return target, call


@pytest.mark.parametrize("method,path", READERS)
def test_link_out_of_the_folder_is_not_followed(linked_outside, method, path):
    target, call = linked_outside
    with pytest.raises(HTTPException) as exc:
        call(method, path, session_id=SID)
    assert exc.value.status_code == 404
    assert target.exists()


def test_archive_does_not_write_through_a_link(linked_outside):
    target, call = linked_outside
    before = target.read_text()
    with pytest.raises(HTTPException) as exc:
        call("POST", "/api/research/{session_id}/archive", session_id=SID, archived=True)
    assert exc.value.status_code == 404
    assert target.read_text() == before


def test_library_skips_links_out_of_the_folder(linked_outside):
    _target, call = linked_outside
    out = call("GET", "/api/research/library", search=None, sort="recent", limit=50, archived=False)
    assert out["total"] == 0


@pytest.mark.parametrize("bad", ["../escape", "/etc/passwd", "a/../b", "", "x.json", "a" * 129])
def test_bad_ids_are_rejected(env, bad):
    _data, call = env
    with pytest.raises(HTTPException) as exc:
        call("GET", "/api/research/detail/{session_id}", session_id=bad)
    assert exc.value.status_code == 400


def test_own_research_still_opens_lists_and_deletes(env):
    data, call = env
    (data / f"{SID}.json").write_text(json.dumps({"owner": "alice", "query": "mine"}))
    assert call("GET", "/api/research/detail/{session_id}", session_id=SID)["query"] == "mine"
    listed = call("GET", "/api/research/library", search=None, sort="recent", limit=50, archived=False)
    assert [r["id"] for r in listed["research"]] == [SID]
    assert call("DELETE", "/api/research/{session_id}", session_id=SID)["deleted"] is True
    assert not (data / f"{SID}.json").exists()
