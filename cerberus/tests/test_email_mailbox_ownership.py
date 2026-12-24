"""Mail routes and helpers must stay inside the calling user's own mailboxes."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import routes.email_helpers as eh
import routes.email_routes as er


@pytest.fixture
def mail_db(tmp_path, monkeypatch):
    """alice's and bob's own accounts, plus two nobody owns. `root` is admin."""
    import core.database as cdb
    engine = create_engine(f"sqlite:///{tmp_path}/app.db")
    cdb.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    monkeypatch.setattr(cdb, "SessionLocal", Session)
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda o: o in ("root", None, ""))
    monkeypatch.setattr(eh, "SETTINGS_FILE", tmp_path / "settings.json")

    def add(id, owner, user, **kw):
        fields = dict(id=id, owner=owner, name=id, enabled=True, is_default=False,
                      imap_host=f"imap.{id}", imap_user=user, from_address=user,
                      smtp_host=f"smtp.{id}", smtp_user=user, smtp_password="pw", imap_password="pw")
        fields.update(kw)
        db = Session()
        db.add(cdb.EmailAccount(**fields))
        db.commit()
        db.close()

    add("a-alice", "alice", "alice@example.com", is_default=True)
    add("a-bob", "bob", "bob@example.com", is_default=True)
    add("a-legacy", None, "boss@example.com")
    add("a-legacy2", "", "carol@example.com")
    add("a-off", "alice", "old@example.com", enabled=False)
    return SimpleNamespace(Session=Session, add=add, tmp=tmp_path)


@pytest.mark.parametrize("account", ["a-alice", "a-legacy", "a-legacy2", "missing"])
def test_other_and_unowned_accounts_look_missing_to_a_user(mail_db, account):
    with pytest.raises(HTTPException) as exc:
        eh._assert_owns_account(account, "bob")
    assert exc.value.status_code == 404
    with pytest.raises(eh.EmailNotConfiguredError):
        eh._get_email_config(account, owner="bob")


def test_own_unowned_by_address_admin_and_single_user_still_work(mail_db):
    eh._assert_owns_account("a-bob", "bob")
    eh._assert_owns_account("a-legacy2", "carol@example.com")
    eh._assert_owns_account("a-legacy", "root")
    eh._assert_owns_account("a-alice", "")
    assert eh._get_email_config("a-legacy", owner="root")["imap_host"] == "imap.a-legacy"
    assert eh._get_email_config("a-alice")["imap_host"] == "imap.a-alice"
    with pytest.raises(HTTPException):
        eh._assert_owns_account("a-alice", "root")


def test_a_named_account_never_turns_into_the_default_one(mail_db):
    """A scheduled mail whose account was removed used to go out as whoever
    happened to be the default."""
    for account in ("missing", "a-off"):
        with pytest.raises(eh.EmailNotConfiguredError):
            eh._get_email_config(account, owner="alice")
        with pytest.raises(eh.EmailNotConfiguredError):
            eh._get_email_config(account, owner="")


def test_operator_credentials_are_not_a_users_fallback(mail_db):
    (mail_db.tmp / "settings.json").write_text(json.dumps({"imap_host": "imap.operator", "imap_password": "s3cret"}))
    with pytest.raises(eh.EmailNotConfiguredError):
        eh._get_email_config(owner="dave")
    # The admin's fallback is an unowned mailbox first, then settings.json.
    import core.database as cdb
    with mail_db.Session() as db:
        db.query(cdb.EmailAccount).delete()
        db.commit()
    assert eh._get_email_config(owner="root")["imap_host"] == "imap.operator"


def test_config_route_stays_usable_without_an_account(mail_db, monkeypatch):
    import asyncio
    monkeypatch.setenv("CERBERUS_INPROCESS_POLLERS", "0")
    (mail_db.tmp / "settings.json").write_text(json.dumps({"imap_host": "imap.operator"}))
    router = er.setup_email_routes()
    get_config = next(r.endpoint for r in router.routes if r.path == "/api/email/config" and "GET" in r.methods)
    cfg = asyncio.run(get_config(owner="dave"))
    assert cfg["imap_host"] == "" and cfg["smtp_password"] == ""


def test_mailbox_address_cannot_spell_another_username(mail_db, monkeypatch):
    """imap_user/from_address are free text; they also select tag-cache rows."""
    mail_db.add("a-mallory", "mallory", "alice", is_default=True, smtp_user="")
    monkeypatch.setattr(er, "_other_usernames", lambda owner: {"alice", "bob"} - {owner})
    assert er._email_tag_owner_aliases("a-mallory", "mallory") == ["mallory"]
    assert er._email_tag_owner_aliases(None, "mallory") == ["mallory"]
    assert er._email_tag_owner_aliases("a-bob", "bob") == ["bob", "bob@example.com"]


def test_attachments_of_two_users_never_share_a_directory():
    dirs = {
        eh.attachment_extract_dir("INBOX", "42", owner="alice", account_id=None),
        eh.attachment_extract_dir("INBOX", "42", owner="bob", account_id=None),
        eh.attachment_extract_dir("INBOX", "42", owner="bob", account_id="work"),
        eh.attachment_extract_dir("INBOX", "42"),
    }
    assert len(dirs) == 4
    assert all(d.parent == eh.ATTACHMENTS_DIR.resolve() for d in dirs)
    evil = eh.attachment_extract_dir("../../x", "../y", owner="bob")
    assert evil.parent == eh.ATTACHMENTS_DIR.resolve()


def test_signed_reply_reads_the_source_mail_as_its_owner_and_by_uid():
    src = Path(eh.__file__).with_name("document_routes.py").read_text(encoding="utf-8")
    assert '_imap(doc.source_email_account_id or None, owner=user or "")' in src
    assert "conn.fetch(doc.source_email_uid" not in src


def test_admin_without_an_own_mailbox_falls_back_to_an_unowned_one(mail_db):
    """Briefs name no account. Mailboxes added while auth was off have no owner."""
    assert eh._get_email_config(owner="root")["account_id"] == "a-legacy"
    mail_db.add("a-root", "root", "root@example.com")
    assert eh._get_email_config(owner="root")["account_id"] == "a-root"
    for user, own in (("alice", "a-alice"), ("bob", "a-bob")):
        assert eh._get_email_config(owner=user)["account_id"] == own
    with pytest.raises(eh.EmailNotConfiguredError):
        eh._get_email_config(owner="dave")
