"""Google OAuth client secrets given to an MCP server stay out of the log and
out of reach of other users on the machine."""
import asyncio
import json
import logging
import os
import stat
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import routes.mcp_routes as mcp


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_oauth_file_is_private_and_not_logged(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(mcp, "MCP_OAUTH_DIR", str(tmp_path))
    monkeypatch.setattr(mcp, "require_admin", lambda request: None)
    monkeypatch.setattr(mcp, "SessionLocal", MagicMock())
    manager = MagicMock()
    manager.connect_server = AsyncMock(return_value=False)
    router = mcp.setup_mcp_routes(manager)
    endpoint = next(
        r.endpoint for r in router.routes if r.path == "/api/mcp/servers" and "POST" in r.methods)
    oauth = {"dir": "google", "filename": "keys.json", "client_id": "cid", "client_secret": "s3cr3t-value"}

    with caplog.at_level(logging.DEBUG):
        try:
            asyncio.run(endpoint(
                request=SimpleNamespace(), name="g", transport="stdio", command="npx", args="[]",
                env="{}", url=None, oauth_file=json.dumps(oauth), oauth_config=None))
        except Exception:  # connecting to the fake server is not the point here
            pass

    written = tmp_path / "google" / "keys.json"
    assert json.loads(written.read_text())["installed"]["client_secret"] == "s3cr3t-value"
    assert stat.S_IMODE(written.stat().st_mode) == 0o600
    assert "s3cr3t-value" not in caplog.text
