"""Very long chats and messages must be cut down or refused cheaply."""
import time
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import routes.chat_routes as chat_routes
from src.context_compactor import trim_for_context
from src.model_context import estimate_tokens


def _chat(count):
    return ([{"role": "system", "content": "be kind"}]
            + [{"role": "user", "content": f"message {i}"} for i in range(count)])


def test_trimming_a_very_long_chat_is_fast():
    start = time.perf_counter()
    trimmed = trim_for_context(_chat(8000), 1024)
    assert time.perf_counter() - start < 1.0
    assert trimmed[0]["content"] == "be kind"
    assert trimmed[-1]["content"] == "message 7999"


def test_trimming_keeps_as_many_recent_messages_as_fit():
    messages = _chat(200)
    trimmed = trim_for_context(messages, 1024)
    kept = trimmed[1:]
    assert kept == messages[-len(kept):]
    assert estimate_tokens(trimmed) <= 512
    assert estimate_tokens([messages[0]] + messages[-len(kept) - 1:]) > 512


def test_extra_system_messages_come_back_in_order_while_they_fit():
    extras = [{"role": "system", "content": c * 1000} for c in "abc"]
    messages = [{"role": "system", "content": "main"}] + extras + [{"role": "user", "content": "hi"}]
    trimmed = trim_for_context(messages, 512 + 650)
    assert [m["content"][0] for m in trimmed] == ["m", "a", "b", "h"]


@pytest.fixture
def client(monkeypatch):
    scanned = []

    def classify(message):
        scanned.append(message)
        return None

    monkeypatch.setattr(chat_routes, "_classify_tool_intent", classify)
    app = FastAPI()
    app.include_router(chat_routes.setup_chat_routes(*[MagicMock() for _ in range(6)]))
    client = TestClient(app, raise_server_exceptions=False)
    client.scanned = scanned
    return client


def test_an_oversized_message_is_refused_before_it_is_scanned(client):
    answer = client.post("/api/chat_stream", data={"message": "a" * 50001, "session": "s"})
    assert answer.status_code == 400
    assert "maximum length" in answer.text
    assert client.scanned == []


def test_a_message_at_the_limit_is_still_looked_at(client):
    client.post("/api/chat_stream", data={"message": "  " + "a" * 50000 + "\n", "session": "s"})
    assert client.scanned == ["a" * 50000]
