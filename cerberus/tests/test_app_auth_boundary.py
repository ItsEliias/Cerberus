"""End-to-end access rules, checked against the real app.

app.py builds the whole server at import time, so it runs once in a child
process with its own data directory and answers every request in the table.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

_CHILD = r'''
import json, os, secrets, sys, uuid
sys.path.insert(0, os.getcwd())
import bcrypt
import app as A
from fastapi.testclient import TestClient
from core.database import ApiToken, SessionLocal, Session as DbSession

am = A.auth_manager
am.setup("admin", "admin-password")
am.create_user("bob", "bob-password")

def token(scopes):
    raw = "ody_" + secrets.token_urlsafe(32)
    with SessionLocal() as db:
        db.add(ApiToken(id=uuid.uuid4().hex[:8], owner="admin", name="t",
                        token_hash=bcrypt.hashpw(raw.encode(), bcrypt.gensalt(4)).decode(),
                        token_prefix=raw[:8], scopes=scopes, is_active=True))
        db.commit()
    A.app.state.invalidate_token_cache()
    return {"Authorization": "Bearer " + raw}

with SessionLocal() as db:
    db.add(DbSession(id="s-admin", name="private", owner="admin", endpoint_url="http://x", model="m"))
    db.commit()

who = {
    "anon": {},
    "admin": {"Cookie": "cerberus_session=" + am.create_session_trusted("admin")},
    "bob": {"Cookie": "cerberus_session=" + am.create_session_trusted("bob")},
    "todos": token("todos:read"),
    "chat": token("chat"),
}
who["admin-from-other-site"] = {**who["admin"], "Sec-Fetch-Site": "cross-site", "Origin": "https://evil.test"}
seen = {}
class _Upstream:
    async def request(self, method, path, headers=None, content=None):
        seen.update({k.lower(): v for k, v in headers.items()})
        import httpx
        return httpx.Response(200, text="cc", headers={"set-cookie": "cerberus_session=evil"})
A._CC_CLIENT = _Upstream()

out = []
for name, method, path, root in json.load(sys.stdin):
    client = TestClient(A.app, raise_server_exceptions=False, follow_redirects=False,
                        client=("203.0.113.5", 1), root_path=root)
    r = client.request(method, root + path, headers=who[name])
    try:
        body = r.json()
    except ValueError:
        body = None
    out.append([r.status_code, body, dict(r.headers)])
print("RESULT" + json.dumps({"out": out, "upstream": seen}))
'''

_SENSITIVE_GET = [
    "/api/cerberus/finance/personal",
    "/api/cerberus/projects",
    "/api/cerberus/goals",
    "/api/cerberus/desktop/launcher-apps",
    "/api/gateway/cron/jobs",
]
_CASES = {
    # (caller, method, path): expected status
    **{("chat", "GET", p): 403 for p in _SENSITIVE_GET},
    **{("anon", "GET", p): 401 for p in _SENSITIVE_GET},
    # Tokens: a scope opens its own surface and nothing else.
    ("todos", "GET", "/api/sessions"): 403,
    ("todos", "GET", "/api/session/s-admin/export"): 403,
    ("todos", "DELETE", "/api/session/s-admin"): 403,
    ("todos", "GET", "/api/email/list"): 403,
    ("todos", "POST", "/api/email/send"): 403,
    ("todos", "GET", "/api/models"): 403,
    ("todos", "GET", "/api/companion/models"): 403,
    ("todos", "PUT", "/api/upload/{}/vision".format("a" * 32)): 403,
    ("todos", "GET", "/api/codex/todos"): 200,
    ("todos", "GET", "/api/companion/ping"): 200,
    ("chat", "GET", "/api/sessions"): 200,
    ("chat", "GET", "/api/history/s-admin"): 200,
    ("chat", "GET", "/api/models"): 200,
    ("chat", "GET", "/api/companion/models"): 200,
    ("chat", "GET", "/api/default-chat"): 200,
    ("chat", "GET", "/api/email/list"): 403,
    ("chat", "GET", "/api/tasks"): 403,
    ("chat", "GET", "/api/research/library"): 403,
    ("chat", "GET", "/api/documents/library"): 403,
    ("chat", "GET", "/api/codex/todos"): 403,
    ("chat", "GET", "/command-center"): 403,
    # Settings and the Command Center proxy need a signed-in browser.
    ("anon", "GET", "/api/auth/settings"): 401,
    ("bob", "GET", "/api/auth/settings"): 200,
    ("admin", "GET", "/api/auth/settings"): 200,
    ("anon", "GET", "/command-center"): 302,
    ("anon", "POST", "/command-center/api/run"): 302,
    ("admin", "GET", "/command-center"): 200,
    # Another website cannot act through the owner's browser.
    ("admin-from-other-site", "DELETE", "/api/session/s-none"): 403,
    ("admin", "DELETE", "/api/session/s-none"): 404,
    ("admin-from-other-site", "POST", "/command-center/api/run"): 403,
    ("admin-from-other-site", "GET", "/api/sessions"): 200,
    # Public paths stay public.
    ("anon", "GET", "/login"): 200,
    ("anon", "GET", "/sw.js"): 200,
    ("anon", "GET", "/api/auth/status"): 200,
    ("anon", "GET", "/api/auth/features"): 200,
    ("anon", "GET", "/api/health"): 200,
}
_MOUNTED = {
    ("chat", "GET", "/api/email/list"): 403,
    ("chat", "GET", "/api/sessions"): 200,
    ("anon", "GET", "/api/sessions"): 401,
    ("anon", "GET", "/api/auth/status"): 200,
}


@pytest.fixture(scope="module")
def results(tmp_path_factory):
    data = tmp_path_factory.mktemp("app-data")
    calls = [[*k, ""] for k in _CASES] + [[*k, "/mnt"] for k in _MOUNTED]
    env = {
        **os.environ,
        "CERBERUS_DATA_DIR": str(data),
        "DATABASE_URL": f"sqlite:///{data}/app.db",
        "GATEWAY_CRON_JOBS_PATH": str(data / "cron.json"),
        "AUTH_ENABLED": "true",
        "HF_HUB_OFFLINE": "1",
    }
    proc = subprocess.run(
        [sys.executable, "-c", _CHILD], cwd=ROOT, env=env, input=json.dumps(calls),
        capture_output=True, text=True, timeout=180,
    )
    line = next((l for l in proc.stdout.splitlines() if l.startswith("RESULT")), None)
    assert line, proc.stderr[-3000:]
    res = json.loads(line[6:])
    keys = [(*k, "") for k in _CASES] + [(*k, "/mnt") for k in _MOUNTED]
    return dict(zip(keys, res["out"])), res["upstream"]


@pytest.mark.parametrize("case", list(_CASES), ids=lambda c: " ".join(c))
def test_access_rule(results, case):
    assert results[0][(*case, "")][0] == _CASES[case]


@pytest.mark.parametrize("case", list(_MOUNTED), ids=lambda c: " ".join(c))
def test_access_rule_under_a_mount_prefix(results, case):
    assert results[0][(*case, "/mnt")][0] == _MOUNTED[case]


def test_settings_body_depends_on_the_caller(results):
    admin = results[0][("admin", "GET", "/api/auth/settings", "")][1]
    bob = results[0][("bob", "GET", "/api/auth/settings", "")][1]
    assert "search_url" in admin and "reminder_ntfy_topic" in admin
    assert "keybinds" in bob and "tts_provider" in bob
    assert not {"search_url", "reminder_ntfy_topic", "tool_path_extra_roots", "app_public_url"} & set(bob)


def test_command_center_upstream_never_sees_credentials(results):
    res, upstream = results
    assert upstream and "cookie" not in upstream and "authorization" not in upstream
    assert "set-cookie" not in res[("admin", "GET", "/command-center", "")][2]
