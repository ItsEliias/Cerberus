"""Mail connections check the server certificate, against real TLS sockets."""
import datetime
import ipaddress
import json
import socket
import ssl
import threading
from io import StringIO

import pytest

import routes.email_helpers as eh
import src.email_tls as tls
import src.mail_transport as mail_transport


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("EMAIL_CA_BUNDLE", raising=False)
    monkeypatch.delenv("EMAIL_TLS_INSECURE_HOSTS", raising=False)


@pytest.fixture
def remote(monkeypatch):
    """Treat 127.0.0.1 as if it were some other machine."""
    monkeypatch.setattr(tls, "_is_this_machine", lambda host: False)


@pytest.fixture(scope="module")
def pem(tmp_path_factory):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "bridge")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
            .sign(key, hashes.SHA256()))
    path = tmp_path_factory.mktemp("tls") / "cert.pem"
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return str(path)


@pytest.fixture
def server(pem):
    """A one-connection mail server with a self-signed certificate. Records
    every line it receives after the TLS handshake."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(pem)
    started = []

    def start(protocol, implicit):
        sock = socket.create_server(("127.0.0.1", 0))
        lines = []

        def talk(conn):
            f = conn.makefile("rwb", buffering=0)
            for raw in f:
                line = raw.decode().strip()
                lines.append((isinstance(conn, ssl.SSLSocket), line))
                word = line.upper()
                if protocol == "smtp":
                    if word.startswith("EHLO"):
                        f.write(b"250-x\r\n250-STARTTLS\r\n250 AUTH PLAIN\r\n")
                    elif word == "STARTTLS":
                        f.write(b"220 go\r\n")
                        return "upgrade"
                    elif word == "DATA":
                        f.write(b"354 go\r\n")
                    elif word == "QUIT":
                        f.write(b"221 bye\r\n")
                        return None
                    elif word.startswith("AUTH"):
                        f.write(b"235 ok\r\n")
                    elif word == "." or word.startswith(("MAIL", "RCPT")):
                        f.write(b"250 ok\r\n")
                else:
                    tag, cmd = line.split()[0], word.split()[1]
                    if cmd == "CAPABILITY":
                        f.write(b"* CAPABILITY IMAP4REV1 STARTTLS\r\n")
                    f.write(f"{tag} OK done\r\n".encode())
                    if cmd == "STARTTLS":
                        return "upgrade"

        def run():
            try:
                conn, _ = sock.accept()
                conn.settimeout(5)
                if implicit:
                    conn = ctx.wrap_socket(conn, server_side=True)
                conn.sendall(b"220 hi\r\n" if protocol == "smtp" else b"* OK hi\r\n")
                if talk(conn) == "upgrade":
                    talk(ctx.wrap_socket(conn, server_side=True))
            except (OSError, ValueError):
                pass

        t = threading.Thread(target=run, daemon=True)
        t.start()
        started.append((sock, t))
        return sock.getsockname()[1], lines

    yield start
    for sock, t in started:
        sock.close()
        t.join(timeout=5)


def _cfg(port, security):
    return {"smtp_host": "127.0.0.1", "smtp_port": port, "smtp_security": security,
            "smtp_user": "user", "smtp_password": "hunter2"}


@pytest.mark.parametrize("security", ["ssl", "starttls"])
def test_smtp_refuses_an_unknown_certificate_before_logging_in(server, remote, security):
    port, lines = server("smtp", security == "ssl")
    with pytest.raises(tls.MailTLSError) as exc:
        eh._send_smtp_message(_cfg(port, security), "a@example.com", ["b@example.com"], "hi", timeout=5)
    text = str(exc.value)
    assert "127.0.0.1" in text and "EMAIL_CA_BUNDLE" in text and "EMAIL_TLS_INSECURE_HOSTS" in text
    assert not any("AUTH" in line for _, line in lines)


def test_imap_starttls_refuses_an_unknown_certificate(server, remote):
    port, lines = server("imap", False)
    with pytest.raises(tls.MailTLSError):
        eh._open_imap_connection("127.0.0.1", port, starttls=True, timeout=5)
    assert not any(over_tls for over_tls, _ in lines)


@pytest.mark.parametrize("how", ["bundle", "opt-out", "same machine"])
def test_the_ways_to_accept_a_self_signed_server(server, pem, monkeypatch, how):
    if how != "same machine":
        monkeypatch.setattr(tls, "_is_this_machine", lambda host: False)
    if how == "bundle":
        monkeypatch.setenv("EMAIL_CA_BUNDLE", pem)
    if how == "opt-out":
        monkeypatch.setenv("EMAIL_TLS_INSECURE_HOSTS", "other.lan, 127.0.0.1")
    port, lines = server("smtp", True)
    eh._send_smtp_message(_cfg(port, "ssl"), "a@example.com", ["b@example.com"], "hi", timeout=5)
    assert any(over_tls and line.startswith("AUTH") for over_tls, line in lines)
    port, _ = server("imap", False)
    eh._open_imap_connection("127.0.0.1", port, starttls=True, timeout=5).shutdown()


def test_a_trusted_certificate_for_another_host_is_refused(server, pem, remote, monkeypatch):
    monkeypatch.setenv("EMAIL_CA_BUNDLE", pem)
    port, _ = server("smtp", True)
    # The name resolves to our server; only the certificate can tell them apart.
    monkeypatch.setattr(mail_transport, "connect_outbound_tcp",
                        lambda host, p, **kw: socket.create_connection(("127.0.0.1", port), 5))
    with pytest.raises(tls.MailTLSError):
        eh._send_smtp_message({**_cfg(port, "ssl"), "smtp_host": "mail.example.com"}, "a@x", ["b@x"], "hi")


@pytest.mark.parametrize("host,checked", [
    ("127.0.0.1", False), ("127.8.8.8", False), ("::1", False), ("[::1]", False), ("LocalHost", False),
    ("::ffff:127.0.0.1", False), ("host.docker.internal", False),
    ("imap.gmail.com", True), ("192.168.1.20", True), ("localhost.evil.com", True), ("127.0.0.1.evil.com", True),
    ("mail.home.lan", False), ("MAIL.home.lan.", False), ("imap.home.lan", True), ("", True), (None, True),
])
def test_which_hosts_are_checked(monkeypatch, host, checked):
    monkeypatch.setenv("EMAIL_TLS_INSECURE_HOSTS", " mail.home.lan ,, ")
    ctx = tls.mail_ssl_context(host)
    assert (ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname) is checked


def test_a_broken_bundle_setting_never_turns_checks_off(monkeypatch, tmp_path):
    monkeypatch.setenv("EMAIL_CA_BUNDLE", str(tmp_path / "missing.pem"))
    ctx = tls.mail_ssl_context("imap.example.com")
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname


def test_public_cas_are_present_even_if_python_finds_none(monkeypatch):
    monkeypatch.setattr(ssl, "create_default_context", lambda: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
    assert tls.mail_ssl_context("imap.gmail.com").cert_store_stats()["x509_ca"] > 50


@pytest.mark.parametrize("security", ["ssl", "starttls"])
def test_mcp_server_checks_too(server, remote, monkeypatch, security):
    pytest.importorskip("mcp")
    import mcp_servers.email_server as es
    port, lines = server("smtp", security == "ssl")
    with pytest.raises(tls.MailTLSError):
        es._smtp_connect(cfg=_cfg(port, security))
    assert not any("AUTH" in line for _, line in lines)
    for use_ssl in (True, False):
        port, _ = server("imap", use_ssl)
        monkeypatch.setattr(es, "_load_config", lambda account=None: {
            "imap_host": "127.0.0.1", "imap_port": port, "imap_ssl": use_ssl, "imap_starttls": not use_ssl})
        with pytest.raises(tls.MailTLSError):
            es._imap_connect()


@pytest.mark.parametrize("security", ["ssl", "starttls"])
async def test_the_settings_test_button_explains_the_problem(server, remote, monkeypatch, security):
    import routes.email_routes as er
    monkeypatch.setenv("CERBERUS_INPROCESS_POLLERS", "0")
    imap_port, _ = server("imap", False)
    smtp_port, _ = server("smtp", security == "ssl")

    class Req:
        async def json(self):
            return {"imap_host": "127.0.0.1", "imap_port": imap_port, "imap_user": "u", "imap_password": "p",
                    "imap_starttls": True, "smtp_host": "127.0.0.1", "smtp_port": smtp_port, "smtp_security": security}

    test = next(r.endpoint for r in er.setup_email_routes().routes if r.path.endswith("/accounts/test"))
    out = await test(Req(), owner="alice")
    assert out["ok"] is False
    for half in ("imap", "smtp"):
        assert "EMAIL_TLS_INSECURE_HOSTS." in out[half]["error"]


def test_mail_cli_checks_too(server, remote, monkeypatch, capsys):
    from tests.test_mail_cli_recipients import _load_mail_cli
    cli = _load_mail_cli(monkeypatch)
    port, lines = server("smtp", True)
    monkeypatch.setattr(cli, "_get_email_config", lambda account=None: {**_cfg(port, "ssl"), "from_address": "a@x"})
    monkeypatch.setattr("sys.stdin", StringIO("body"))
    args = cli._build_parser().parse_args(["send", "--to", "b@example.com", "--subject", "s"])
    with pytest.raises(SystemExit):
        cli.cmd_send(args)
    assert "not trusted" in capsys.readouterr().err
    assert not any("AUTH" in line for _, line in lines)
