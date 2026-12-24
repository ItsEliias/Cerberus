"""Connect-time DNS pinning (src/url_safety.py).

These tests talk to a real server on loopback and only fake the resolver, so
they exercise the actual sockets, httpcore pool and redirect handling.
"""

import asyncio
import gzip
import http.server
import socket
import threading
import zlib

import httpx
import pytest

from src import url_safety
from src.url_safety import (
    AsyncPinnedTransport,
    OutboundAddressBlocked,
    PinnedTransport,
    ResponseTooLarge,
    check_outbound_host,
    check_outbound_url,
    connect_outbound_tcp,
    safe_get,
)

_real_getaddrinfo = socket.getaddrinfo


@pytest.fixture(autouse=True)
def _no_proxy_env(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


@pytest.fixture
def server():
    """A loopback server. ``server.routes[path] = (status, headers, body)``."""
    routes, hits = {}, []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append((self.path, self.headers.get("Host"), dict(self.headers)))
            status, headers, body = routes.get(self.path, (200, {}, b"internal secret"))
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass

        do_POST = do_GET

        def log_message(self, *args):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.routes, srv.hits, srv.port = routes, hits, srv.server_address[1]
    threading.Thread(target=srv.serve_forever, args=(0.01,), daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def dns(monkeypatch):
    """``dns[name] = [answer, answer, ...]``; each lookup uses up one answer."""
    answers = {}

    def fake(host, port, *args, **kwargs):
        if host not in answers:
            return _real_getaddrinfo(host, port, *args, **kwargs)
        queue = answers[host]
        ips = queue.pop(0) if len(queue) > 1 else queue[0]
        return [
            (socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0))
            for ip in ips
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    return answers


async def _async_get(url, transport, **kwargs):
    async with httpx.AsyncClient(transport=transport, **kwargs) as client:
        return await client.get(url)


def _get(kind, url, client_kwargs=None, **transport_kwargs):
    if kind == "async":
        return asyncio.run(
            _async_get(url, AsyncPinnedTransport(**transport_kwargs), **(client_kwargs or {}))
        )
    with httpx.Client(transport=PinnedTransport(**transport_kwargs), **(client_kwargs or {})) as client:
        return client.get(url)


both = pytest.mark.parametrize("kind", ["sync", "async"])


@both
def test_rebinding_between_check_and_connect_is_refused(kind, server, dns):
    dns["rebind.example"] = [["93.184.216.34"], ["127.0.0.1"]]
    url = f"http://rebind.example:{server.port}/"
    assert check_outbound_url(url, block_private=True)[0] is True  # the check sees a public IP
    with pytest.raises(httpx.ConnectError, match="private/shared/loopback"):
        _get(kind, url, block_private=True)
    assert server.hits == []


@both
def test_rebinding_to_metadata_is_refused_under_local_first_policy(kind, dns):
    dns["rebind.example"] = [["192.168.1.9"], ["169.254.169.254"]]
    url = "http://rebind.example/latest/meta-data/"
    assert check_outbound_url(url)[0] is True
    with pytest.raises(httpx.ConnectError, match="link-local"):
        _get(kind, url)


@both
def test_name_is_resolved_once_per_connection(kind, server, dns):
    # A second answer would be blocked, so success proves only one was used.
    dns["once.example"] = [["127.0.0.1"], ["169.254.169.254"]]
    assert _get(kind, f"http://once.example:{server.port}/").text == "internal secret"


@both
def test_host_header_keeps_the_original_name(kind, server, dns):
    dns["named.example"] = [["127.0.0.1"]]
    _get(kind, f"http://named.example:{server.port}/x")
    assert server.hits[0][:2] == ("/x", f"named.example:{server.port}")


@both
def test_each_redirect_hop_is_judged(kind, server, dns):
    dns["start.example"] = [["127.0.0.1"]]
    dns["meta.example"] = [["169.254.169.254"]]
    server.routes["/go"] = (302, {"Location": "http://meta.example/latest/"}, b"")
    with pytest.raises(httpx.ConnectError, match="link-local"):
        _get(kind, f"http://start.example:{server.port}/go", {"follow_redirects": True})


@both
def test_one_blocked_answer_rejects_the_whole_name(kind, server, dns):
    dns["mixed.example"] = [["127.0.0.1", "169.254.169.254"]]
    with pytest.raises(httpx.ConnectError):
        _get(kind, f"http://mixed.example:{server.port}/")
    assert server.hits == []


@both
def test_mdns_link_local_answer_does_not_hide_the_lan_address(kind, server, dns):
    dns["nas.local"] = [["fe80::1%en0", "127.0.0.1"]]
    url = f"http://nas.local:{server.port}/"
    assert check_outbound_url(url)[0] is True
    assert _get(kind, url).status_code == 200
    dns["nas.local"] = [["fe80::1%en0"]]
    assert check_outbound_url(url)[0] is False
    with pytest.raises(httpx.ConnectError, match="link-local"):
        _get(kind, url)


@both
def test_falls_back_to_the_next_judged_address(kind, server, dns):
    dns["dual.example"] = [["127.0.0.2", "127.0.0.1"]]  # nothing listens on .2
    assert _get(kind, f"http://dual.example:{server.port}/").status_code == 200


@both
def test_loopback_stays_reachable_by_default(kind, server):
    assert _get(kind, f"http://localhost:{server.port}/").status_code == 200
    assert _get(kind, f"http://127.0.0.1:{server.port}/").status_code == 200
    assert _get(kind, f"http://0.0.0.0:{server.port}/").status_code == 200


@both
@pytest.mark.parametrize("host", [
    "169.254.169.254", "2852039166", "0xa9fea9fe", "[::ffff:169.254.169.254]",
    "[fd00:ec2::254]", "[fd20:ce::254]", "[fd00:c1::a9fe:a9fe]",
    "100.100.100.200", "168.63.129.16", "[64:ff9b::a9fe:a9fe]", "[2002:a9fe:a9fe::]",
])
def test_metadata_literals_are_refused(kind, host):
    with pytest.raises(httpx.ConnectError):
        _get(kind, f"http://{host}/", {"timeout": 2})


@both
def test_own_judge_replaces_the_policy(kind, server):
    url = f"http://127.0.0.1:{server.port}/"
    with pytest.raises(httpx.ConnectError, match="nope"):
        _get(kind, url, judge=lambda ip: "nope")


# --- body limits ---

@both
def test_body_over_the_limit_is_refused(kind, server):
    server.routes["/big"] = (200, {}, b"x" * 5000)
    url = f"http://127.0.0.1:{server.port}/big"
    with pytest.raises(ResponseTooLarge):
        _get(kind, url, max_bytes=4999)
    assert len(_get(kind, url, max_bytes=5000).content) == 5000


@both
@pytest.mark.parametrize("encoding,pack", [
    ("gzip", gzip.compress),
    ("deflate", zlib.compress),
])
def test_compressed_bomb_is_stopped_at_the_limit(kind, encoding, pack, server):
    server.routes["/bomb"] = (200, {"Content-Encoding": encoding}, pack(b"\0" * 20_000_000))
    with pytest.raises(ResponseTooLarge):
        _get(kind, f"http://127.0.0.1:{server.port}/bomb", max_bytes=1_000_000)


def _raw_deflate(data):
    packer = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    return packer.compress(data) + packer.flush()


@both
@pytest.mark.parametrize("encoding,pack", [
    ("gzip", gzip.compress),
    ("gzip", lambda d: gzip.compress(d[:7]) + gzip.compress(d[7:])),   # two members
    ("gzip", lambda d: gzip.compress(d) + b"\0" * 32),                 # padding after the end
    ("deflate", zlib.compress),
    ("deflate", _raw_deflate),
])
def test_compressed_bodies_decode_completely(kind, encoding, pack, server):
    data = bytes(range(256)) * 1000 + b"\0" * 300_000
    server.routes["/z"] = (200, {"Content-Encoding": encoding}, pack(data))
    response = _get(kind, f"http://127.0.0.1:{server.port}/z", max_bytes=5_000_000)
    assert response.content == data
    assert "content-encoding" not in response.headers


def test_decoder_survives_one_byte_chunks():
    data = b"hello world " * 500
    for encoding, body in (("gzip", gzip.compress(data) + gzip.compress(data)),
                           ("deflate", _raw_deflate(data * 2)), ("deflate", zlib.compress(data * 2))):
        limit = url_safety._BodyLimit(encoding, 1_000_000)
        assert b"".join(p for b in body for p in limit.feed(bytes([b]))) == data * 2


def test_unknown_encoding_is_refused_when_limited(server):
    server.routes["/br"] = (200, {"Content-Encoding": "br"}, b"??")
    with pytest.raises(httpx.DecodingError):
        safe_get(f"http://127.0.0.1:{server.port}/br", max_bytes=100)


# --- operator settings ---

@both
def test_operator_proxy_is_used_but_the_target_is_still_judged(kind, server, dns, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{server.port}")
    dns["public.example"] = [["93.184.216.34"]]
    dns["meta.example"] = [["169.254.169.254"]]
    assert _get(kind, "http://public.example/a").status_code == 200
    assert server.hits[0][0] == "http://public.example/a"  # absolute form: went via the proxy
    with pytest.raises(httpx.ConnectError):
        _get(kind, "http://meta.example/")
    assert len(server.hits) == 1
    with pytest.raises(httpx.ConnectError):
        _get(kind, "http://public.invalid/", trust_env=False)
    # Names only the proxy can resolve work where LAN addresses do, not in strict mode.
    assert _get(kind, "http://proxy-only.invalid/b").status_code == 200
    for url, strict in (("http://proxy-only.invalid/b", True), ("http://metadata.google.internal/", False)):
        with pytest.raises(httpx.ConnectError):
            _get(kind, url, block_private=strict)
    assert [hit[0] for hit in server.hits] == ["http://public.example/a", "http://proxy-only.invalid/b"]
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    _get(kind, f"http://127.0.0.1:{server.port}/direct")
    assert server.hits[-1][0] == "/direct"


def test_ssl_cert_file_is_honoured(tmp_path, monkeypatch):
    import certifi

    bundle = tmp_path / "ca.pem"
    one = open(certifi.where(), encoding="utf-8").read().split("-----END CERTIFICATE-----")[0]
    bundle.write_text(one + "-----END CERTIFICATE-----\n", encoding="utf-8")
    monkeypatch.setenv("SSL_CERT_FILE", str(bundle))
    transport = PinnedTransport()
    assert transport._pool._ssl_context.cert_store_stats()["x509"] == 1
    assert transport._pool._ssl_context.verify_mode.name == "CERT_REQUIRED"


# --- raw TCP and bare hosts (mail) ---

def test_connect_outbound_tcp(server, dns):
    dns["mail.example"] = [["127.0.0.1"], ["169.254.169.254"]]
    connect_outbound_tcp("mail.example", server.port, timeout=2).close()
    with pytest.raises(OutboundAddressBlocked):
        connect_outbound_tcp("mail.example", server.port, timeout=2)
    with pytest.raises(OutboundAddressBlocked):
        connect_outbound_tcp("127.0.0.1", server.port, timeout=2, block_private=True)


def test_check_outbound_host():
    resolver = {"mail.example": ["93.184.216.34"], "evil.example": ["169.254.169.254"],
                "::1": ["::1"], "127.0.0.1": ["127.0.0.1"]}.__getitem__
    assert check_outbound_host("mail.example", resolver=resolver)[0] is True
    assert check_outbound_host("evil.example", resolver=resolver)[0] is False
    assert check_outbound_host("[::1]", resolver=resolver)[0] is True
    assert check_outbound_host("127.0.0.1", block_private=True, resolver=resolver)[0] is False
    for bad in ("", "  ", None, 7, "a b", "http://mail.example", "mail.example/x", "u@h", "nope.example"):
        assert check_outbound_host(bad, resolver=resolver)[0] is False


def test_tls_still_checks_the_original_name(dns, tmp_path):
    import datetime
    import ssl

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "named.example")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(1).not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("named.example")]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    pem = tmp_path / "cert.pem"
    pem.write_bytes(
        cert.public_bytes(serialization.Encoding.PEM)
        + key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    )
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(pem)
    seen = []
    server_ctx.sni_callback = lambda sock, sni, ctx: seen.append(sni)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.socket = server_ctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, args=(0.01,), daemon=True).start()
    try:
        port = srv.server_address[1]
        dns["named.example"] = dns["other.example"] = [["127.0.0.1"]]
        trust = ssl.create_default_context(cafile=str(pem))
        assert safe_get(f"https://named.example:{port}/", verify=trust).status_code == 204
        assert seen == ["named.example"]
        with pytest.raises(httpx.ConnectError, match="(?i)certificate"):
            safe_get(f"https://other.example:{port}/", verify=trust)
    finally:
        srv.shutdown()
        srv.server_close()
