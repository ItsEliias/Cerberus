"""A session that ends while it is being checked must not reach a route.

Many routes read "no current user" as "auth is off", so letting a request
through without a name would return every account's data.
"""
import ast
import secrets
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from core.middleware import get_application_route_path, is_cors_preflight

_APP_PY = Path(__file__).resolve().parent.parent / "app.py"


def _client(username):
    """Run app.py's real AuthMiddleware without importing (and booting) app.py."""
    tree = ast.parse(_APP_PY.read_text(encoding="utf-8"))
    cls = [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == "AuthMiddleware"]
    assert len(cls) == 1
    ns = {
        "BaseHTTPMiddleware": BaseHTTPMiddleware, "Request": Request,
        "JSONResponse": JSONResponse, "RedirectResponse": RedirectResponse,
        "is_cors_preflight": is_cors_preflight,
        "get_application_route_path": get_application_route_path, "secrets": secrets,
        "SESSION_COOKIE": "sid", "_is_auth_exempt": lambda path: False,
        "_is_trusted_loopback": lambda request: False,
        "auth_manager": SimpleNamespace(
            is_configured=True, users={"alice": {}},
            validate_token=lambda token: True,
            get_username_for_token=lambda token: username,
        ),
    }
    exec(compile(ast.Module(body=cls, type_ignores=[]), str(_APP_PY), "exec"), ns)

    async def whoami(request):
        return PlainTextResponse(str(request.state.current_user))

    app = Starlette(routes=[Route("/api/x", whoami), Route("/page", whoami)])
    app.add_middleware(ns["AuthMiddleware"])
    return TestClient(app, cookies={"sid": "t"}, follow_redirects=False)


@pytest.mark.parametrize("username", [None, ""])
def test_session_without_a_name_is_rejected(username):
    client = _client(username)
    assert client.get("/api/x").status_code == 401
    assert client.get("/page").status_code == 302


def test_named_session_passes():
    assert _client("alice").get("/api/x").text == "alice"
