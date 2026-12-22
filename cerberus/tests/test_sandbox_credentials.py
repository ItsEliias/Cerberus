"""Sandbox credentials: stored encrypted, bound to one host, never shown.

The wire tests drive the real opensandbox SDK against an in-process fake of the
lifecycle server, egress sidecar and execd, so they fail if an SDK upgrade
changes the calls Cerberus relies on.
"""

import asyncio
import json
import os
import stat

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import routes.sandbox_credential_routes as routes_mod
import src.agent_tools.sandbox_backend as sb
import src.agent_tools.sandbox_credentials as sc

SECRET = "ghp_real-secret-value-123"


@pytest.fixture(autouse=True)
def cred_file(tmp_path, monkeypatch):
    path = tmp_path / "sandbox_credentials.json"
    monkeypatch.setattr(sc, "SANDBOX_CREDENTIALS_FILE", str(path))
    monkeypatch.setattr("src.secret_storage._KEY_PATH", tmp_path / ".app_key")
    monkeypatch.setattr("src.secret_storage._fernet", None)
    return path


def _cred(**over):
    return {
        "name": "github", "host": "api.github.com", "secret": SECRET,
        "env_var": "GITHUB_TOKEN", "enabled": True, **over,
    }


# ── Storage ─────────────────────────────────────────────────────────────────

def test_secret_is_encrypted_on_disk_and_never_listed(cred_file):
    saved = sc.save_credential(_cred())
    assert SECRET not in cred_file.read_text()
    assert SECRET not in json.dumps([saved, sc.list_credentials()])
    assert saved["has_secret"] is True
    if os.name == "posix":
        assert stat.S_IMODE(cred_file.stat().st_mode) == 0o600


def test_defaults_are_read_only_and_off():
    saved = sc.save_credential({"name": "x", "host": "api.example.com", "secret": SECRET})
    assert saved["methods"] == ["GET"]
    assert saved["enabled"] is False
    assert not sc.build_vault_payload()


def test_editing_keeps_the_secret_only_for_the_same_host():
    sc.save_credential(_cred())
    sc.save_credential(_cred(secret="", methods=["GET", "POST"]))
    assert sc.build_vault_payload().secrets == [SECRET]
    with pytest.raises(sc.SandboxCredentialError, match="secret is required"):
        sc.save_credential(_cred(secret="", host="attacker.example.com"))


@pytest.mark.parametrize("over", [
    {"host": "169.254.169.254"}, {"host": "[::1]"}, {"host": "localhost"},
    {"host": "*.github.com"}, {"host": "metadata.google.internal"},
    {"host": "api.github.com/x"}, {"host": "api.github.com:8443"}, {"host": "2130706433.1"},
    {"methods": ["CONNECT"]}, {"paths": ["v1"]}, {"paths": ["/a/../b"]}, {"paths": ["/%2e%2e/"]},
    {"auth_type": "api_key", "header": "Host"}, {"auth_type": "api_key", "header": ""},
    {"auth_type": "exec"}, {"auth_type": "basic", "secret": "no-colon-here"},
    {"env_var": "LD_PRELOAD"}, {"env_var": "PATH"}, {"env_var": "OPENSANDBOX_EGRESS_MODE"},
    {"secret": "line1\r\nX-Evil: 1"}, {"secret": "short"}, {"name": "../x"},
])
def test_unsafe_definitions_are_rejected(over):
    with pytest.raises(sc.SandboxCredentialError):
        sc.save_credential(_cred(**over))


def test_two_credentials_cannot_set_the_same_header_on_one_host():
    sc.save_credential(_cred())
    with pytest.raises(sc.SandboxCredentialError, match="already sets that header"):
        sc.save_credential(_cred(name="other", env_var=""))
    sc.save_credential(_cred(name="other", env_var="", auth_type="api_key", header="x-api-key"))


def test_redact_covers_encoded_basic_credentials():
    import base64
    sc.save_credential(_cred(auth_type="basic", secret="cody:hunter2-long"))
    secrets = sc.build_vault_payload().secrets
    encoded = base64.b64encode(b"cody:hunter2-long").decode()
    out = sc.redact(f"a {encoded} b hunter2-long c", secrets)
    assert out == f"a {sc.REDACTED} b {sc.REDACTED} c"


