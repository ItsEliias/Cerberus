"""Carry ChromaDB data over from an install made before the `chroma` service.

The old compose service was called `chromadb` and kept its volume at
/chroma/chroma, but the image writes to /data. So the data lived only inside
that container, and Docker threw it away with the container. The service got a
new name so that `docker compose up` leaves the old container alone long enough
for this script to copy its /data into the volume.

Runs before every start of the `chroma` service and does nothing once the copy
is made. The old container is stopped, never removed. Standard library only.
"""
import http.client
import json
import os
import shutil
import socket
import sys
import tarfile
import time
import urllib.parse
from pathlib import Path

DOCKER_SOCKET = "/var/run/docker.sock"
DATA_DIR = Path("/data")
OLD_SERVICE = "chromadb"
DATABASE = "chroma.sqlite3"
MARKER = ".imported-containers"
TEMP = ".import-unfinished"
ASIDE = "before-import-"


class _DockerConnection(http.client.HTTPConnection):
    def __init__(self, socket_path):
        super().__init__("localhost")
        self._socket_path = socket_path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(self._socket_path)


def _request(socket_path, method, path, ok):
    """Return the open response. Raises RuntimeError for a status not in ok."""
    conn = _DockerConnection(socket_path)
    conn.request(method, path)
    response = conn.getresponse()
    if response.status not in ok:
        detail = response.read(500).decode("utf-8", "replace")
        raise RuntimeError(f"Docker answered {response.status} to {method} {path}: {detail}")
    return response


def _old_containers(socket_path, project):
    labels = [f"com.docker.compose.project={project}", f"com.docker.compose.service={OLD_SERVICE}"]
    filters = urllib.parse.quote(json.dumps({"label": labels}))
    found = json.load(_request(socket_path, "GET", f"/containers/json?all=1&filters={filters}", {200}))
    return [c["Id"] for c in sorted(found, key=lambda c: c["Created"])]


def _import_container(socket_path, container, data_dir):
    # A container that was started again after its import has newer data, so the
    # start time is part of what we remember.
    state = json.load(_request(socket_path, "GET", f"/containers/{container}/json", {200}))["State"]
    token = f"{container} {state['StartedAt']}"
    marker = data_dir / MARKER
    done = marker.read_text(encoding="utf-8").splitlines() if marker.exists() else []

    # Always stopped: the copy must not change halfway, and the new service
    # needs the port. Docker keeps an explicitly stopped container stopped.
    _request(socket_path, "POST", f"/containers/{container}/stop?t=30", {204, 304}).read()
    if token in done:
        return

    temp = data_dir / TEMP
    if temp.exists():
        shutil.rmtree(temp)
    archive = _request(socket_path, "GET", f"/containers/{container}/archive?path=/data", {200, 404})
    if archive.status == 200:
        temp.mkdir()
        with tarfile.open(fileobj=archive, mode="r|") as tar:
            tar.extractall(temp, filter="data")
    if (temp / "data" / DATABASE).exists():
        present = [p for p in data_dir.iterdir() if p.name not in (MARKER, TEMP) and not p.name.startswith(ASIDE)]
        if present:
            aside = data_dir / f"{ASIDE}{time.strftime('%Y%m%d-%H%M%S')}"
            aside.mkdir()
            for item in present:
                item.rename(aside / item.name)
            print(f"The volume already held data. It is kept in {aside.name}.")
        for item in (temp / "data").iterdir():
            item.rename(data_dir / item.name)
        print(f"Copied the document search data of the old container {container[:12]} into the volume.")
    if temp.exists():
        shutil.rmtree(temp)
    marker.write_text("\n".join([*done, token]) + "\n", encoding="utf-8")


def main(socket_path=DOCKER_SOCKET, data_dir=DATA_DIR):
    project = os.environ.get("COMPOSE_PROJECT_NAME", "")
    if not project:
        print("COMPOSE_PROJECT_NAME is not set, so no older install can be found.")
        return 1
    try:
        containers = _old_containers(socket_path, project)
    except OSError as exc:
        # No access to Docker from here. Nothing is lost: an old container, if
        # there is one, still has its data and keeps running.
        print(f"Can't look for data of an older install, because Docker isn't reachable: {exc}")
        return 0
    for container in containers:
        _import_container(socket_path, container, data_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
