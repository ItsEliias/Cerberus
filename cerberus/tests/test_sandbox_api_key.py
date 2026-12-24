"""The sandbox server and Cerberus share a random key nobody has to set up."""

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from src.agent_tools import sandbox_backend as sb
from src.agent_tools.sandbox_credentials import VaultPayload

ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILES = sorted(ROOT.glob("docker-compose*.yml"))
OLD_DEFAULT = "cerberus-local-dev"


@pytest.fixture
def key_file(tmp_path, monkeypatch):
    path = tmp_path / "sandbox_api_key"
    monkeypatch.setattr(sb, "SANDBOX_API_KEY_FILE", str(path))
    monkeypatch.setattr(sb, "SANDBOX_API_KEY", "")
    return path


def _start_server(compose_path, data, key=""):
    """Run the compose entrypoint with a stand-in server that prints its key."""
    command, flag, script = yaml.safe_load(
        compose_path.read_text(encoding="utf-8"))["services"]["opensandbox-server"]["entrypoint"]
    assert (command, flag) == ("python", "-c")
    server = data.parent / "bin" / "opensandbox-server"
    server.parent.mkdir(exist_ok=True)
    server.write_text('#!/bin/sh\necho "$OPENSANDBOX_SERVER_API_KEY $*"\n')
    server.chmod(0o755)
    result = subprocess.run(
        [sys.executable, "-c", script.replace("/cerberus-data", str(data))],
        env={"PATH": f"{server.parent}:{os.environ['PATH']}", "OPENSANDBOX_SERVER_API_KEY": key},
        capture_output=True, text=True, check=True)
    used, args = result.stdout.strip().split(" ", 1)
    assert args == "--config /etc/opensandbox/config.toml"
    return used


@pytest.mark.skipif(os.name == "nt", reason="runs the Linux container's entrypoint")
@pytest.mark.parametrize("compose_path", COMPOSE_FILES, ids=lambda p: p.name)
class TestServerKey:
    @pytest.fixture
    def data(self, tmp_path):
        path = tmp_path / "data"
        path.mkdir()
        return path

    @pytest.mark.parametrize("configured", ["", OLD_DEFAULT])
    def test_a_random_key_is_made_once_and_shared(self, compose_path, data, monkeypatch, configured):
        used = _start_server(compose_path, data, configured)
        path = data / "sandbox_api_key"
        assert len(used) >= 32 and used != OLD_DEFAULT
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert [p.name for p in data.iterdir()] == ["sandbox_api_key"]
        assert _start_server(compose_path, data, configured) == used
        # Cerberus gets the same .env value and ends up with the same key.
        monkeypatch.setattr(sb, "SANDBOX_API_KEY_FILE", str(path))
        monkeypatch.setattr(sb, "SANDBOX_API_KEY", configured)
        assert sb.sandbox_api_key() == used

    def test_your_own_key_is_kept(self, compose_path, data):
        assert _start_server(compose_path, data, "my-own-key") == "my-own-key"
        assert not list(data.iterdir())

    def test_an_empty_key_file_is_replaced(self, compose_path, data):
        (data / "sandbox_api_key").write_text("")
        assert len(_start_server(compose_path, data)) >= 32


@pytest.mark.parametrize("compose_path", COMPOSE_FILES, ids=lambda p: p.name)
def test_compose_shares_the_data_folder_and_has_no_default_key(compose_path):
    text = compose_path.read_text(encoding="utf-8")
    assert f":-{OLD_DEFAULT}" not in text
    services = yaml.safe_load(text)["services"]
    assert "./data:/cerberus-data:z" in services["opensandbox-server"]["volumes"]
    assert "./data:/app/data:z" in services["cerberus"]["volumes"]


def test_your_own_key_wins_over_the_file(key_file, monkeypatch):
    key_file.write_text("made-by-the-server")
    monkeypatch.setattr(sb, "SANDBOX_API_KEY", "mine")
    assert sb.sandbox_api_key() == "mine"


def test_a_server_from_before_this_still_works(key_file):
    """No key file: that server only takes the old default."""
    assert sb.sandbox_api_key() == OLD_DEFAULT


def test_the_key_is_read_when_the_server_starts_later(key_file):
    pytest.importorskip("opensandbox.config")
    assert sb._build_connection_config().api_key == OLD_DEFAULT
    key_file.write_text("made-by-the-server\n")
    assert sb._build_connection_config().api_key == "made-by-the-server"


async def test_a_refused_key_says_where_to_find_the_right_one(key_file, monkeypatch):
    pytest.importorskip("opensandbox.sandbox")
    from opensandbox.exceptions import SandboxApiException
    from opensandbox.sandbox import Sandbox

    async def refuse(*args, **kwargs):
        raise SandboxApiException("API error: HTTP 401", status_code=401)

    monkeypatch.setattr(Sandbox, "create", refuse)
    monkeypatch.setattr(sb, "_load_vault", VaultPayload)
    with pytest.raises(sb.SandboxUnavailableError, match="data/sandbox_api_key"):
        async with sb.open_sandbox():
            pass