# ── Wire behaviour with the real SDK ────────────────────────────────────────

class FakeOpenSandbox:
    """Answers the lifecycle, egress and execd calls one bash run makes."""

    def __init__(self, vault_status=200, echo=""):
        self.calls = []
        self.vault_status = vault_status
        self.echo = echo

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, body = request.url.path, request.content.decode()
        self.calls.append((request.method, path, body))
        now = "2026-01-01T00:00:00Z"
        if request.method == "POST" and path == "/v1/sandboxes":
            return httpx.Response(202, json={
                "id": "sbx-1", "status": {"state": "Running"},
                "createdAt": now, "expiresAt": now, "entrypoint": ["tail"],
            })
        if request.method == "DELETE" and path == "/v1/sandboxes/sbx-1":
            return httpx.Response(204)
        if "/endpoints/" in path:
            port = path.rsplit("/", 1)[1]
            return httpx.Response(200, json={"endpoint": f"sandbox.test/p{port}"})
        if path.endswith("/credential-vault"):
            if self.vault_status != 200:
                return httpx.Response(self.vault_status, json={"code": "X", "message": body})
            return httpx.Response(200, json={"revision": 1, "credentials": [], "bindings": []})
        if path.endswith("/command"):
            events = [
                {"type": "init", "text": "cmd-1", "timestamp": 1},
                {"type": "stdout", "text": f"line1{self.echo}", "timestamp": 2},
                {"type": "stdout", "text": "line2", "timestamp": 3},
                {"type": "execution_complete", "execution_time": 1, "timestamp": 4},
            ]
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"},
                text="".join(json.dumps(e) + "\n\n" for e in events),
            )
        return httpx.Response(200, json={})

    def index(self, method, suffix):
        return next(
            i for i, (m, p, _) in enumerate(self.calls) if m == method and p.endswith(suffix)
        )

    def body(self, method, suffix):
        return json.loads(self.calls[self.index(method, suffix)][2])


@pytest.fixture
def fake_server(monkeypatch):
    config = pytest.importorskip("opensandbox.config")

    def install(**kwargs):
        fake = FakeOpenSandbox(**kwargs)
        monkeypatch.setattr(sb, "_build_connection_config", lambda: config.ConnectionConfig(
            domain="sandbox.test", api_key="k", transport=httpx.MockTransport(fake),
        ))
        return fake
    return install


async def test_secret_goes_to_the_sidecar_and_nowhere_else(fake_server):
    sc.save_credential(_cred())
    fake = fake_server(echo=f" {SECRET}")
    result = await sb.run_in_sandbox("curl https://api.github.com/user", timeout=10)

    create = fake.body("POST", "/v1/sandboxes")
    assert create["networkPolicy"]["defaultAction"] == "deny"
    assert [r["target"] for r in create["networkPolicy"]["egress"]] == ["api.github.com"]
    assert create["credentialProxy"] == {"enabled": True}
    assert create["env"]["GITHUB_TOKEN"] == sc.PLACEHOLDER

    vault = fake.body("POST", "/credential-vault")
    assert vault["credentials"][0]["source"]["value"] == SECRET
    assert vault["bindings"][0]["match"]["hosts"] == ["api.github.com"]
    assert vault["bindings"][0]["match"]["schemes"] == ["https"]
    assert vault["bindings"][0]["match"]["methods"] == ["GET"]

    assert fake.index("POST", "/credential-vault") < fake.index("POST", "/command")
    leaked = [p for m, p, b in fake.calls if SECRET in b and not p.endswith("/credential-vault")]
    assert leaked == []
    assert SECRET not in result["stdout"]
    assert result["stdout"] == f"line1 {sc.REDACTED}\nline2"
    assert result["exit_code"] == 0


async def test_no_credentials_means_no_https_interception(fake_server):
    fake = fake_server()
    await sb.run_in_sandbox("echo hi", timeout=10)
    create = fake.body("POST", "/v1/sandboxes")
    assert "credentialProxy" not in create
    assert create["networkPolicy"] == {"defaultAction": "deny", "egress": []}


