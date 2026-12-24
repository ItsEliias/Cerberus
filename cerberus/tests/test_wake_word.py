"""Private wake word: which model the browser is told to load, and how it is served."""

import hashlib
import os
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.middleware import SecurityHeadersMiddleware
from routes.cerberus_os_routes import setup_cerberus_routes
from src import wake_word

ROOT = Path(__file__).resolve().parents[1]
MODEL_URL = "/api/cerberus/voice/wake-word/model"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(wake_word, "MODEL_DIR", tmp_path / "wakeword")
    monkeypatch.setenv("AUTH_ENABLED", "false")  # these routes need a signed-in user
    app = FastAPI()
    app.add_middleware(SecurityHeadersMiddleware)
    app.include_router(setup_cerberus_routes())
    return TestClient(app)


def _add(name, data=b"model"):
    wake_word.MODEL_DIR.mkdir(exist_ok=True)
    path = wake_word.MODEL_DIR / name
    path.write_bytes(data)
    return path


def test_the_built_in_phrase_needs_no_setup(client):
    info = client.get("/api/cerberus/voice/wake-word").json()
    assert info == {
        "custom": False,
        "phrase": "Hey Jarvis",
        "url": "/static/lib/wakeword/hey_jarvis.onnx",
    }
    model = ROOT / info["url"].lstrip("/")
    assert hashlib.sha256(model.read_bytes()).hexdigest() == (
        "8b554c50809888ac14f67fa21acc3bd85e58f5678ee4f2be5d0041f9a2e62843"
    )
    assert client.get(MODEL_URL).status_code == 404


def test_your_own_model_replaces_it_and_names_the_phrase(client):
    _add("hey_cerberus.onnx", b"my model")
    info = client.get("/api/cerberus/voice/wake-word").json()
    assert info == {"custom": True, "phrase": "Hey Cerberus", "url": MODEL_URL}
    res = client.get(info["url"])
    assert res.content == b"my model"
    assert res.headers["content-type"] == "application/octet-stream"


def test_only_real_models_in_the_folder_are_served(client, tmp_path, monkeypatch):
    secret = tmp_path / "secret"
    secret.write_text("hunter2")
    wake_word.MODEL_DIR.mkdir()
    os.symlink(secret, wake_word.MODEL_DIR / "hey_link.onnx")
    (wake_word.MODEL_DIR / "hey_folder.onnx").mkdir()
    _add("notes.txt")
    _add("hey <img>.onnx")
    _add("hey_empty.onnx", b"")
    monkeypatch.setattr(wake_word, "MAX_BYTES", 10)
    _add("hey_huge.onnx", b"x" * 11)
    assert client.get("/api/cerberus/voice/wake-word").json()["custom"] is False
    assert client.get(MODEL_URL).status_code == 404


def test_pages_may_run_webassembly_but_not_eval(client):
    csp = client.get("/api/cerberus/voice/wake-word").headers["Content-Security-Policy"]
    script = next(p for p in csp.split(";") if p.strip().startswith("script-src"))
    assert "'wasm-unsafe-eval'" in script
    assert "'unsafe-eval'" not in script
    assert "'unsafe-inline'" not in script


def test_the_app_serves_webassembly_with_its_own_type():
    source = (ROOT / "app.py").read_text(encoding="utf-8")
    assert 'mimetypes.add_type("application/wasm", ".wasm")' in source
