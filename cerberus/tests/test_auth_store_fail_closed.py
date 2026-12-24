"""An unreadable auth.json must never reopen first-run setup."""
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.auth import AuthManager


def _client(mgr):
    from routes.auth_routes import setup_auth_routes
    app = FastAPI()
    app.state.auth_manager = mgr
    app.include_router(setup_auth_routes(mgr))
    return TestClient(app)


def _seed(tmp_path):
    path = tmp_path / "auth.json"
    mgr = AuthManager(str(path))
    assert mgr.setup("owner", "owner-password")
    return path, mgr.create_session_trusted("owner")


@pytest.mark.parametrize("broken", ["", "{\"users\": {\"owner\"", "[]", "{\"users\": []}"])
def test_corrupt_store_keeps_setup_closed_and_is_not_overwritten(tmp_path, broken):
    path, _ = _seed(tmp_path)
    path.write_text(broken)

    mgr = AuthManager(str(path))
    assert mgr.is_configured is True
    resp = _client(mgr).post(
        "/api/auth/setup", json={"username": "intruder", "password": "intruder-password"}
    )
    assert resp.status_code == 400
    with pytest.raises(RuntimeError):
        mgr.create_user("intruder", "intruder-password", is_admin=True)
    with pytest.raises(RuntimeError):
        mgr.signup_enabled = True
    assert path.read_text() == broken


def test_repaired_store_is_picked_up_and_sessions_survive(tmp_path):
    path, token = _seed(tmp_path)
    good = path.read_text()
    path.write_text("{")
    mgr = AuthManager(str(path))
    assert mgr.validate_token(token) is False
    assert mgr.get_username_for_token(token) is None

    path.write_text(good)
    mgr._last_load_attempt -= 60
    assert mgr.is_configured
    assert mgr.verify_password("owner", "owner-password")
    # The signed-in browser was not logged out for good by the bad read.
    assert mgr.get_username_for_token(token) == "owner"


def test_fresh_install_still_offers_setup(tmp_path):
    mgr = AuthManager(str(tmp_path / "auth.json"))
    assert mgr.is_configured is False
    resp = _client(mgr).post(
        "/api/auth/setup", json={"username": "owner", "password": "owner-password"}
    )
    assert resp.status_code == 200
    assert json.loads((tmp_path / "auth.json").read_text())["users"]["owner"]["is_admin"] is True
