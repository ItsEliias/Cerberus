"""The manage_endpoints agent tool must apply the same SSRF guard as the HTTP route.

Ported from odysseus 98a1624 (tests/test_manage_endpoints_ssrf.py), trimmed.
"""

import asyncio
import json

import core.database as core_database
from src import tool_implementations


class _NoWriteDb:
    def add(self, *_a, **_k):
        raise AssertionError("a rejected endpoint must not be stored")

    def commit(self):
        raise AssertionError("a rejected endpoint must not be stored")

    def close(self):
        pass


def _add(monkeypatch, base_url):
    monkeypatch.setattr(core_database, "SessionLocal", lambda: _NoWriteDb())
    payload = json.dumps({"action": "add", "name": "x", "base_url": base_url})
    return asyncio.run(tool_implementations.do_manage_endpoints(payload, owner="admin"))


def test_rejects_cloud_metadata(monkeypatch):
    result = _add(monkeypatch, "http://169.254.169.254/latest/meta-data/")
    assert result["exit_code"] == 1
    assert "Rejected endpoint URL" in result["error"]


def test_rejects_non_http_scheme(monkeypatch):
    for url in ("file:///etc/passwd", "gopher://127.0.0.1:6379/_"):
        result = _add(monkeypatch, url)
        assert result["exit_code"] == 1
        assert "Rejected endpoint URL" in result["error"]


def test_rejects_private_in_strict_mode(monkeypatch):
    monkeypatch.setenv("MODELENDPOINT_BLOCK_PRIVATE_IPS", "true")
    result = _add(monkeypatch, "http://127.0.0.1:11434/v1")
    assert result["exit_code"] == 1
