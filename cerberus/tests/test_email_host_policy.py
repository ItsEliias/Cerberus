"""Address policy for user-supplied IMAP/SMTP hosts."""

import asyncio
import ipaddress
import socket
import threading
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import core.auth
import core.database as database
from core.database import EmailAccount
from routes import email_helpers, email_routes
from src import url_safety
from src.mail_transport import PinnedIMAP4, PinnedIMAP4_SSL, PinnedSMTP, PinnedSMTP_SSL

NAMES = {
    "mail.example": "93.184.216.34",
    "evil.example": "169.254.169.254",
    "lan.example": "192.168.1.20",
}


@pytest.fixture
def banner():
    """A plain TCP server that greets like a mail server."""
    seen = []
    listener = socket.create_server(("127.0.0.1", 0))

    def serve():
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            seen.append(1)
            conn.settimeout(1)
            try:
                conn.sendall(b"220 internal banner\r\n")
                while conn.recv(1024):
                    conn.sendall(b"250 ok\r\n")
            except OSError:
                pass
            conn.close()

    threading.Thread(target=serve, daemon=True).start()
    yield SimpleNamespace(port=listener.getsockname()[1], seen=seen)
    listener.close()


@pytest.fixture(autouse=True)
def dns(monkeypatch):
    real = socket.getaddrinfo

    def fake(host, *args, **kwargs):
        if str(host).endswith(".invalid"):
            raise socket.gaierror("no such host")
        return real(NAMES.get(host, host), *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    monkeypatch.delenv("EMAIL_BLOCK_PRIVATE_IPS", raising=False)
    monkeypatch.delenv("AUTH_ENABLED", raising=False)
    monkeypatch.setattr(core.auth, "AuthManager", lambda: SimpleNamespace(
        is_configured=True, is_admin=lambda user: user == "admin"))


@pytest.mark.parametrize("client", [PinnedIMAP4, PinnedIMAP4_SSL, PinnedSMTP, PinnedSMTP_SSL])
def test_mail_clients_judge_the_address_they_connect_to(client, banner, monkeypatch):
    with pytest.raises(OSError, match="private/shared/loopback"):
        client("127.0.0.1", banner.port, timeout=2, block_private=True)
    monkeypatch.setattr(url_safety, "_METADATA_IPS", {ipaddress.ip_address("127.0.0.1")})
    with pytest.raises(OSError, match="metadata"):
        client("localhost", banner.port, timeout=2)
    assert banner.seen == []


def test_local_mail_server_still_connects(banner):
    PinnedSMTP("127.0.0.1", banner.port, timeout=2).close()
    assert banner.seen == [1]


def test_who_may_use_private_mail_hosts(monkeypatch):
    blocked = email_helpers._private_mail_hosts_blocked
    assert (blocked("alice"), blocked("admin"), blocked("")) == (True, False, False)
    monkeypatch.setenv("EMAIL_BLOCK_PRIVATE_IPS", "true")
    assert (blocked("alice"), blocked("admin"), blocked("")) == (True, True, True)
    monkeypatch.setenv("EMAIL_BLOCK_PRIVATE_IPS", "false")
    assert blocked("alice") is False
    monkeypatch.delenv("EMAIL_BLOCK_PRIVATE_IPS")
    monkeypatch.setenv("AUTH_ENABLED", "false")
    assert blocked("alice") is False


@pytest.mark.parametrize("host,alice,admin", [
    ("mail.example", True, True), ("evil.example", False, False), ("169.254.169.254", False, False),
    ("lan.example", False, True), ("127.0.0.1", False, True),
    ("offline.invalid", False, True),  # judged again when it connects
    ("http://mail.example", False, False),
])
def test_hosts_accepted_when_saving(host, alice, admin):
    for owner, allowed in (("alice", alice), ("admin", admin)):
        for field in ("imap_host", "smtp_host"):
            assert (email_helpers._check_mail_hosts({field: host}, owner) is None) is allowed


@pytest.fixture
def call(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    database.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", Session)
    with Session() as db:
        db.add(EmailAccount(id="old", owner="alice", name="Old", imap_host="127.0.0.1", smtp_host="lan.example",
                            is_default=True, enabled=True))
        db.commit()
    monkeypatch.setattr(email_routes, "_start_poller", lambda *a, **k: None)
    monkeypatch.setattr(email_routes, "_save_settings", lambda s: None)
    router = email_routes.setup_email_routes()

    def run(method, path, *args, **kwargs):
        handler = next(r.endpoint for r in router.routes if r.path == path and method in r.methods)
        return asyncio.run(handler(*args, **kwargs))

    run.stored = lambda: Session().get(EmailAccount, "old").imap_host
    run.count = lambda: Session().query(EmailAccount).count()
    return run


def test_account_routes_refuse_unsafe_hosts(call):
    base = "/api/email/accounts"
    assert call("POST", base, {"name": "x", "imap_host": "lan.example"}, owner="alice")["ok"] is False
    assert call.count() == 1
    assert call("PUT", base + "/{account_id}", "old", {"imap_host": "192.168.1.1"}, owner="alice")["ok"] is False
    assert call("PUT", "/api/email/config", {"imap_host": "evil.example"}, owner="alice")["success"] is False
    assert call.stored() == "127.0.0.1"


def test_existing_local_account_can_still_be_edited(call):
    data = {"name": "Renamed", "imap_host": "127.0.0.1", "smtp_host": "lan.example"}
    assert call("PUT", "/api/email/accounts/{account_id}", "old", data, owner="alice")["ok"] is True
    assert call("PUT", "/api/email/config", {"imap_host": "127.0.0.1", "imap_user": "me"}, owner="alice")["success"]


def test_connection_test_is_not_a_port_scanner(call, banner):
    def test(owner, **body):
        async def json():
            return {"imap_user": "u", "imap_password": "p", "imap_starttls": False, **body}
        return call("POST", "/api/email/accounts/test", SimpleNamespace(json=json), owner=owner)

    result = test("alice", imap_host="127.0.0.1", imap_port=banner.port)
    assert result["ok"] is False and "banner" not in str(result)
    assert banner.seen == []
    # Their own saved local server, and any local server for the admin, still work.
    test("alice", account_id="old", imap_port=banner.port, smtp_host="mail.invalid")
    assert banner.seen == []  # one unsafe host refuses the whole request
    test("admin", imap_host="127.0.0.1", imap_port=banner.port)
    assert banner.seen


def test_connection_test_rechecks_a_rebinding_host(call, banner, monkeypatch):
    monkeypatch.setattr(email_routes, "_check_mail_hosts", lambda *a: None)  # was public when checked

    async def json():
        return {"imap_host": "127.0.0.1", "imap_port": banner.port, "imap_user": "u", "imap_password": "p",
                "smtp_host": "127.0.0.1", "smtp_port": banner.port, "smtp_security": "none"}

    result = call("POST", "/api/email/accounts/test", SimpleNamespace(json=json), owner="alice")
    assert result["imap"]["ok"] is False and result["smtp"]["ok"] is False
    assert banner.seen == []
