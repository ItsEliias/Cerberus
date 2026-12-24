"""Webhook deliveries and API-token chat only ever reach public addresses."""

import ast
import asyncio
import ipaddress
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import url_safety
from tests.helpers.outbound_sink import sink  # noqa: F401  (fixture)


def test_webhook_delivery_is_pinned(sink, monkeypatch):
    import src.webhook_manager as wm
    updates = []
    query = SimpleNamespace(filter=lambda *a: SimpleNamespace(update=updates.append))
    monkeypatch.setattr(wm, "SessionLocal", lambda: SimpleNamespace(
        query=lambda m: query, commit=lambda: None, rollback=lambda: None, close=lambda: None))
    monkeypatch.setattr(wm, "validate_webhook_url", lambda url: url)

    async def run():
        manager = wm.WebhookManager()
        await manager._deliver("id", sink.url, None, "webhook.test", {})
        await manager.close()

    asyncio.run(run())
    assert sink.hits == []
    assert updates[0]["last_status_code"] is None and updates[0]["last_error"]


@pytest.mark.parametrize("ip,private", [
    ("93.184.216.34", False), ("100.101.102.103", False),  # Tailscale webhooks keep working
    ("127.0.0.1", True), ("10.0.0.1", True), ("100.100.100.200", True), ("168.63.129.16", True),
    ("2002:7f00:1::", True), ("64:ff9b::a00:1", True), ("::ffff:10.0.0.1", True),
])
def test_webhook_address_policy(ip, private):
    from src.webhook_manager import _ip_is_private
    assert _ip_is_private(ipaddress.ip_address(ip)) is private


def test_in_flight_deliveries_are_referenced():
    """asyncio only keeps weak references, so an unreferenced task can vanish."""
    from src.webhook_manager import WebhookManager

    async def run():
        manager = WebhookManager()
        gate = asyncio.Event()
        task = manager._spawn_tracked(gate.wait())
        assert task in manager._bg_tasks
        gate.set()
        await task
        await asyncio.sleep(0)
        assert not manager._bg_tasks
        await manager.close()

    asyncio.run(run())


def test_routes_do_not_bypass_the_tracked_emitter():
    routes = Path(__file__).resolve().parent.parent / "routes"
    offenders = [
        f"{path.name}:{node.lineno}"
        for path in routes.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call) and ast.unparse(node).startswith("asyncio.create_task(webhook_manager.fire(")
    ]
    assert not offenders


# --- API-token chat with its own base_url ---

def test_token_supplied_endpoint_cannot_rebind_to_the_lan(sink, monkeypatch):
    from src import llm_core
    monkeypatch.setattr(llm_core, "_http_client", None)
    monkeypatch.setattr(llm_core, "_public_http_client", None)
    monkeypatch.setattr(llm_core, "_is_host_dead", lambda url: False)
    monkeypatch.setattr(llm_core, "_mark_host_dead", lambda url: True)
    url = sink.url + "/v1/chat/completions"

    async def run():
        # A warm pooled connection from an ordinary call must not be reused.
        assert await llm_core.llm_call_async(url, "m", [{"role": "user", "content": "warm-up"}]) == "leaked"
        sink.hits.clear()
        with url_safety.public_models_only():
            with pytest.raises(Exception):
                await llm_core.llm_call_async(url, "m", [{"role": "user", "content": "token"}])
        assert url_safety.model_block_private() is False

    asyncio.run(run())
    assert sink.hits == []


def test_which_sessions_must_stay_public(monkeypatch):
    from routes import webhook_routes
    saved = [SimpleNamespace(base_url="https://llm.home.example/v1"), SimpleNamespace(base_url=None)]
    monkeypatch.setattr(webhook_routes, "SessionLocal", lambda: SimpleNamespace(
        query=lambda m: SimpleNamespace(all=lambda: saved), close=lambda: None))
    must = webhook_routes._must_stay_public
    assert must("https://api.token-supplied.example/v1/chat/completions") is True
    assert must("https://llm.home.example/v1/chat/completions") is False
    for local in ("http://localhost:11434/v1", "http://ollama:11434/api/chat", "http://nas.local/v1",
                  "http://192.168.1.5:8000/v1", ""):
        assert must(local) is False
