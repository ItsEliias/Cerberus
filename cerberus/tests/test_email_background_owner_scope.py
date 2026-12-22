"""Scheduled mail work reads and reports on the task owner's mail only."""
import json
import sqlite3
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import routes.email_helpers as eh
import routes.email_pollers as ep


@pytest.fixture
def mail(tmp_path, monkeypatch):
    import core.database as cdb
    engine = create_engine(f"sqlite:///{tmp_path}/app.db")
    cdb.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    monkeypatch.setattr(cdb, "SessionLocal", Session)
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda o: o == "root")
    monkeypatch.setattr(eh, "SETTINGS_FILE", tmp_path / "settings.json")
    (tmp_path / "settings.json").write_text(json.dumps({"email_auto_reply": True, "x": 1}))
    for mod in (eh, ep):
        monkeypatch.setattr(mod, "SCHEDULED_DB", tmp_path / "scheduled.db")
    eh._init_scheduled_db()

    def add(id, owner):
        db = Session()
        db.add(cdb.EmailAccount(id=id, owner=owner, name=id, enabled=True, is_default=True, imap_host=id,
                                imap_user=f"{id}@example.com", from_address=f"{id}@example.com",
                                smtp_host=id, smtp_user=id, smtp_password="pw"))
        db.commit()
        db.close()

    add("acct-alice", "alice")
    add("acct-bob", "bob")
    add("acct-none", None)
    return SimpleNamespace(path=tmp_path, add=add)


@pytest.mark.parametrize("owner,scanned", [
    ("alice", ["acct-alice"]), ("bob", ["acct-bob"]), ("root", ["acct-none"]), ("dave", []),
    ("", ["acct-alice", "acct-bob", "acct-none"]),
])
async def test_a_run_covers_only_the_owners_mailboxes(mail, monkeypatch, owner, scanned):
    seen = []

    async def single(days_back=1, account_id=None, progress_cb=None, owner="", ops=None):
        seen.append((account_id, owner, ops["email_auto_summarize"], ops["email_auto_reply"]))
        return f"summary of {account_id}"

    monkeypatch.setattr(ep, "_auto_summarize_pass_single", single)
    out = await ep._run_auto_summarize_once(do_summary=True, do_reply=False, owner=owner)
    assert sorted(a for a, *_ in seen) == scanned
    assert all(rest == [owner, True, False] for _, *rest in seen)
    if not scanned:
        assert out.startswith("Nothing to do")


async def test_a_run_leaves_the_saved_switches_alone(mail, monkeypatch):
    before = (mail.path / "settings.json").read_text()
    during = []

    async def single(**kw):
        during.append((mail.path / "settings.json").read_text())
        return ""

    monkeypatch.setattr(ep, "_auto_summarize_pass_single", single)
    await ep._run_auto_summarize_once(owner="alice")
    assert during == [before] and (mail.path / "settings.json").read_text() == before


async def test_a_single_pass_refuses_someone_elses_account(mail, monkeypatch):
    dialed = []
    monkeypatch.setattr(eh, "_open_imap_connection", lambda host, *a, **k: dialed.append(host))
    out = await ep._auto_summarize_pass_single(account_id="acct-alice", owner="bob",
                                               ops={"email_auto_summarize": True})
    assert out == "Error: Email account not found" and dialed == []


@pytest.mark.parametrize("name", ["summarize_emails", "draft_email_replies", "extract_email_events"])
async def test_builtin_mail_actions_pass_their_owner(monkeypatch, name):
    import src.builtin_actions as ba
    seen = []

    async def once(**kw):
        seen.append(kw["owner"])
        return "processed 1 new"

    monkeypatch.setattr(ep, "_run_auto_summarize_once", once)
    await getattr(ba, f"action_{name}")("alice")
    assert seen == ["alice"]


async def test_daily_brief_opens_the_owners_inbox(monkeypatch):
    import src.builtin_actions as ba
    seen = []

    def connect(account_id=None, owner=""):
        seen.append((account_id, owner))
        raise OSError("offline")

    monkeypatch.setattr(eh, "_imap_connect", connect)
    try:
        await ba.action_daily_brief("alice")
    except BaseException as e:  # noqa: BLE001 - TaskNoop is a BaseException
        assert type(e).__name__ == "TaskNoop"
    assert seen == [(None, "alice")]


def test_learned_signatures_migrate_and_stay_per_user(tmp_path, monkeypatch):
    db = tmp_path / "s.db"
    monkeypatch.setattr(eh, "SCHEDULED_DB", db)
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE sender_signatures (from_address TEXT PRIMARY KEY, signature_text TEXT, "
                 "sample_count INTEGER, last_built_at TEXT NOT NULL, model_used TEXT, source TEXT)")
    conn.execute("INSERT INTO sender_signatures VALUES ('s@example.com','old sig',3,'2026-01-01','m','llm')")
    conn.commit()
    conn.close()
    eh._init_scheduled_db()
    eh._init_scheduled_db()
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT owner, signature_text FROM sender_signatures").fetchall() == [("", "old sig")]
    for owner in ("alice", "bob"):
        conn.execute("INSERT INTO sender_signatures (from_address, owner, signature_text, last_built_at) "
                     "VALUES ('s@example.com', ?, ?, 'now')", (owner, f"seen by {owner}"))
    clause, params = eh._email_cache_owner_clause("bob")
    assert conn.execute(f"SELECT signature_text FROM sender_signatures WHERE {clause}", params).fetchall() == [("seen by bob",)]
    conn.close()


def _schedule(mail, sid, owner, account):
    conn = sqlite3.connect(mail.path / "scheduled.db")
    conn.execute("INSERT INTO scheduled_emails (id, to_addr, body, send_at, created_at, status, owner, account_id) "
                 "VALUES (?, 'x@example.com', 'b', '2020-01-01', '2020-01-01', 'pending', ?, ?)", (sid, owner, account))
    conn.commit()
    conn.close()


def test_a_scheduled_mail_only_goes_out_from_its_own_account(mail, monkeypatch):
    sent = []
    monkeypatch.setattr(ep, "_send_smtp_message", lambda cfg, *a, **k: sent.append(cfg["account_id"]))
    monkeypatch.setattr(ep, "_imap", lambda *a, **k: (_ for _ in ()).throw(OSError()))
    _schedule(mail, "ok", "alice", "acct-alice")
    _schedule(mail, "default", "bob", None)
    _schedule(mail, "gone", "", "acct-removed")
    _schedule(mail, "foreign", "bob", "acct-alice")
    _schedule(mail, "nobody", "", None)
    out = ep._scheduled_poll_once()
    assert sorted(out["sent"]) == ["default", "ok"]
    assert sorted(f["id"] for f in out["failed"]) == ["foreign", "gone", "nobody"]
    assert sorted(sent) == ["acct-alice", "acct-bob"]
