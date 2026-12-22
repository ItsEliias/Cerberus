"""Per-model settings: stored on the endpoint, applied to the right calls."""

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import core.database as cdb
import routes.model_routes as model_routes
from src import llm_core, model_context, model_settings as ms

OPENAI = "https://api.openai.com/v1"
CLAUDE = "https://api.anthropic.com"
OLLAMA = "http://localhost:11434"
VLLM = "http://10.0.0.5:8000/v1"


@pytest.fixture
def db(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    cdb.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(cdb, "SessionLocal", factory)
    monkeypatch.setattr(model_routes, "SessionLocal", factory)
    ms.invalidate()
    yield factory
    ms.invalidate()


def _endpoint(db, base_url, settings=None, ep_id="ep", enabled=True):
    session = db()
    session.add(cdb.ModelEndpoint(
        id=ep_id, name=ep_id, base_url=base_url, is_enabled=enabled,
        model_settings=json.dumps(settings) if settings else None,
    ))
    session.commit()
    session.close()
    ms.invalidate()


# ── Validation ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("bad", [
    {"reasoning_effort": "max"}, {"reasoning_effort": 3},
    {"context_length": 10}, {"context_length": "8192"}, {"context_length": True},
    {"context_length": 9_000_000}, {"native_tools": "yes"}, {"temperature": 1}, [],
])
def test_bad_settings_are_rejected(bad):
    with pytest.raises(ms.ModelSettingsError):
        ms.validate(bad, OPENAI)


def test_blank_means_automatic():
    assert ms.validate({"reasoning_effort": "", "context_length": None, "native_tools": ""}, OPENAI) == {}


def test_levels_depend_on_the_provider():
    assert ms.validate({"reasoning_effort": "max"}, CLAUDE) == {"reasoning_effort": "max"}
    with pytest.raises(ms.ModelSettingsError):
        ms.validate({"reasoning_effort": "minimal"}, CLAUDE)


@pytest.mark.parametrize("raw", [None, "", "not json", "[1]", '{"m": 3}'])
def test_malformed_storage_reads_as_none(raw):
    assert ms.parse(raw) == {}


# ── Matching a call to an endpoint ──────────────────────────────────────────

def test_settings_follow_every_url_form_of_the_endpoint(db):
    _endpoint(db, OLLAMA, {"qwen3": {"context_length": 8192}})
    for url in (OLLAMA, f"{OLLAMA}/api/chat", f"{OLLAMA}/v1/chat/completions"):
        assert ms.context_length(url, "qwen3") == 8192
    assert ms.for_call(f"{OLLAMA}/api/chat", "other") == {}
    assert ms.for_call("http://localhost:9999/v1/chat/completions", "qwen3") == {}


def test_disabled_endpoint_does_not_apply(db):
    _endpoint(db, VLLM, {"m": {"native_tools": True}}, enabled=False)
    assert ms.for_call(f"{VLLM}/chat/completions", "m") == {}


def test_disagreeing_endpoints_apply_neither(db):
    _endpoint(db, VLLM, {"m": {"context_length": 4096}}, "a")
    _endpoint(db, VLLM, {"m": {"context_length": 8192}}, "b")
    assert ms.for_call(f"{VLLM}/chat/completions", "m") == {}


# ── Request payloads ────────────────────────────────────────────────────────

def _apply(db, base, model, settings, payload=None, url=None):
    _endpoint(db, base, {model: settings})
    return ms.apply(payload or {}, url or base, model)


def test_each_provider_gets_its_own_field(db, monkeypatch):
    effort = {"reasoning_effort": "high"}
    monkeypatch.setattr(ms, "for_call", lambda url, model: effort)
    assert ms.apply({}, f"{OPENAI}/chat/completions", "gpt-5.2") == {"reasoning_effort": "high"}
    assert ms.apply({}, f"{CLAUDE}/v1/messages", "claude-opus-5") == {"output_config": effort_of("high")}
    assert ms.apply({}, "https://openrouter.ai/api/v1/chat/completions", "x") == {"reasoning": effort_of("high")}
    assert ms.apply({}, f"{OLLAMA}/api/chat", "qwen3") == {"think": True}
    assert ms.apply({}, f"{OLLAMA}/api/chat", "gpt-oss:20b") == {"think": "high"}


def effort_of(level):
    return {"effort": level}


def test_ollama_gets_the_context_window_and_can_turn_thinking_off(db):
    out = _apply(db, OLLAMA, "qwen3", {"context_length": 128000, "reasoning_effort": "none"},
                 {"options": {"temperature": 1}}, f"{OLLAMA}/api/chat")
    assert out == {"options": {"temperature": 1, "num_ctx": 128000}, "think": False}


