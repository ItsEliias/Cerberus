"""The compose files used to mount the ChromaDB volume at a path the image does
not write to, so document search data was lost whenever the container was
replaced. Guards the mount, and the script that carries old data over.

.github/workflows/chroma.yml does the same with real containers.
"""
import io
import json
import re
import socketserver
import tarfile
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest
import yaml

from scripts import import_chroma_data as importer

ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILES = sorted(ROOT.glob("docker-compose*.yml"))
PIN = re.compile(r"docker\.io/chromadb/chroma:\d+\.\d+\.\d+@sha256:[0-9a-f]{64}")


@pytest.mark.parametrize("path", COMPOSE_FILES, ids=lambda p: p.name)
def test_volume_is_where_the_pinned_image_writes(path):
    services = yaml.safe_load(path.read_text(encoding="utf-8"))["services"]
    assert PIN.fullmatch(services["chroma"]["image"])
    assert services["chroma"]["volumes"] == ["chromadb-data:/data"]
    assert "chromadb-data:/data" in services["chroma-import"]["volumes"]
    assert services["chroma"]["depends_on"]["chroma-import"]["condition"] == "service_completed_successfully"
    # A service with the old name would make `up` remove the old container,
    # and the data in it, before the import can run.
    assert importer.OLD_SERVICE not in services


class FakeDocker:
    """The four Engine API calls the script makes, on a real unix socket."""

    def __init__(self, socket_path):
        self.containers = {}  # id -> {"files", "started", "running"}
        self.archive_error = None
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _send(self, status, body=b""):
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path.startswith("/containers/json?all=1&filters="):
                    assert "project%3Dmine" in self.path and "service%3Dchromadb" in self.path
                    found = [{"Id": i, "Created": n} for n, i in enumerate(fake.containers)]
                    return self._send(200, json.dumps(found[::-1]).encode())
                container = fake.containers[self.path.split("/")[2]]
                if self.path.endswith("/json"):
                    return self._send(200, json.dumps({"State": {"StartedAt": container["started"]}}).encode())
                assert self.path.endswith("/archive?path=/data")
                assert not container["running"], "copied while the database was still being written"
                if fake.archive_error:
                    return self._send(500, fake.archive_error)
                if container["files"] is None:
                    return self._send(404, b"{}")
                self._send(200, _tar(container["files"]))

            def do_POST(self):
                container = fake.containers[self.path.split("/")[2]]
                self._send(204 if container["running"] else 304)
                container["running"] = False

            def address_string(self):
                return "unix"

            def log_message(self, *args):
                pass

        class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        self.server = Server(str(socket_path), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def add(self, name, files, started="t1"):
        self.containers[name] = {"files": files, "started": started, "running": True}


def _tar(files):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for name, content in files.items():
            info = tarfile.TarInfo(f"data/{name}")
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    return out.getvalue()


def _files(folder):
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file() and p.name != importer.MARKER}


@pytest.fixture
def docker(tmp_path, monkeypatch):
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "mine")
    fake = FakeDocker(tmp_path / "docker.sock")
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


@pytest.fixture
def run(tmp_path):
    volume = tmp_path / "volume"
    volume.mkdir()
    return volume, lambda: importer.main(str(tmp_path / "docker.sock"), volume)


OLD = {"chroma.sqlite3": b"old", "0f1e/data_level0.bin": b"vectors"}


def test_copies_the_old_containers_data_once(docker, run):
    volume, start = run
    docker.add("aaa", OLD)
    assert start() == 0
    assert _files(volume) == OLD
    assert docker.containers["aaa"]["running"] is False

    # Later starts leave alone what Cerberus has written since.
    (volume / "chroma.sqlite3").write_bytes(b"newer")
    assert start() == 0
    assert _files(volume) == {**OLD, "chroma.sqlite3": b"newer"}


def test_data_already_in_the_volume_is_kept_aside(docker, run):
    volume, start = run
    (volume / "chroma.sqlite3").write_bytes(b"from an even older image")
    docker.add("aaa", OLD)
    assert start() == 0
    (aside,) = volume.glob("before-import-*")
    assert _files(aside) == {"chroma.sqlite3": b"from an even older image"}
    assert (volume / "chroma.sqlite3").read_bytes() == b"old"


def test_an_image_that_did_use_the_volume_needs_no_copy(docker, run):
    volume, start = run
    (volume / "chroma.sqlite3").write_bytes(b"right place")
    docker.add("aaa", None)
    assert start() == 0
    assert _files(volume) == {"chroma.sqlite3": b"right place"}


def test_a_container_used_again_after_its_import_is_copied_again(docker, run):
    volume, start = run
    docker.add("aaa", OLD)
    start()
    docker.add("aaa", {"chroma.sqlite3": b"used again"}, started="t2")
    assert start() == 0
    assert (volume / "chroma.sqlite3").read_bytes() == b"used again"
    (aside,) = volume.glob("before-import-*")
    assert _files(aside) == OLD


def test_a_failed_copy_stops_the_start_and_can_be_repeated(docker, run):
    volume, start = run
    (volume / "chroma.sqlite3").write_bytes(b"present")
    docker.add("aaa", OLD)
    docker.archive_error = b"no space left on device"
    with pytest.raises(RuntimeError, match="no space left"):
        start()
    assert _files(volume) == {"chroma.sqlite3": b"present"}
    docker.archive_error = None
    assert start() == 0
    assert (volume / "chroma.sqlite3").read_bytes() == b"old"


def test_new_install_and_no_docker_access(docker, run, tmp_path):
    volume, start = run
    assert start() == 0
    assert importer.main(str(tmp_path / "missing.sock"), volume) == 0
    assert _files(volume) == {}
