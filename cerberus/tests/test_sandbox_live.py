"""The code sandbox against a real OpenSandbox server.

Needs Docker and this repo's server, so it only runs when asked:

    docker compose up -d opensandbox-server
    CERBERUS_SANDBOX_LIVE=1 python -m pytest tests/test_sandbox_live.py

.github/workflows/sandbox.yml runs it outside Docker (as start-macos.sh does)
and inside a container on the compose network (as docker compose does).
"""

import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request

import pytest

from src.agent_tools import sandbox_backend as sb
from src.agent_tools import sandbox_credentials as sc

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(
        os.environ.get("CERBERUS_SANDBOX_LIVE") != "1",
        reason="needs Docker and OpenSandbox; set CERBERUS_SANDBOX_LIVE=1",
    ),
]


@pytest.fixture(autouse=True)
def _no_stored_credentials(tmp_path, monkeypatch):
    monkeypatch.setattr(sc, "SANDBOX_CREDENTIALS_FILE", str(tmp_path / "credentials.json"))


async def test_code_runs_and_reports_back():
    result = await sb.run_python_in_sandbox('import sys; print("it\'s on"); sys.exit(3)')
    assert result == {"stdout": "it's on\n", "stderr": "", "exit_code": 3, "timed_out": False}


async def test_nothing_on_the_network_is_reachable():
    probe = """
import json, socket
out = {}
gateway = ".".join(str(b) for b in bytes.fromhex(next(
    l.split()[2] for l in open("/proc/net/route") if l.split()[1] == "00000000"))[::-1])
for host, port in (("example.com", 443), ("1.1.1.1", 443), ("169.254.169.254", 80), (gateway, 8090)):
    try:
        socket.create_connection((host, port), 4).close(); out[host] = "open"
    except OSError as exc:
        out[host] = "blocked"
print(json.dumps(out))
"""
    result = await sb.run_python_in_sandbox(probe)
    assert result["exit_code"] == 0, result
    reached = json.loads(result["stdout"])
    assert len(reached) == 4 and set(reached.values()) == {"blocked"}, reached


async def test_sandbox_is_removed_afterwards():
    async with sb.open_sandbox() as box:
        sandbox_id = box.id
    if not shutil.which("docker"):
        return
    end = time.monotonic() + 30
    while time.monotonic() < end:
        names = subprocess.run(
            ["docker", "ps", "-a", "--no-trunc", "--format", "{{.Names}} {{.Labels}}"],
            capture_output=True, text=True, check=True).stdout
        if sandbox_id not in names:
            return
        time.sleep(1)
    pytest.fail(f"sandbox {sandbox_id} is still there")


@pytest.mark.skipif(not os.environ.get("CERBERUS_SANDBOX_LIVE_TOKEN"),
                    reason="set CERBERUS_SANDBOX_LIVE_TOKEN to a read-only GitHub token")
async def test_credential_works_without_being_seen():
    """GitHub allows 60 anonymous requests an hour, and far more with a token."""
    token = os.environ["CERBERUS_SANDBOX_LIVE_TOKEN"]
    sc.save_credential({"name": "github", "host": "api.github.com", "secret": token,
                        "env_var": "GITHUB_TOKEN", "paths": ["/rate_limit"], "enabled": True})
    code = """
import json, os, urllib.request
token = os.environ["GITHUB_TOKEN"]
req = urllib.request.Request("https://api.github.com/rate_limit",
                             headers={"Authorization": "Bearer " + token, "User-Agent": "test"})
print(json.dumps({"seen": token, "limit": json.load(urllib.request.urlopen(req, timeout=20))["rate"]["limit"]}))
"""
    result = await sb.run_python_in_sandbox(code)
    assert result["exit_code"] == 0, result
    reply = json.loads(result["stdout"])
    # Compared first, so a failure can't print the token.
    leaked = reply["seen"] != sc.PLACEHOLDER
    assert not leaked, "the sandbox was given something other than the placeholder"
    assert reply["limit"] > 60


@pytest.mark.parametrize("key", ["cerberus-local-dev", ""])
def test_the_server_refuses_the_old_shared_key(key):
    request = urllib.request.Request(
        sb.SANDBOX_URL + "/v1/sandboxes", headers={"OPEN-SANDBOX-API-KEY": key})
    with pytest.raises(urllib.error.HTTPError) as refused:
        urllib.request.urlopen(request, timeout=10)
    assert refused.value.code == 401
    request.add_header("OPEN-SANDBOX-API-KEY", sb.sandbox_api_key())
    assert urllib.request.urlopen(request, timeout=10).status == 200
