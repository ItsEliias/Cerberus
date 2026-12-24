import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.auth import AuthManager


@pytest.mark.parametrize("setting,base,proto,secure", [
    (None, "https://host", None, True),
    (None, "http://host", None, False),
    (None, "http://host", "https", True),         # tailscale serve, cloudflared
    (None, "http://host", "https, http", True),   # chained proxies
    (None, "http://host", "http", False),
    ("", "https://host", None, True),             # what docker-compose passes when unset
    ("true", "http://host", None, True),
    ("false", "https://host", "https", False),
])
def test_cookie_secure_flag(tmp_path, monkeypatch, setting, base, proto, secure):
    from routes.auth_routes import setup_auth_routes

    if setting is None:
        monkeypatch.delenv("SECURE_COOKIES", raising=False)
    else:
        monkeypatch.setenv("SECURE_COOKIES", setting)
    mgr = AuthManager(str(tmp_path / "auth.json"))
    mgr.setup("owner", "owner-password")
    app = FastAPI()
    app.include_router(setup_auth_routes(mgr))
    resp = TestClient(app, base_url=base).post(
        "/api/auth/login", json={"username": "owner", "password": "owner-password"},
        headers={"X-Forwarded-Proto": proto} if proto else {},
    )
    cookie = resp.headers["set-cookie"].lower()
    assert ("secure" in cookie) is secure
    assert "httponly" in cookie and "samesite=lax" in cookie
