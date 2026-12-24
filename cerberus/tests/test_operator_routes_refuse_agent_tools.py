"""Vault, backup and API token routes are for people, not for agent tools."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import core.database as cdb
from core.middleware import INTERNAL_TOOL_HEADER, INTERNAL_TOOL_TOKEN


@pytest.fixture
def client(monkeypatch):
    from routes.api_token_routes import setup_api_token_routes
    from routes.backup_routes import setup_backup_routes
    from routes.vault_routes import setup_vault_routes

    monkeypatch.setenv("AUTH_ENABLED", "true")
    # Never touch real files, even when the guard under test is missing.
    monkeypatch.setattr("routes.backup_routes.save_settings", lambda *a: None)
    monkeypatch.setattr("routes.backup_routes.save_features", lambda *a: None)
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    cdb.Base.metadata.create_all(engine)
    monkeypatch.setattr(cdb, "SessionLocal", sessionmaker(bind=engine))

    app = FastAPI()
    app.state.auth_manager = SimpleNamespace(
        is_configured=True, users={"ann": {}, "ben": {}}, is_admin=lambda u: u in ("ann", "ben"),
    )

    @app.middleware("http")
    async def who(request, call_next):
        request.state.current_user = request.headers.get("x-test-user", "ann")
        return await call_next(request)

    for router in (setup_api_token_routes(), setup_backup_routes(MagicMock(), MagicMock(), MagicMock()),
                   setup_vault_routes()):
        app.include_router(router)
    return TestClient(app)


@pytest.mark.parametrize("method,path", [
    ("GET", "/api/export"), ("POST", "/api/import"),
    ("GET", "/api/tokens"), ("POST", "/api/tokens"),
    ("GET", "/api/vault/config"), ("POST", "/api/vault/unlock"),
])
@pytest.mark.parametrize("user", ["ann", "internal-tool"])  # attributed to an admin, or to nobody
def test_tool_loopback_is_refused(client, method, path, user):
    headers = {INTERNAL_TOOL_HEADER: INTERNAL_TOOL_TOKEN, "x-test-user": user}
    resp = client.request(method, path, headers=headers, json={"master_password": "x"})
    assert resp.status_code == 403
    assert "from chat" in resp.json()["detail"]


def test_admin_browser_still_manages_tokens(client):
    made = client.post("/api/tokens", data={"name": "phone"}).json()
    assert made["owner"] == "ann" and made["token"].startswith("ody_")
    listed = client.get("/api/tokens").json()
    assert [t["id"] for t in listed] == [made["id"]]


def test_only_the_owner_can_change_a_token_but_any_admin_can_revoke_it(client):
    tid = client.post("/api/tokens", data={"name": "phone"}).json()["id"]
    ben = {"x-test-user": "ben"}
    assert client.patch(f"/api/tokens/{tid}", json={"scopes": ["email:send"]}, headers=ben).status_code == 403
    assert client.get("/api/tokens").json()[0]["scopes"] == ["chat"]
    assert client.patch(f"/api/tokens/{tid}", json={"name": "tablet"}).json()["name"] == "tablet"
    for body in ("[]", "null", "3"):
        resp = client.patch(f"/api/tokens/{tid}", content=body, headers={"content-type": "application/json"})
        assert resp.status_code == 200 and resp.json()["scopes"] == ["chat"]
    assert client.delete(f"/api/tokens/{tid}", headers=ben).status_code == 200
