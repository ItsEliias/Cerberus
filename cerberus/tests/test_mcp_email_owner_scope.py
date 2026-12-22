"""The email MCP server is one process for all users: each call must say who for."""
import json
import sqlite3
from types import SimpleNamespace

import pytest

pytest.importorskip("mcp")

import mcp_servers.email_server as es
from src.email_mcp_args import with_email_owner


@pytest.fixture
def accounts(tmp_path, monkeypatch):
    db = tmp_path / "app.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE email_accounts (id TEXT, owner TEXT, name TEXT, is_default INT, enabled INT, "
        "imap_host TEXT, imap_port INT, imap_user TEXT, imap_password TEXT, imap_starttls INT, "
        "smtp_host TEXT, smtp_port INT, smtp_security TEXT, smtp_user TEXT, smtp_password TEXT, "
        "from_address TEXT, created_at TEXT)")

    def add(id, owner, user, default=0, password="pw"):
        conn.execute("INSERT INTO email_accounts VALUES (?,?,?,?,1,?,993,?,?,0,?,465,'ssl',?,?,?,?)",
                     (id, owner, id, default, f"imap.{id}", user, password, f"smtp.{id}", user, password, user, id))
        conn.commit()

    monkeypatch.setattr(es, "_db_path", lambda: db)
    monkeypatch.setattr(es, "DATA_DIR", tmp_path)
    monkeypatch.setattr(es, "_SETTINGS_FILE", str(tmp_path / "settings.json"))
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda o: o == "root")
    monkeypatch.delenv("CERBERUS_MCP_EMAIL_OWNER", raising=False)
    return add


async def _call(name, args, owner=None, single_user=False):
    args = dict(args)
    if owner:
        args["_cerberus_owner"] = owner
    if single_user:
        args["_cerberus_single_user"] = True
    return (await es.call_tool(name, args))[0].text


async def test_accounts_are_listed_per_user(accounts):
    accounts("work", "alice", "alice@example.com", 1)
    accounts("home", "bob", "bob@example.com")
    text = await _call("list_email_accounts", {}, "bob")
    assert "bob@example.com" in text and "alice" not in text


async def test_call_without_a_user_is_refused_when_accounts_have_owners(accounts):
    accounts("work", "alice", "alice@example.com", 1)
    for tool, args in (("list_email_accounts", {}), ("list_emails", {}), ("read_email", {"uid": "1"}),
                       ("send_email", {"to": "x@example.com", "subject": "s", "body": "b"})):
        assert "needs to know which user" in await _call(tool, args)


async def test_single_user_mode_and_unowned_accounts_need_no_user(accounts, monkeypatch):
    accounts("old", None, "me@example.com", 1)
    assert "me@example.com" in await _call("list_email_accounts", {})
    accounts("work", "alice", "alice@example.com")
    text = await _call("list_email_accounts", {}, single_user=True)
    assert "alice@example.com" in text and "me@example.com" in text
    monkeypatch.setenv("CERBERUS_MCP_EMAIL_OWNER", "alice")
    assert "alice@example.com" in await _call("list_email_accounts", {})


@pytest.mark.parametrize("selector", ["work", "alice@example.com", "alice"])
async def test_another_users_account_cannot_be_selected(accounts, monkeypatch, selector):
    accounts("work", "alice", "alice@example.com", 1)
    accounts("home", "bob", "robert@corp.test")
    dialed = []
    monkeypatch.setattr(es.imaplib, "IMAP4_SSL", lambda host, *a, **k: dialed.append(host))
    monkeypatch.setattr(es.smtplib, "SMTP_SSL", lambda host, *a, **k: dialed.append(host))
    for tool, args in (("read_email", {"uid": "1"}), ("list_emails", {}), ("search_emails", {"query": "x"}),
                       ("delete_email", {"uid": "1"}), ("download_attachment", {"uid": "1", "index": 0}),
                       ("send_email", {"to": "x@example.com", "subject": "s", "body": "b"})):
        text = await _call(tool, {**args, "account": selector}, "bob")
        assert "not found" in text and "alice@example.com" not in text.replace(repr(selector), "")
    assert dialed == []


def _config(owner, account=None):
    token = es._CURRENT_OWNER.set(owner)
    try:
        return es._load_config(account)
    finally:
        es._CURRENT_OWNER.reset(token)


def test_defaults_and_credentials_stay_with_their_user(accounts, monkeypatch):
    monkeypatch.setenv("IMAP_PASSWORD", "operator-secret")
    monkeypatch.setenv("IMAP_HOST", "imap.operator")
    accounts("orphan", None, "boss@example.com", 1)
    accounts("work", "alice", "alice@example.com", 1)
    accounts("mine", "root", "root@example.com")
    accounts("blank", "bob", "bob@example.com", password="")
    assert _config("alice")["imap_host"] == "imap.work"
    # An unowned default never outranks the admin's own account.
    assert _config("root")["imap_host"] == "imap.mine"
    assert _config("root", "orphan")["imap_host"] == "imap.orphan"
    # A user's incomplete account is not completed with the operator's password.
    assert _config("bob")["imap_password"] == ""
    with pytest.raises(ValueError):
        _config("bob", "orphan")
    with pytest.raises(ValueError):
        _config("dave")