async def test_failed_vault_blocks_the_command_and_hides_the_secret(fake_server):
    sc.save_credential(_cred())
    fake = fake_server(vault_status=400)
    with pytest.raises(sb.SandboxUnavailableError) as err:
        await sb.run_in_sandbox("echo hi", timeout=10)
    assert SECRET not in str(err.value)
    assert not any(p.endswith("/command") for _, p, _ in fake.calls)
    assert fake.index("DELETE", "/v1/sandboxes/sbx-1")


async def test_unreadable_secret_blocks_the_command(fake_server, tmp_path, monkeypatch):
    sc.save_credential(_cred())
    (tmp_path / ".app_key").unlink()
    monkeypatch.setattr("src.secret_storage._fernet", None)
    fake = fake_server()
    with pytest.raises(sb.SandboxUnavailableError, match="enter it again"):
        await sb.run_in_sandbox("echo hi", timeout=10)
    assert fake.calls == []


async def test_sandbox_is_killed_after_a_run_and_after_cancel(fake_server):
    fake = fake_server()
    await sb.run_in_sandbox("echo hi", timeout=10)
    assert fake.index("DELETE", "/v1/sandboxes/sbx-1") > fake.index("POST", "/command")

    fake = fake_server()
    with pytest.raises(asyncio.CancelledError):
        async with sb.open_sandbox():
            raise asyncio.CancelledError
    assert fake.index("DELETE", "/v1/sandboxes/sbx-1")


async def test_missing_policy_models_fail_closed(monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules, "opensandbox.models.sandboxes", None)
    with pytest.raises(sb.SandboxUnavailableError):
        sb._build_network_policy()


async def test_python_code_reaches_the_shell_intact(monkeypatch):
    seen = {}

    async def fake_run(command, **_):
        seen["command"] = command
        return {}

    monkeypatch.setattr(sb, "run_in_sandbox", fake_run)
    code = "print('it\\'s', \"$HOME\")\nprint('\\\\')"
    await sb.run_python_in_sandbox(code)
    proc = await asyncio.create_subprocess_shell(
        seen["command"], stdout=asyncio.subprocess.PIPE, env={**os.environ, "HOME": "/leak"},
    )
    out, _ = await proc.communicate()
    assert out.decode().splitlines() == ["it's $HOME", "\\"]


# ── Routes ──────────────────────────────────────────────────────────────────

def _client(user, monkeypatch):
    monkeypatch.setattr(routes_mod, "require_admin", lambda request: None)
    app = FastAPI()

    @app.middleware("http")
    async def _as_user(request, call_next):
        request.state.current_user = user
        return await call_next(request)

    app.include_router(routes_mod.setup_sandbox_credential_routes())
    return TestClient(app)


def test_routes_roundtrip_without_returning_the_secret(monkeypatch):
    client = _client("cody", monkeypatch)
    r = client.put("/api/sandbox/credentials", json=_cred())
    assert r.status_code == 200 and SECRET not in r.text
    r = client.get("/api/sandbox/credentials")
    assert SECRET not in r.text and r.json()["credentials"][0]["name"] == "github"
    assert client.put("/api/sandbox/credentials", json=_cred(host="10.0.0.1")).status_code == 400
    assert client.delete("/api/sandbox/credentials/github").status_code == 200
    assert client.delete("/api/sandbox/credentials/github").status_code == 404


def test_agents_cannot_manage_credentials(monkeypatch):
    client = _client("internal-tool", monkeypatch)
    assert client.get("/api/sandbox/credentials").status_code == 403
    client = _client(None, monkeypatch)
    headers = {routes_mod.INTERNAL_TOOL_HEADER: routes_mod.INTERNAL_TOOL_TOKEN}
    assert client.put("/api/sandbox/credentials", json=_cred(), headers=headers).status_code == 403

    from src.tool_implementations import _APP_API_BLOCKLIST_PREFIXES
    assert "/api/sandbox" in _APP_API_BLOCKLIST_PREFIXES
