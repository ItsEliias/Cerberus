"""Which API paths a bearer API token may reach, by scope.

A token is handed to an integration, a script or a phone. It is not a browser
session, so the default is no: a path that is not listed here answers 403 to
every token, whatever the route handler checks. New routes are therefore
closed to tokens until someone adds them on purpose.

Email, calendar, memory, documents, todos and cookbook have scopes of their
own, served under /api/codex and /api/claude. The browser routes for the same
data stay closed, or a token could step around its scope.
"""

from __future__ import annotations

from typing import Iterable, Optional

# Any valid token. These handlers check scopes themselves or hold no user data.
_ANY_SCOPE = (
    "/api/codex",
    "/api/claude",
    "/api/companion",
    "/api/v1",
    "/api/auth",  # cookie-only handlers; a token is anonymous there
    "/api/version",
    "/api/health",
    "/api/ready",
    "/api/runtime",
)

# What a chat client needs, for tokens with the "chat" scope.
_CHAT_SCOPE = (
    "/api/chat",
    "/api/chat_stream",
    "/api/inject_context",
    "/api/rewrite",
    "/api/session",
    "/api/sessions",
    "/api/history",
    "/api/conversations",
    "/api/usage",
    "/api/search",
    "/api/models",
    "/api/model/status",
    "/api/default-chat",
    "/api/tools",
    "/api/presets",
    "/api/upload",
    "/api/generated-image",
    "/api/tts",
    "/api/stt",
    "/api/emoji",
    "/api/fonts",
)


def _under(path: str, prefixes: Iterable[str]) -> bool:
    return any(path == p or path.startswith(p + "/") for p in prefixes)


def api_token_denial(path: str, scopes: Iterable[str]) -> Optional[str]:
    """Why a token with ``scopes`` may not call ``path``, or None if it may.

    ``path`` is the path the router matches on, without any mount prefix.
    """
    if path != "/api" and not path.startswith("/api/"):
        # Pages and static files. The Command Center proxy hands the request
        # to another service, so it needs a signed-in browser.
        if _under(path, ("/command-center",)):
            return "This page needs a signed-in browser session"
        return None
    if _under(path, _ANY_SCOPE):
        return None
    if _under(path, _CHAT_SCOPE):
        if "chat" in set(scopes or ()):
            return None
        return "API token missing required scope: chat"
    return "API tokens cannot use this endpoint"