def test_config_is_never_served_from_an_earlier_users_call(accounts):
    accounts("work", "alice", "alice@example.com", 1)
    accounts("home", "bob", "bob@example.com", 1)
    assert _config("alice")["imap_user"] == "alice@example.com"
    assert _config("bob")["imap_user"] == "bob@example.com"


def test_app_stamps_the_user_and_drops_forged_keys(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    forged = {"uid": "1", "_cerberus_owner": "alice", "_cerberus_single_user": True}
    assert with_email_owner("mcp__email__read_email", forged, "bob") == {"uid": "1", "_cerberus_owner": "bob"}
    assert with_email_owner("mcp__email__read_email", forged, None) == {"uid": "1"}
    assert with_email_owner("mcp__other__tool", forged, "bob") is forged
    monkeypatch.setenv("AUTH_ENABLED", "false")
    assert with_email_owner("mcp__email__x", {}, "") == {"_cerberus_single_user": True}


@pytest.mark.parametrize("content,sent", [
    ('{"uid": "1", "_cerberus_owner": "alice"}', {"uid": "1", "_cerberus_owner": "root"}),
    ("", {"_cerberus_owner": "root"}),
    ('["1"]', None), ("uid 1", None),
])
async def test_agent_tool_dispatch_passes_the_user(monkeypatch, content, sent):
    import src.tool_execution as te
    from src.agent_tools import ToolBlock
    calls = []

    class Mcp:
        async def call_tool(self, name, args):
            calls.append(args)
            return {"exit_code": 0, "stdout": ""}

    monkeypatch.setattr(te, "get_mcp_manager", lambda: Mcp())
    monkeypatch.setattr(te, "_owner_is_admin", lambda o: True)
    _, result = await te.execute_tool_block(ToolBlock("mcp__email__read_email", content), owner="root")
    assert calls == ([sent] if sent is not None else [])
    assert bool(result.get("error")) is (sent is None)


def test_malformed_native_email_call_is_dropped():
    from src.tool_schemas import function_call_to_tool_block
    for name in ("list_emails", "mcp__email__read_email"):
        assert function_call_to_tool_block(name, json.dumps(["1"])) is None


def test_attachments_are_extracted_inside_the_attachment_root(accounts, tmp_path, monkeypatch):
    accounts("home", "bob", "bob@example.com", 1)
    root = tmp_path / "att"
    monkeypatch.setattr(es, "MAIL_ATTACHMENTS_DIR", str(root))
    raw = (b"Content-Type: multipart/mixed; boundary=b\r\n\r\n--b\r\nContent-Type: text/plain\r\n\r\nhi\r\n"
           b"--b\r\nContent-Disposition: attachment; filename=a.txt\r\nContent-Type: text/plain\r\n\r\nx\r\n--b--\r\n")

    class Conn:
        def select(self, *a, **k): return "OK", []
        def uid(self, *a): return "OK", [(b"1", raw)]
        def logout(self): pass

    monkeypatch.setattr(es, "_imap_connect", lambda account=None: Conn())
    token = es._CURRENT_OWNER.set("bob")
    try:
        out = es._download_attachment("1", 0, folder="../../../../tmp/evil")
    finally:
        es._CURRENT_OWNER.reset(token)
    assert out["path"].startswith(str(root.resolve()))


@pytest.mark.parametrize("owner,tool,called", [
    ("bob", "mcp__email__send_email", True),
    ("bob", "mcp__gmail__send_message", False),
    ("root", "mcp__gmail__send_message", True),
])
async def test_task_delivery_runs_as_the_task_owner(monkeypatch, owner, tool, called):
    """Task output targets are free text, so they must not reach further than chat does."""
    from src.task_scheduler import TaskScheduler
    seen = []

    class Mcp:
        async def call_tool(self, name, args):
            seen.append((name, args))
            return {"exit_code": 0}

    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda o: o == "root")
    monkeypatch.setattr("src.tool_utils.get_mcp_manager", lambda: Mcp())
    monkeypatch.setattr("routes.email_helpers._get_email_config",
                        lambda account_id=None, owner="": {"from_address": f"{owner}@example.com"})
    task = SimpleNamespace(id="t", name="n", owner=owner)
    await TaskScheduler._deliver_via_mcp(SimpleNamespace(), tool, task, "body")
    assert bool(seen) is called
    if tool.startswith("mcp__email__"):
        assert seen[0][1]["_cerberus_owner"] == "bob"
        assert seen[0][1]["to"] == "bob@example.com"
