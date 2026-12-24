"""New usernames must be usable as a URL path segment and not carry control characters.

Ported from odysseus 7fdc978 (tests/test_auth_username_policy.py), adapted to
Cerberus's AuthManager, which enforces the policy itself.
"""

import pytest

from tests.test_auth_session_revocation import _auth_module, _make_manager

BAD = ["a/b", "../x", "a\\b", "tab\tname", "new\nline", "..", ".", "u" * 65]


@pytest.mark.parametrize("name", BAD)
def test_username_error_rejects(name):
    assert _auth_module().username_error(name)


@pytest.mark.parametrize("name", ["alice", "Bob Smith", "j.doe", "user@example.com", "日本語", "u" * 64])
def test_username_error_accepts(name):
    assert _auth_module().username_error(name) is None


def test_username_error_requires_a_name():
    assert _auth_module().username_error("   ") == "Username is required"


@pytest.mark.parametrize("name", ["a/b", "u" * 65, "new\nline"])
def test_create_user_rejects_bad_username(tmp_path, name):
    mgr = _make_manager(tmp_path)
    assert mgr.create_user(name, "long-enough-pw") is False
    assert name.strip().lower() not in mgr.users


def test_rename_user_rejects_bad_username(tmp_path):
    mgr = _make_manager(tmp_path)
    assert mgr.create_user("root", "root-password", is_admin=True)
    assert mgr.rename_user("alice", "a/b", "root") is False
    assert "alice" in mgr.users
    assert "a/b" not in mgr.users
