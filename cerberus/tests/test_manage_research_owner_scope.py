"""The manage_research agent tool only touches the caller's own reports."""
import json

import pytest

from src import tool_implementations as ti
from src import tool_security


@pytest.fixture
def library(tmp_path, monkeypatch):
    data = tmp_path / "deep_research"
    data.mkdir()
    for rid, owner in (("rp-alice", "alice"), ("rp-bob", "bob"), ("rp-old", None)):
        (data / f"{rid}.json").write_text(
            json.dumps({"query": f"topic {rid}", "result": f"body {rid}", "owner": owner})
        )
    monkeypatch.setattr(ti, "DEEP_RESEARCH_DIR", str(data))
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setattr(tool_security, "owner_is_admin_or_single_user", lambda o: o == "admin")
    return data


async def _run(owner, **args):
    return await ti.do_manage_research(json.dumps(args), owner=owner)


async def test_list_shows_only_own_reports(library):
    out = (await _run("alice", action="list"))["output"]
    assert "rp-alice" in out
    assert "rp-bob" not in out and "rp-old" not in out


@pytest.mark.parametrize("owner", ["alice", "admin", None, ""])
@pytest.mark.parametrize("action", ["read", "delete"])
async def test_other_users_report_is_not_found(library, owner, action):
    res = await _run(owner, action=action, id="rp-bob")
    assert "not found" in res["error"]
    assert (library / "rp-bob.json").exists()


async def test_owner_reads_and_deletes_own_report(library):
    assert "body rp-alice" in (await _run("alice", action="read", id="rp-alice"))["output"]
    assert (await _run("alice", action="delete", id="rp-alice"))["exit_code"] == 0
    assert not (library / "rp-alice.json").exists()


async def test_reports_without_an_owner_are_admin_only(library):
    assert "body rp-old" in (await _run("admin", action="read", id="rp-old"))["output"]
    assert "error" in await _run("alice", action="read", id="rp-old")


async def test_auth_off_sees_everything(library, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    out = (await _run(None, action="list"))["output"]
    assert all(rid in out for rid in ("rp-alice", "rp-bob", "rp-old"))


async def test_link_out_of_the_folder_is_not_followed(library, tmp_path):
    secret = tmp_path / "settings.json"
    secret.write_text(json.dumps({"owner": "alice", "result": "secret"}))
    (library / "rp-link.json").symlink_to(secret)
    assert "error" in await _run("alice", action="read", id="rp-link")