def test_chosen_effort_replaces_the_default_that_disables_thinking(db):
    out = _apply(db, OLLAMA, "qwen3", {"reasoning_effort": "low"},
                 {"think": False}, f"{OLLAMA}/v1/chat/completions")
    assert out == {"reasoning_effort": "low"}


def test_openai_rejects_effort_with_tools_so_it_is_left_out(db):
    url = f"{OPENAI}/chat/completions"
    _endpoint(db, OPENAI, {m: {"reasoning_effort": "high"} for m in ("gpt-5.4", "gpt-5.2")})
    assert "reasoning_effort" not in ms.apply({"tools": [{}]}, url, "gpt-5.4")
    assert ms.apply({}, url, "gpt-5.4")["reasoning_effort"] == "high"
    assert ms.apply({"tools": [{}]}, url, "gpt-5.2")["reasoning_effort"] == "high"


def test_nothing_set_leaves_the_request_alone(db):
    _endpoint(db, OPENAI)
    assert ms.apply({"model": "m"}, f"{OPENAI}/chat/completions", "m") == {"model": "m"}


def test_context_setting_wins_over_detection(db, monkeypatch):
    monkeypatch.setattr(model_context, "_query_context_length", lambda *a: 32768)
    _endpoint(db, VLLM, {"m": {"context_length": 16384}})
    assert model_context.get_context_length(f"{VLLM}/chat/completions", "m") == 16384
    assert model_context.get_context_length(f"{VLLM}/chat/completions", "other") == 32768


def test_changed_setting_is_not_answered_from_the_old_cache(db):
    args = (f"{OPENAI}/chat/completions", "m", [{"role": "user", "content": "x"}], 1.0, 10)
    before = llm_core._get_cache_key(*args)
    _endpoint(db, OPENAI, {"m": {"reasoning_effort": "high"}})
    assert llm_core._get_cache_key(*args) != before


async def test_streamed_request_carries_the_setting(db, monkeypatch):
    sent = {}

    class _Client:
        def stream(self, method, url, **kw):
            sent.update(kw["json"])
            raise RuntimeError("stop here")

    _endpoint(db, VLLM, {"m": {"reasoning_effort": "low"}})
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: _Client())
    monkeypatch.setattr(llm_core, "_is_host_dead", lambda url: False)
    try:
        async for _ in llm_core.stream_llm(f"{VLLM}/chat/completions", "m", [{"role": "user", "content": "x"}]):
            pass
    except RuntimeError:
        pass
    assert sent["reasoning_effort"] == "low"


@pytest.mark.parametrize("model,sends", [
    ("claude-opus-5-6", False), ("claude-opus-4-8", False), ("claude-sonnet-5", False),
    ("claude-haiku-5-5", False), ("claude-fable-5-1", False),
    ("claude-opus-4-6", True), ("claude-sonnet-4-6", True), ("claude-haiku-4-5", True),
    ("claude-opus-4-20250514", True), ("claude-3-opus-20240229", True),
])
def test_temperature_is_left_out_for_claude_models_that_reject_it(model, sends):
    payload = llm_core._build_anthropic_payload(model, [{"role": "user", "content": "x"}], 0.3, 10)
    assert ("temperature" in payload) is sends


# ── Routes ──────────────────────────────────────────────────────────────────

@pytest.fixture
def client(db, monkeypatch):
    monkeypatch.setattr(model_routes, "require_admin", lambda request: None)
    app = FastAPI()
    app.include_router(model_routes.setup_model_routes(None))
    return TestClient(app)


def test_route_roundtrip_and_reset(client, db):
    _endpoint(db, CLAUDE)
    url = "/api/model-endpoints/ep/model-settings"
    r = client.put(url, json={"model": "claude-opus-5", "settings": {"reasoning_effort": "xhigh"}})
    assert r.status_code == 200
    body = client.get(url).json()
    assert body["models"] == {"claude-opus-5": {"reasoning_effort": "xhigh"}}
    assert "max" in body["effort_levels"]
    assert ms.for_call(f"{CLAUDE}/v1/messages", "claude-opus-5") == {"reasoning_effort": "xhigh"}

    assert client.put(url, json={"model": "claude-opus-5", "settings": {}}).status_code == 200
    assert client.get(url).json()["models"] == {}


def test_route_errors(client, db):
    _endpoint(db, CLAUDE)
    url = "/api/model-endpoints/{}/model-settings"
    assert client.get(url.format("nope")).status_code == 404
    assert client.put(url.format("ep"), json={"settings": {}}).status_code == 400
    r = client.put(url.format("ep"), json={"model": "m", "settings": {"reasoning_effort": "minimal"}})
    assert r.status_code == 400 and "reasoning_effort" in r.json()["detail"]
