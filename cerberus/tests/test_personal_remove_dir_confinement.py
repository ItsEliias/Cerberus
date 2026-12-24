"""Removing a directory from the personal index is confined.

The raw query parameter used to go straight to the vector store's prefix
delete, so ``directory=/`` dropped every user's indexed chunks.
"""
import asyncio

import pytest
from fastapi import HTTPException

from routes import personal_routes


class _Docs:
    def __init__(self, tracked):
        self.tracked = list(tracked)
        self.removed = []

    def get_indexed_directories(self):
        return list(self.tracked)

    def remove_directory(self, directory):
        self.removed.append(directory)


class _RAG:
    def __init__(self):
        self.removed = []

    def remove_directory(self, directory):
        self.removed.append(directory)


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "personal_docs"
    (root / "work").mkdir(parents=True)
    uploads = tmp_path / "personal_uploads" / "alice"
    uploads.mkdir(parents=True)
    docs, rag = _Docs([str(uploads)]), _RAG()
    monkeypatch.setattr(personal_routes, "PERSONAL_DIR", str(root))
    monkeypatch.setattr(personal_routes, "get_rag_manager", lambda: rag)
    router = personal_routes.setup_personal_routes(docs, None, True)
    endpoint = next(r.endpoint for r in router.routes if r.path == "/api/personal/remove_directory")

    def call(directory):
        return asyncio.run(endpoint(directory=directory, owner="alice", _admin=None))

    return root, uploads, docs, rag, call


@pytest.mark.parametrize("directory", ["/", "..", "../personal_uploads", "/etc"])
def test_refuses_untracked_path_outside_personal_dir(env, directory):
    _root, _uploads, docs, rag, call = env
    with pytest.raises(HTTPException) as exc:
        call(directory)
    assert exc.value.status_code == 403
    assert docs.removed == [] and rag.removed == []


def test_refuses_parent_of_a_tracked_directory(env):
    _root, uploads, docs, rag, call = env
    with pytest.raises(HTTPException) as exc:
        call(str(uploads.parent))
    assert exc.value.status_code == 403
    assert rag.removed == []


def test_removes_directory_inside_personal_dir(env):
    root, _uploads, docs, rag, call = env
    assert call("work")["success"] is True
    assert docs.removed == rag.removed == [str((root / "work").resolve())]


def test_tracked_upload_directory_stays_removable(env):
    _root, uploads, docs, rag, call = env
    assert call(str(uploads))["success"] is True
    assert docs.removed == rag.removed == [str(uploads)]
