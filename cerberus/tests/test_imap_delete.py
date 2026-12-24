"""Deleting or moving a mail must never remove a different one."""
import pytest

import routes.email_helpers as eh
import routes.email_routes as er
from src.imap_delete import delete_uids, move_uids


class Mailbox:
    """INBOX with UIDs 10, 20, 30 (sequence numbers 1, 2, 3)."""

    def __init__(self, *, move=True, uidplus=True, copy_ok=True, store_ok=True, flagged=()):
        self.mail = {10: set(), 20: set(), 30: set()}
        for uid in flagged:
            self.mail[uid].add("\\Deleted")
        self.copied = []
        self.move, self.uidplus, self.copy_ok, self.store_ok = move, uidplus, copy_ok, store_ok

    def select(self, *a, **k): return "OK", [b"3"]
    def list(self): return "OK", [b'(\\Trash) "/" "Trash"']
    def logout(self): pass
    def copy(self, *a): raise AssertionError("sequence-number COPY")
    def store(self, *a): raise AssertionError("sequence-number STORE")

    def expunge(self):
        self.mail = {u: f for u, f in self.mail.items() if "\\Deleted" not in f}
        return "OK", []

    def uid(self, cmd, uids, *args):
        if cmd == "SEARCH":
            return "OK", [b" ".join(str(u).encode() for u, f in self.mail.items() if "\\Deleted" in f)]
        wanted = [int(u) for u in uids.split(b",") if int(u) in self.mail]
        if cmd == "FETCH":
            return "OK", [b"%d (UID %d FLAGS (%s))" % (i, u, " ".join(self.mail[u]).encode())
                          for i, u in enumerate(self.mail, 1) if u in wanted] or [None]
        if cmd == "MOVE":
            if not self.move:
                raise RuntimeError("BAD unknown command")
            self.copied += wanted
            for u in wanted: del self.mail[u]
            return "OK", []
        if cmd == "COPY":
            if not self.copy_ok:
                return "NO", []
            self.copied += wanted
            return "OK", []
        if cmd == "STORE":
            if args[0] == "+FLAGS" and not self.store_ok:
                return "NO", []
            for u in wanted:
                (self.mail[u].add if args[0] == "+FLAGS" else self.mail[u].discard)(args[1])
            return "OK", []
        if cmd == "EXPUNGE":
            if not self.uidplus:
                raise RuntimeError("BAD unknown command")
            for u in wanted:
                if "\\Deleted" in self.mail[u]: del self.mail[u]
            return "OK", []
        raise AssertionError(cmd)


@pytest.mark.parametrize("kw", [{}, {"move": False}, {"move": False, "uidplus": False}])
def test_move_takes_only_the_named_message(kw):
    box = Mailbox(**kw)
    assert move_uids(box, ["20"], '"Trash"') is True
    assert box.copied == [20] and set(box.mail) == {10, 30}


def test_another_apps_deleted_flag_does_not_cost_that_message():
    box = Mailbox(move=False, flagged=[10])
    assert move_uids(box, ["20"], '"Trash"') is True
    assert set(box.mail) == {10, 30}


def test_failed_copy_leaves_the_message_alone():
    box = Mailbox(move=False, copy_ok=False)
    assert move_uids(box, ["20"], '"Trash"') is False
    assert box.mail == {10: set(), 20: set(), 30: set()}


def test_without_uid_expunge_nothing_goes_when_others_are_flagged():
    box = Mailbox(move=False, uidplus=False, flagged=[10])
    assert delete_uids(box, ["20"]) is False
    assert box.mail == {10: {"\\Deleted"}, 20: set(), 30: set()}


def test_refused_store_reports_failure():
    box = Mailbox(store_ok=False)
    assert delete_uids(box, ["20"]) is False
    assert set(box.mail) == {10, 20, 30}


@pytest.mark.parametrize("bad", ["1:*", "*", "0", "x", "20 30"])
def test_only_plain_uids_are_accepted(bad):
    with pytest.raises(ValueError):
        delete_uids(Mailbox(), [bad])


def test_auto_spam_moves_the_message_it_judged(monkeypatch):
    """_imap_move got a UID but used sequence-number commands."""
    box = Mailbox(move=False)
    monkeypatch.setattr(eh, "_imap_connect", lambda *a, **k: box)
    assert eh._imap_move(b"20", "Junk") is True
    assert box.copied == [20] and set(box.mail) == {10, 30}


def test_stale_uid_does_not_hit_whatever_sits_at_that_position():
    box = Mailbox()
    assert er._store_email_flag(box, "2", "\\Deleted") is False
    assert er._move_email_message(box, "2", "Trash") is False
    assert box.mail == {10: set(), 20: set(), 30: set()}


@pytest.mark.parametrize("permanent,copy_ok,left", [
    (False, True, set()), (False, False, {10, 20, 30}), (True, False, set())])
async def test_clearing_reminders_keeps_mail_that_cannot_reach_trash(monkeypatch, permanent, copy_ok, left):
    from contextlib import contextmanager
    box = Mailbox(move=False, copy_ok=copy_ok)
    real_uid = box.uid
    monkeypatch.setattr(box, "uid", lambda cmd, *a: ("OK", [b" ".join(b"%d" % u for u in box.mail)])
                        if cmd == "SEARCH" and a[1] != "DELETED" else real_uid(cmd, *a))
    box.list = lambda: ("OK", [b'(\\Trash) "/" "Trash"', b'(\\Sent) "/" "INBOX"'])

    @contextmanager
    def imap(*a, **k):
        yield box

    monkeypatch.setenv("CERBERUS_INPROCESS_POLLERS", "0")
    monkeypatch.setattr(er, "_get_email_config", lambda *a, **k: {})
    monkeypatch.setattr(er, "_imap", imap)
    monkeypatch.setattr(box, "select", lambda name, **k: ("OK", []) if name == '"INBOX"' else ("NO", []))
    clear = next(r.endpoint for r in er.setup_email_routes().routes if r.path.endswith("/cerberus/reminders"))
    out = await clear(account_id=None, permanent=permanent, owner="alice")
    assert set(box.mail) == left
    assert out["deleted"] == 3 - len(left)
