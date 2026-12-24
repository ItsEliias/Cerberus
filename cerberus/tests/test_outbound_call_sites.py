"""Every place that calls a user-, model- or content-supplied host must refuse a
name that turns to a blocked address by the time it connects (DNS rebinding).

A loopback server stands in for the metadata service: 127.0.0.1 is added to the
metadata list, up-front URL checks are told the URL is fine, and the server must
still never be contacted.
"""

import asyncio
import ipaddress
import socket

import pytest

from src import url_safety
from tests.helpers.outbound_sink import sink  # noqa: F401  (fixture)

@pytest.fixture
def blocked(monkeypatch, sink):
    monkeypatch.setattr(
        url_safety, "_METADATA_IPS", url_safety._METADATA_IPS | {ipaddress.ip_address("127.0.0.1")}
    )
    return sink


def _api_call(url, monkeypatch):
    from src import integrations
    monkeypatch.setattr(integrations, "_find_integration", lambda _id: {
        "id": "x", "name": "X", "base_url": url, "auth_type": "bearer", "api_key": "secret"})
    return asyncio.run(integrations.execute_api_call("x", "GET", "/items"))


def _reminder(channel):
    def call(url, monkeypatch):
        import src.integrations
        from routes import note_routes
        monkeypatch.setattr(src.integrations, "load_integrations", lambda: [
            {"id": "i", "preset": "ntfy", "enabled": True, "base_url": url, "api_key": "secret"}])
        return asyncio.run(note_routes.dispatch_reminder(
            "Title", "body", "", queue_browser=False, settings_override={
                "reminder_channel": channel, "reminder_llm_synthesis": False,
                "reminder_webhook_integration_id": "i",
                "reminder_webhook_payload_template": '{"t": "{{title}}"}',
            }))
    return call


def _carddav(url, monkeypatch):
    from routes import contacts_routes
    monkeypatch.setattr(contacts_routes, "check_outbound_url", lambda *a, **k: (True, "ok"))
    monkeypatch.setattr(contacts_routes, "_get_carddav_config",
                        lambda: {"url": url, "username": "u", "password": "p"})
    contacts_routes._fetch_contacts(force=True)
    contacts_routes._create_contact("A", "a@example.com")
    contacts_routes._delete_contact("uid")


def _embeddings(url, monkeypatch):
    from src.embeddings import EmbeddingClient
    return EmbeddingClient(url=url + "/v1/embeddings", model="m", api_key="secret")._client.post(url)


def _llm_async(url, monkeypatch):
    from src import llm_core
    monkeypatch.setattr(llm_core, "_http_client", None)
    monkeypatch.setattr(llm_core, "_is_host_dead", lambda url: False)
    return asyncio.run(llm_core.llm_call_async(
        url + "/v1/chat/completions", "m", [{"role": "user", "content": "rebind-async"}]))


def _llm_sync(url, monkeypatch):
    from src import llm_core
    return llm_core.llm_call(url + "/v1/chat/completions", "m", [{"role": "user", "content": "rebind"}])


def _ping_endpoint(url, monkeypatch):
    from routes import model_routes
    model_routes._ping_endpoint(url + "/v1", "secret", timeout=2)
    model_routes._probe_endpoint(url + "/v1", "secret", timeout=2)
    model_routes._probe_single_model(url + "/v1", "secret", "m", timeout=2)


def _gallery_result(url, monkeypatch):
    from routes import gallery_routes
    return asyncio.run(gallery_routes._fetch_result_image_b64(url + "/out.png"))


def _health(url, monkeypatch):
    from src import service_health
    return service_health._http_get(url)


def _searxng(url, monkeypatch):
    from services.search import providers
    monkeypatch.setattr(providers, "_get_search_instance", lambda: url)
    return providers.searxng_search_api("query")


CALL_SITES = {
    "integration api_call": _api_call,
    "reminder ntfy": _reminder("ntfy"),
    "reminder webhook": _reminder("webhook"),
    "carddav": _carddav,
    "embeddings": _embeddings,
    "llm async": _llm_async,
    "llm sync": _llm_sync,
    "endpoint probes": _ping_endpoint,
    "gallery result image": _gallery_result,
    "service health": _health,
    "searxng": _searxng,
}


@pytest.mark.parametrize("site", CALL_SITES)
def test_blocked_at_connect_time(site, blocked, monkeypatch):
    try:
        CALL_SITES[site](blocked.url, monkeypatch)
    except Exception:
        pass
    assert blocked.hits == []


