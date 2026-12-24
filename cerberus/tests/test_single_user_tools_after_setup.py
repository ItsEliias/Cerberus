"""Turning auth off gives the owner full tools even if accounts exist."""
import sys

from core.auth import AuthManager
from src.tool_security import blocked_tools_for_owner, owner_is_admin_or_single_user


def test_auth_off_after_setup(tmp_path, monkeypatch):
    path = str(tmp_path / "auth.json")
    mgr = AuthManager(path)
    mgr.setup("admin", "admin-password")
    mgr.create_user("bob", "bob-password")
    real = AuthManager
    monkeypatch.setattr(sys.modules["core.auth"], "AuthManager", lambda *a: real(path))

    monkeypatch.setenv("AUTH_ENABLED", "false")
    for owner in (None, "", "admin", "bob"):
        assert owner_is_admin_or_single_user(owner)
        assert blocked_tools_for_owner(owner) == set()

    monkeypatch.setenv("AUTH_ENABLED", "true")
    assert owner_is_admin_or_single_user("admin")
    assert not owner_is_admin_or_single_user("bob")
    assert not owner_is_admin_or_single_user(None)
    assert not owner_is_admin_or_single_user("")
