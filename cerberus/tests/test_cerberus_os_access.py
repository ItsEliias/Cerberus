"""/api/cerberus holds one install's private data, so it is for its admin only."""
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

import routes.cerberus_os_routes as osr

ANY_USER = osr._ANY_SIGNED_IN_USER


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.delenv("LOCALHOST_BYPASS", raising=False)
    # Any handler that is reached must not touch the real data folder.
    monkeypatch.setattr(osr, "load_profile_bundle",
                        lambda: {"identity": {"name": "Cerberus"}, "profile": {"name": "Owner"}})
    app = FastAPI()
    app.state.auth_manager = SimpleNamespace(is_configured=True, is_admin=lambda u: u == "admin")
    router = osr.setup_cerberus_routes()
    app.include_router(router)
    app.state.router = router
    return app


class _As:
    """Stamps the identity the real auth middleware would have set."""

    def __init__(self, app, user, token=False):
        self.app, self.user, self.token = app, user, token

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            scope.setdefault("state", {}).update(current_user=self.user, api_token=self.token)
        await self.app(scope, receive, send)


def _client(app, user, token=False):
    transport = httpx.ASGITransport(app=_As(app, user, token), client=("203.0.113.7", 1))
    return httpx.AsyncClient(transport=transport, base_url="http://t")


def _endpoints(app):
    return [
        (method, route.path)
        for route in app.state.router.routes for method in route.methods
    ]


async def _status(client, method, path):
    url = path.replace("{", "").replace("}", "")
    return (await client.request(method, url)).status_code


async def test_other_accounts_are_refused_everywhere_else(app):
    endpoints = _endpoints(app)
    assert len(endpoints) > 50
    assert ANY_USER <= set(endpoints), "an open route was renamed"
    async with _client(app, "bob") as c:
        for method, path in endpoints:
            if (method, path) not in ANY_USER:
                assert await _status(c, method, path) == 403, (method, path)


async def test_api_tokens_are_refused_everywhere(app):
    async with _client(app, "api", token=True) as c:
        for method, path in _endpoints(app):
            assert await _status(c, method, path) == 403, (method, path)


async def test_no_identity_is_refused(app):
    async with _client(app, None) as c:
        for method, path in _endpoints(app):
            assert await _status(c, method, path) == 401, (method, path)


async def test_profile_hides_the_owners_details_from_others(app):
    async with _client(app, "admin") as c:
        assert (await c.get("/api/cerberus/profile")).json()["profile"] == {"name": "Owner"}
    async with _client(app, "bob") as c:
        assert (await c.get("/api/cerberus/profile")).json() == {
            "identity": {"name": "Cerberus"}, "profile": {},
        }


async def test_setup_wizard_is_only_offered_to_the_admin(app, monkeypatch):
    import src.cerberus_ce_workspace as ce

    monkeypatch.setattr(ce, "get_ce_setup_status",
                        lambda: {"ok": True, "shouldShowWizard": True, "needsSetup": True})
    async with _client(app, "admin") as c:
        assert (await c.get("/api/cerberus/setup/status")).json()["shouldShowWizard"] is True
    async with _client(app, "bob") as c:
        assert (await c.get("/api/cerberus/setup/status")).json()["shouldShowWizard"] is False


async def test_auth_off_keeps_full_access(app, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    async with _client(app, None) as c:
        assert (await c.get("/api/cerberus/profile")).json()["profile"] == {"name": "Owner"}


@pytest.mark.parametrize("kwargs", [{}, {"json": {}}, {"json": []}, {"json": {"confirm": True}}])
async def test_wipe_needs_an_explicit_confirmation(app, monkeypatch, kwargs):
    import src.cerberus_ce_wipe as wipe

    called = []
    monkeypatch.setattr(wipe, "wipe_all_personal_data", lambda: called.append(1) or {"ok": True})
    async with _client(app, "admin") as c:
        assert (await c.post("/api/cerberus/ce/wipe-personal-data", **kwargs)).status_code == 400
        assert called == []
        ok = await c.post("/api/cerberus/ce/wipe-personal-data", json={"confirm": "wipe"})
        assert ok.status_code == 200 and called == [1]


def test_home_screen_never_wipes_server_data():
    from pathlib import Path

    static = Path(__file__).resolve().parent.parent / "static"
    for path in [static / "app.js", *(static / "js").glob("*.js")]:
        assert "wipe-personal-data" not in path.read_text(encoding="utf-8"), path.name
