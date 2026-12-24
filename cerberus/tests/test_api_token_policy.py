import pytest

from src.api_token_policy import api_token_denial


@pytest.mark.parametrize("path", [
    "/api/codexx", "/api/claude-subscription/provision", "/api/chatgpt-subscription/device/poll",
    "/api/sessionsx", "/api/uploads", "/api/some-new-route", "/api", "/api/",
    "/api/cerberus/finance", "/api/shell/exec", "/api/tokens", "/api/vault/config",
])
def test_unlisted_paths_are_closed_to_every_token(path):
    assert api_token_denial(path, ["chat", "todos:write", "email:send"])


@pytest.mark.parametrize("path", ["/api/chat_stream", "/api/session/x/fork", "/api/upload", "/api/v1/chat"])
def test_chat_scope_opens_the_chat_surface(path):
    assert api_token_denial(path, ["chat"]) is None


@pytest.mark.parametrize("scopes", [[], None, ["todos:read"], ["Chat"], ["chatx"]])
def test_chat_surface_needs_the_exact_scope(scopes):
    assert "chat" in api_token_denial("/api/sessions", scopes)
