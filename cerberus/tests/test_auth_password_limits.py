"""bcrypt 5 rejects passwords over 72 bytes that older versions cut silently.

The hashes are synthetic: fixed test salt, cost 4, historical truncation.
"""
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core import auth as auth_mod
from core.auth import AuthManager

ASCII = "a" * 72 + "tail"
ASCII_HASH = "$2b$04$abcdefghijklmnopqrstuuBzzIgyKkz7xMWYSzkIjUSnxEQFQ0WNe"
UNICODE = "a" * 71 + "é-tail"  # the cut falls inside the é
UNICODE_HASH = "$2b$04$abcdefghijklmnopqrstuuoVx8RufeJl2sf6nnK3ltb8OHjZZZsny"


@pytest.mark.parametrize("password,hashed", [(ASCII, ASCII_HASH), (UNICODE, UNICODE_HASH)])
def test_existing_long_password_still_signs_in_and_can_change(tmp_path, password, hashed):
    path = tmp_path / "auth.json"
    path.write_text(json.dumps({"users": {"alice": {"password_hash": hashed, "is_admin": True}}}))
    mgr = AuthManager(str(path))
    assert mgr.verify_password("alice", password)
    assert not mgr.verify_password("alice", "b" + password[1:])
    assert not mgr.change_password("alice", password, "x" * 73)
    assert mgr.change_password("alice", password, "z" * 72)
    reopened = AuthManager(str(path))
    assert reopened.verify_password("alice", "z" * 72)
    assert not reopened.verify_password("alice", "z" * 72 + "suffix")


def test_new_long_password_is_refused_with_a_clear_error(tmp_path):
    from routes.auth_routes import setup_auth_routes
    mgr = AuthManager(str(tmp_path / "auth.json"))
    app = FastAPI()
    app.include_router(setup_auth_routes(mgr))
    client = TestClient(app)
    resp = client.post("/api/auth/setup", json={"username": "owner", "password": "é" * 37})
    assert resp.status_code == 400 and "72 bytes" in resp.json()["detail"]
    assert client.post(
        "/api/auth/setup", json={"username": "owner", "password": "é" * 36}
    ).status_code == 200
    # A long guess is a wrong password, not a server error.
    resp = client.post("/api/auth/login", json={"username": "owner", "password": "é" * 36 + "x"})
    assert resp.status_code == 401


def test_unknown_account_costs_a_bcrypt_check(tmp_path, monkeypatch):
    mgr = AuthManager(str(tmp_path / "auth.json"))
    mgr.setup("owner", "owner-password")
    seen = []
    real = auth_mod.bcrypt.checkpw
    monkeypatch.setattr(auth_mod.bcrypt, "checkpw", lambda p, h: seen.append(h) or real(p, h))
    assert not mgr.verify_password("nobody", "guess")
    assert not mgr.verify_password("owner", "guess")
    assert len(seen) == 2
    # Same cost factor, so the two misses take the same time.
    assert seen[0][:7] == seen[1][:7]


def test_privileges_and_admin_flag_ignore_name_case(tmp_path):
    mgr = AuthManager(str(tmp_path / "auth.json"))
    mgr.setup("admin", "admin-password")
    mgr.create_user("bob", "bob-password")
    mgr.set_privileges("bob", {"can_use_agent": False})
    assert mgr.get_privileges(" Bob ")["can_use_agent"] is False
    assert mgr.is_admin("ADMIN") is True and mgr.is_admin("Bob") is False
    assert mgr.is_admin(None) is False
