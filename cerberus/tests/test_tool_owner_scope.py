"""Agent tools must stay inside the data and privileges of the session owner."""

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

import core.auth
import src.ai_interaction as ai
import src.tool_execution as te
import src.tool_implementations as ti
from src.tool_security import NON_ADMIN_BLOCKED_TOOLS, blocked_tools_for_owner


@pytest.fixture(autouse=True)
def auth(monkeypatch):
    class FakeAuth:
        is_configured = True

        def get_privileges(self, _user):
            return {}

        def is_admin(self, user):
            return user == "root"

    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setattr(core.auth, "AuthManager", FakeAuth)


# ── Cookbook reads carry admin reach ──

COOKBOOK_READS = (
    "list_cached_models", "list_served_models", "tail_serve_output", "list_downloads",
    "search_hf_models", "list_serve_presets", "list_cookbook_servers", "adopt_served_model",
)


@pytest.mark.parametrize("tool", COOKBOOK_READS)
def test_cookbook_reads_are_admin_only(monkeypatch, tool):
    async def handler(content, owner=None):
        calls.append(owner)
        return {"output": "ok", "exit_code": 0}

    calls = []
    monkeypatch.setattr(ti, f"do_{tool}", handler)
    block = SimpleNamespace(tool_type=tool, content='{"host": "root@10.0.0.5"}')
    assert asyncio.run(te.execute_tool_block(block, owner="alice"))[1]["exit_code"] == 1
    assert calls == []
    assert asyncio.run(te.execute_tool_block(block, owner="root"))[1]["exit_code"] == 0
    assert calls == ["root"]
    assert tool in NON_ADMIN_BLOCKED_TOOLS and tool in blocked_tools_for_owner("alice")


# ── other people's sessions ──

@pytest.mark.parametrize("caller,sess_owner,found", [
    ("alice", "alice", True), ("alice", "bob", False), ("alice", None, False), (None, None, True),
])
def test_send_to_session_needs_an_exact_owner(monkeypatch, caller, sess_owner, found):
    class Session(SimpleNamespace):
        def get_context_messages(self):
            opened.append(self.owner)
            raise RuntimeError("stop before the model call")

    opened = []
    sess = Session(owner=sess_owner, name="s", history=[], model="m", endpoint_url="", headers={})
    monkeypatch.setattr(ai, "_session_manager", SimpleNamespace(get_session=lambda sid: sess))
    result = asyncio.run(ai.do_send_to_session("s1\nhello", owner=caller))
    assert bool(opened) is found
    assert ("not found" in result["error"]) is not found


# ── deep research ──

@pytest.fixture
def research(monkeypatch, tmp_path):
    for owner in ("alice", "bob", None):
        name = owner or "legacy"
        (tmp_path / f"{name}.json").write_text(json.dumps(
            {"query": f"q-{name}", "result": f"secret-{name}", **({"owner": owner} if owner else {})}))
    monkeypatch.setattr(ti, "DEEP_RESEARCH_DIR", str(tmp_path))
    return tmp_path


def _research(owner, **args):
    return asyncio.run(ti.do_manage_research(json.dumps(args), owner=owner))


def test_manage_research_is_scoped_to_the_owner(research):
    listing = _research("alice", action="list")["output"]
    assert "q-alice" in listing and "q-bob" not in listing and "q-legacy" not in listing
    assert "secret-alice" in _research("alice", action="read", id="alice")["output"]
    for other in ("bob", "legacy"):
        assert "not found" in _research("alice", action="read", id=other)["error"]
        assert "not found" in _research("alice", action="delete", id=other)["error"]
        assert (research / f"{other}.json").exists()
    assert _research("alice", action="delete", id="alice")["exit_code"] == 0


def test_manage_research_single_user_sees_everything(research, monkeypatch):
    # No owner while accounts are on is not single-user mode: show nothing.
    assert "q-alice" not in _research(None, action="list")["output"]
    monkeypatch.setenv("AUTH_ENABLED", "false")
    listing = _research(None, action="list")["output"]
    assert "q-alice" in listing and "q-legacy" in listing


@pytest.mark.parametrize("owner,removed", [("alice", False), (None, False), ("root", True)])
def test_tidy_research_only_clears_unattributable_files_for_admins(monkeypatch, tmp_path, owner, removed):
    import src.builtin_actions as actions

    broken = tmp_path / "x.json"
    broken.write_text("")
    monkeypatch.setattr(actions, "DEEP_RESEARCH_DIR", str(tmp_path))
    if removed:
        asyncio.run(actions.action_tidy_research(owner))
    else:
        with pytest.raises(actions.TaskNoop):
            asyncio.run(actions.action_tidy_research(owner))
    assert broken.exists() is not removed


# ── image edits ──

@pytest.mark.parametrize("action", ["../cerberus/ce/wipe-personal-data", "a/b", "%2e%2e/x", "a?b", ""])
def test_edit_image_action_cannot_leave_the_gallery(monkeypatch, action):
    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", lambda **_kw: pytest.fail("request was sent"))
    result = asyncio.run(ti.do_edit_image(json.dumps({"image_id": "i", "action": action})))
    assert result["exit_code"] == 1


# ── check-in calendar digest ──

@pytest.mark.parametrize("owner,auth_enabled,expected", [
    ("alice", "true", ["alice"]), (None, "true", ["none"]), (None, "false", ["alice", "bob", "none"]),
])
def test_checkin_calendar_is_scoped_to_the_owner(monkeypatch, owner, auth_enabled, expected):
    import core.database as cdb
    from src.task_scheduler import _checkin_calendar_events
    from tests.helpers.sqlite_db import make_temp_sqlite

    monkeypatch.setenv("AUTH_ENABLED", auth_enabled)
    factory, engine, _tmp = make_temp_sqlite(cdb.Base.metadata)
    db = factory()
    when = datetime(2026, 1, 1, 9)
    for who in ("alice", "bob", None):
        name = who or "none"
        db.add(cdb.CalendarCal(id=name, owner=who, name=name))
        db.add(cdb.CalendarEvent(uid=name, calendar_id=name, summary=name, dtstart=when, dtend=when))
    db.commit()
    events = _checkin_calendar_events(db, owner, datetime(2026, 1, 1), datetime(2026, 1, 2))
    assert sorted(e.summary for e in events) == expected
    db.close()
    engine.dispose()


# ── memory ids ──

@pytest.mark.parametrize("content", ["edit\n\nnew text", "delete\n\nx", "edit\n   \nnew text"])
def test_blank_memory_id_does_not_hit_the_first_memory(monkeypatch, content):
    saved = []
    manager = SimpleNamespace(load_all=lambda: [{"id": "abc", "text": "keep", "owner": "alice"}],
                              save=saved.append)
    monkeypatch.setattr(ai, "_memory_manager", manager)
    assert "error" in asyncio.run(ai.do_manage_memory(content, owner="alice"))
    assert saved == []