@pytest.mark.parametrize("site", CALL_SITES)
def test_local_server_still_reached(site, sink, monkeypatch):
    """Local-first: the same call to a LAN or loopback server goes through. This
    also proves that the test above really exercises the call."""
    try:
        CALL_SITES[site](sink.url, monkeypatch)
    except Exception:
        pass
    assert sink.hits


# --- public-only call sites ---

def test_web_fetch_is_pinned(sink, monkeypatch):
    from services.search import content
    monkeypatch.setattr(content, "_public_http_url", lambda url: True)
    result = content.fetch_webpage_content(sink.url + "/unique-pinned-page")
    assert result["success"] is False
    assert sink.hits == []


@pytest.mark.parametrize("ip", ["100.101.102.103", "64:ff9b::7f00:1", "2002:c0a8:1::", "168.63.129.16"])
def test_web_fetch_refuses_shared_and_transition_addresses(ip, monkeypatch):
    from services.search import content
    monkeypatch.setattr(content, "_resolve_hostname_ips", lambda host: [ipaddress.ip_address(ip)])
    assert content._public_http_url("http://page.example/") is False


def test_web_fetch_body_is_bounded(sink, monkeypatch):
    from services.search import content
    seen = {}

    def fake(url, **kwargs):
        seen.update(kwargs)
        raise url_safety.ResponseTooLarge("response body is over the limit")

    monkeypatch.setattr(content, "_public_http_url", lambda url: True)
    monkeypatch.setattr(content, "safe_get", fake)
    result = content.fetch_webpage_content("http://page.example/huge-unique")
    assert result["success"] is False and "over the limit" in result["error"]
    assert seen["max_bytes"] == content.WEB_FETCH_MAX_BYTES and seen["block_private"] is True


def test_caldav_client_is_pinned(sink):
    pytest.importorskip("caldav")
    from src.caldav_sync import _build_dav_client
    client = _build_dav_client(sink.url + "/dav", "u", "p")
    client.timeout = 5
    for url in (sink.url + "/dav", f"http://127.0.0.1:{sink.port}/dav"):  # name, then a server-supplied IP href
        with pytest.raises(Exception):
            client.request(url, "PROPFIND", "")
    assert sink.hits == []


def test_caldav_metadata_addresses(monkeypatch):
    from src.caldav_sync import judge_caldav_address
    monkeypatch.setenv("CERBERUS_ALLOW_PRIVATE_CALDAV", "1")
    for ip in ("100.100.100.200", "fd00:ec2::254", "2002:a9fe:a9fe::", "169.254.169.254", "127.0.0.1"):
        assert judge_caldav_address(ipaddress.ip_address(ip)), ip
    for ip in ("192.168.1.9", "100.101.102.103", "fd12::1", "93.184.216.34"):
        assert judge_caldav_address(ipaddress.ip_address(ip)) is None, ip


def test_caldav_still_works_through_an_operator_proxy(sink, monkeypatch):
    pytest.importorskip("caldav")
    from src.caldav_sync import _build_dav_client
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:3128")
    resolver = _build_dav_client("http://calendar.example/dav", "u", "p").session.resolver
    args = (socket.AF_INET, socket.SOCK_STREAM)
    assert resolver.getaddrinfo("127.0.0.1", 3128, *args)
    with pytest.raises(ValueError):  # the exception is the proxy itself, not its host
        resolver.getaddrinfo("127.0.0.1", 22, *args)


def test_generated_image_url_gets_its_own_check(sink, monkeypatch):
    """The image API itself may be local; the URL it returns is judged again."""
    import httpx
    from src import ai_interaction

    api = httpx.MockTransport(lambda request: httpx.Response(200, json={"data": [{"url": sink.url + "/out.png"}]}))
    real_client = url_safety.image_http_client

    def client(*, timeout, model_endpoint=False):
        if model_endpoint:
            return httpx.AsyncClient(transport=api)
        return real_client(timeout=timeout)

    monkeypatch.setattr(ai_interaction, "image_http_client", client)
    monkeypatch.setattr(ai_interaction, "_resolve_model", lambda *a, **k: (
        "https://images.example/v1/chat/completions", "dall-e-3", {}))
    monkeypatch.setenv("IMAGE_BLOCK_PRIVATE_IPS", "true")
    result = asyncio.run(ai_interaction.do_generate_image("a cat\ndall-e-3"))
    assert "error" not in result
    assert not str(result["image_url"]).startswith("/api/generated-image")
    assert sink.hits == []
