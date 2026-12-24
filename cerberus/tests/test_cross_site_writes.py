"""Another website cannot make the browser change things in Cerberus."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.middleware import RejectCrossSiteWrites

EVIL = {"sec-fetch-site": "cross-site", "origin": "https://evil.test"}
HOOK = "/api/tasks/t1/webhook/s3cret"


def _client(*allowed):
    app = FastAPI()

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    def anything(path: str):
        return {"ok": True}

    app.add_middleware(RejectCrossSiteWrites, allowed_origins=allowed)
    return TestClient(app)


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_cross_site_writes_are_refused(method):
    c = _client("http://localhost", "")
    assert c.request(method, "/api/shell/exec", headers=EVIL).status_code == 403
    # A sandboxed frame has the origin "null".
    assert c.request(method, "/api/shell/exec", headers={**EVIL, "origin": "null"}).status_code == 403
    assert c.request(method, "/api/shell/exec", headers={"sec-fetch-site": "cross-site"}).status_code == 403
    assert c.request(method, HOOK + "/more", headers=EVIL).status_code == 403
    assert c.request(method, "/api/x", headers={**EVIL, "authorization": "Basic x"}).status_code == 403


@pytest.mark.parametrize("headers", [
    {},                                                     # curl, integrations
    {"origin": "http://100.64.0.9:7000"},                   # plain-http LAN or Tailscale browser
    {"sec-fetch-site": "same-origin"},                      # the app, directly or behind a proxy
    {"sec-fetch-site": "same-site"},                        # another port or subdomain of the owner's
    {"sec-fetch-site": "none"},                             # typed by the person
    {**EVIL, "authorization": "Bearer ody_abc"},            # API-token client
    {**EVIL, "origin": "https://deck.test"},                # ALLOWED_ORIGINS entry
])
def test_ordinary_clients_are_unaffected(headers):
    assert _client("http://localhost", "https://deck.test/").post("/api/x", headers=headers).status_code == 200


def test_reads_webhooks_and_an_open_cors_setting_still_work():
    c = _client()
    assert c.get("/api/x", headers=EVIL).status_code == 200
    assert c.post(HOOK, headers=EVIL).status_code == 200
    assert _client("*").post("/api/x", headers=EVIL).status_code == 200
