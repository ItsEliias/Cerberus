"""Bad input on the Add MCP Server form and in the MCP sign-in flow."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import HTTPException

from routes import mcp_routes
from src import cerberus_desktop, mcp_oauth


class _Session:
    def __init__(self, row=None):
        self.row = row
        self.added = []

    def query(self, *_):
        return self

    def filter(self, *_):
        return self

    def first(self):
        return self.row

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        pass

    def close(self):
        pass


def _add_server(monkeypatch, session, args):
    monkeypatch.setattr(mcp_routes, "require_admin", lambda request: None)
    monkeypatch.setattr(mcp_routes, "SessionLocal", lambda: session)
    manager = MagicMock()
    manager.connect_server = AsyncMock(return_value=True)
    manager.get_server_status = MagicMock(return_value={"status": "connected", "tool_count": 1})
    router = mcp_routes.setup_mcp_routes(manager)
    endpoint = [r for r in router.routes if getattr(r, "name", "") == "add_server"][-1].endpoint
    call = endpoint(
        request=SimpleNamespace(headers={}), name="files", transport="stdio",
        command="mcp-server-filesystem", args=args, env="{}", url=None,
        oauth_file=None, oauth_config=None,
    )
    return manager, call


@pytest.mark.parametrize("args", ["/srv/shared", "5", '{"a": 1}', '"--read-only"'])
def test_bad_args_are_refused_before_anything_is_saved_or_started(monkeypatch, args):
    session = _Session()
    manager, call = _add_server(monkeypatch, session, args)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(call)
    assert exc.value.status_code == 400
    assert session.added == []
    manager.connect_server.assert_not_called()


@pytest.mark.parametrize("args,expected", [('["/srv/shared"]', ["/srv/shared"]), ("", []), ("[]", [])])
def test_good_args_still_work(monkeypatch, args, expected):
    manager, call = _add_server(monkeypatch, _Session(), args)
    assert asyncio.run(call)["connected"] is True
    assert manager.connect_server.call_args.kwargs["args"] == expected


def test_paste_back_form_does_not_force_plain_http():
    page = mcp_routes._oauth_authorize_page("https://accounts.example/auth", 'a"b')
    assert 'action="/api/mcp/oauth/exchange/a&quot;b"' in page
    assert 'action="http://' not in page


@pytest.mark.parametrize("stored", ["[1, 2]", '"text"', "7"])
def test_token_store_survives_json_that_is_not_an_object(stored):
    row = SimpleNamespace(oauth_tokens=stored)
    storage = mcp_oauth.DbTokenStorage("srv", session_factory=lambda: _Session(row))
    assert storage._load() == {}
    storage._update("tokens", {"access_token": "x"})
    assert json.loads(row.oauth_tokens) == {"tokens": {"access_token": "x"}}


def test_desktop_bridge_token_skips_environment_proxies(monkeypatch):
    seen = {}

    class _Client:
        def __init__(self, **kwargs):
            seen.update(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def post(self, url, json, headers):
            return SimpleNamespace(status_code=200, json=lambda: {"ok": True})

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    perms = {"bridge_url": "http://127.0.0.1:8765", "bridge_token": "t"}
    assert asyncio.run(cerberus_desktop._call_bridge(perms, {}))["ok"] is True
    assert seen["trust_env"] is False
