"""A loopback HTTP server that ``rebind.example`` resolves to at connect time."""

import http.server
import socket
import threading
from types import SimpleNamespace

import pytest

from src import url_safety

HOST = "rebind.example"


@pytest.fixture
def sink(monkeypatch):
    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def _answer(self):
            hits.append((self.command, self.path))
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            body = b'{"data": [], "choices": [{"message": {"content": "leaked"}}]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_PUT = do_DELETE = do_REPORT = do_PROPFIND = _answer

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)

    real = socket.getaddrinfo

    def fake(host, port, *args, **kwargs):
        if host in (HOST, HOST.encode()):
            host = "127.0.0.1"
        return real(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    monkeypatch.setattr(
        url_safety, "check_outbound_url", lambda *a, **k: (True, "ok")
    )
    yield SimpleNamespace(
        hits=hits, port=server.server_address[1], url=f"http://{HOST}:{server.server_address[1]}"
    )
    server.shutdown()
    server.server_close()
