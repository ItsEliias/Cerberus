"""Credentials and forged lines stay out of the logs."""
import asyncio
import io
import logging
import time

import httpx
import pytest

from src.log_safety import SanitizingFormatter, redact_secrets, redact_url, sanitize_log_text


@pytest.mark.parametrize("text, secret", [
    ("GET https://www.googleapis.com/customsearch/v1?key=AIzaXX12&cx=1&q=hi", "AIzaXX12"),
    ("POST https://api.telegram.org/bot123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw/getUpdates", "AAHdqTcv"),
    ("POST https://discord.com/api/webhooks/1234567/abcdefghijklmnopqrstuvwxyz", "abcdefghijklmnop"),
    ("POST https://hooks.slack.com/services/T0AAAA/B0BBBB/cccccccccccc", "cccccccc"),
    ("failed: https://user:pa@ss@host:8443/v1", "pa@ss"),
    ('{"client_secret": "GOCSPX-abc", "a": 1}', "GOCSPX"),
    (r'"{\"client_secret\": \"GOCSPX-abc\"}"', "GOCSPX"),
    ("{'smtp_password': 'hunter2'}", "hunter2"),
    ("{'headers': {'X-Api-Key': 'zzz111'}}", "zzz111"),
    ("Authorization: Bearer abcdef123456", "abcdef123456"),
    ("authorization: Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
    ("Incorrect key sk-proj-abcdefghijklmnop", "abcdefghijkl"),
    ("clone with ghp_abcdefghijklmnopqrstuvwxyz0123", "ghp_abc"),
    ("export HF_TOKEN=hf_abcdefghijklmnopqrstuvwx", "hf_abc"),
])
def test_secrets_are_redacted(text, secret):
    out = redact_secrets(text)
    assert secret not in out and "***" in out


@pytest.mark.parametrize("text", [
    "agent_input_token_budget=6000 max_tokens=5",
    "task-abcdefghijklmnop finished, exit code=0",
    "GET http://192.168.1.5:11434/api/tags 200",
    "https://example.com/a@b/page?q=keys",
    "password is required",
])
def test_ordinary_lines_are_untouched(text):
    assert sanitize_log_text(text) == text


def test_redact_url_keeps_what_helps_debugging():
    assert redact_url("https://u:p@[2001:db8::1]:8443/v1?api_key=x#f") == "https://[2001:db8::1]:8443/v1"
    assert redact_url("http://host:notaport/x") == "<endpoint>"


def _logged(emit):
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(SanitizingFormatter("%(levelname)s %(message)s"))
    logger = logging.getLogger("test_log_safety")
    logger.propagate = False
    logger.addHandler(handler)
    try:
        emit(logger)
    finally:
        logger.removeHandler(handler)
    return stream.getvalue()


def test_formatter_blocks_forged_lines_and_terminal_escapes():
    out = _logged(lambda log: log.warning("user %s", "x\nERROR forged\x1b[31m\x1b]0;t\x07"))
    assert out == "WARNING user x\n  | ERROR forged\n"


def test_formatter_cleans_tracebacks_and_leaves_the_record_alone():
    seen = []

    def emit(log):
        class Keep(logging.Handler):
            def emit(self, record):
                seen.append(record.getMessage())
        keep = Keep()
        log.addHandler(keep)
        try:
            raise ValueError("https://h/?api_key=topsecret")
        except ValueError:
            log.exception("boom %s", "token=x")
        finally:
            log.removeHandler(keep)

    out = _logged(emit)
    assert "topsecret" not in out and "ValueError" in out and "\n  |   File" in out
    assert seen == ["boom token=x"]


def test_redaction_time_stays_linear():
    start = time.perf_counter()
    for hostile in ("password" * 50_000, "https://" + "a" * 400_000, "\x1b]" * 100_000, "Bearer " * 60_000):
        sanitize_log_text(hostile)
    assert time.perf_counter() - start < 5


def test_app_and_gateway_use_the_sanitizing_formatter():
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    for name in ("app.py", "gateway/main.py"):
        source = (root / name).read_text(encoding="utf-8")
        assert "configure_logging(" in source and "logging.basicConfig(" not in source


def test_failed_google_search_does_not_show_the_api_key(monkeypatch):
    """raise_for_status() quotes the URL, key included, and the route returned it."""
    from routes import search_routes
    from services.search import providers

    monkeypatch.setattr(providers, "_get_provider_key", lambda p: "AIzaSyADMINKEY1234567890")
    monkeypatch.setattr(providers, "_get_search_settings", lambda: {"google_pse_cx": "cx"})

    def fake_get(url, params=None, **kw):
        return httpx.Response(403, request=httpx.Request("GET", url, params=params))
    monkeypatch.setattr(providers.httpx, "get", fake_get)

    route = next(r.endpoint for r in search_routes.setup_search_routes({}).routes
                 if r.path == "/api/search/query")

    async def values(request):
        return {"query": "hi", "provider": "google_pse"}
    monkeypatch.setattr(search_routes, "_request_values", values)
    out = asyncio.run(route(None))
    assert out["error"] and "ADMINKEY" not in out["error"]


def test_tool_call_arguments_are_not_logged(caplog):
    from src.agent_tools import function_call_to_tool_block
    function_call_to_tool_block("vault_unlock", '{"master_password": "hunter2"')
    function_call_to_tool_block("vault_unlock", '["hunter2"]')
    assert caplog.records and "hunter2" not in caplog.text


def test_mcp_server_list_masks_environment_values():
    from routes.mcp_routes import _mask_env
    assert _mask_env({"API_KEY": "s", "EMPTY": ""}) == {"API_KEY": "***", "EMPTY": ""}
    assert _mask_env(["odd"]) == {}


def test_endpoint_key_label_is_not_a_plain_hash(tmp_path, monkeypatch):
    import hashlib
    from routes.model_routes import _api_key_fingerprint
    from src import secret_storage as ss
    monkeypatch.setattr(ss, "_KEY_PATH", tmp_path / ".app_key")
    monkeypatch.setattr(ss, "_fernet", None)
    monkeypatch.setattr(ss, "_stored_ciphertexts", lambda: ())  # other tests may have saved some
    label = _api_key_fingerprint("short")
    assert label == _api_key_fingerprint(" short ") and len(label) == 8
    assert label != hashlib.sha256(b"short").hexdigest()[:8]
    assert _api_key_fingerprint("other") != label
    assert _api_key_fingerprint(None) == ""


def test_prefs_routes_do_not_return_caldav_passwords():
    from routes.prefs_routes import _without_passwords
    prefs = {"theme": "x", "caldav": {"url": "u", "password": "p"},
             "caldav_accounts": [{"id": 1, "password": "enc:x"}, "odd"]}
    assert _without_passwords(prefs) == {
        "theme": "x", "caldav": {"url": "u", "password": ""},
        "caldav_accounts": [{"id": 1, "password": ""}, "odd"],
    }
    assert prefs["caldav"]["password"] == "p"
