"""The agent's file tools must not read, write, find or list Cerberus's own
state or secret files, by any spelling, root, link or pattern."""

import asyncio
import json
import os
import shutil

import pytest

import src.agent_tools.filesystem_tools as fs
import src.tool_execution as te

NEEDLE = "needle"
SECRET_FILES = (
    "auth.json", "settings.json", "app.db", ".app_key", "desktop_settings.json",
    "ssh/config", "local/lib/site-packages/usercustomize.py", "mcp_oauth/token.json",
    "a_state_file_added_next_year.bin",
)


@pytest.fixture
def data(monkeypatch, tmp_path):
    """A fake data directory inside a root that is itself on the allowlist
    (tmp), so only the deny rule stands between the tools and the state."""
    import src.constants as constants

    root = tmp_path / "srv"
    data = root / "data"
    dirs = {
        "AGENT_WORKSPACE_DIR": data / "agent_workspace", "UPLOAD_DIR": data / "uploads",
        "MAIL_ATTACHMENTS_DIR": data / "mail-attachments", "PERSONAL_DIR": data / "personal_docs",
        "PERSONAL_UPLOADS_DIR": data / "personal_uploads", "GENERATED_IMAGES_DIR": data / "generated_images",
    }
    for name, path in dirs.items():
        monkeypatch.setattr(constants, name, str(path))
        path.mkdir(parents=True)
        (path / "ok.txt").write_text(f"{NEEDLE} {path.name}")
    monkeypatch.setattr(te, "DATA_DIR", str(data))
    monkeypatch.setattr(te, "AGENT_WORKSPACE_DIR", str(data / "agent_workspace"))
    monkeypatch.setattr(te, "_AGENT_WORKDIR", str(data / "agent_workspace"))
    monkeypatch.setattr("src.settings.get_setting", lambda key, default=None: [str(tmp_path)])
    for rel in SECRET_FILES:
        path = data / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{NEEDLE} state")
    (root / "project.txt").write_text(f"{NEEDLE} project")
    return data


def _run(tool, content):
    if isinstance(content, dict):
        content = json.dumps(content)
    return asyncio.run(tool().execute(content, {}))


def _no_rg(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)


# ── read, write, edit ──

@pytest.mark.parametrize("rel", SECRET_FILES)
def test_state_files_cannot_be_read_written_or_edited(data, rel):
    path = str(data / rel)
    before = (data / rel).read_text()
    for result in (
        _run(fs.ReadFileTool, path),
        _run(fs.WriteFileTool, f"{path}\npwned"),
        _run(fs.EditFileTool, {"path": path, "old_string": NEEDLE, "new_string": "x"}),
        _run(fs.GrepTool, {"pattern": NEEDLE, "path": path}),
    ):
        assert result["exit_code"] == 1 and NEEDLE not in json.dumps(result)
    assert (data / rel).read_text() == before


def test_new_state_files_cannot_be_planted(data):
    for rel in ("auth2.json", "local/lib/evil.pth", "skills/x/SKILL.md"):
        assert _run(fs.WriteFileTool, f"{data / rel}\nx")["exit_code"] == 1
        assert not (data / rel).exists()


def test_indirect_spellings_are_refused(data):
    ws = data / "agent_workspace"
    (ws / "link").symlink_to(data / "auth.json")
    (ws / "dirlink").symlink_to(data)
    for path in (ws / "link", ws / "dirlink" / "auth.json", f"{ws}/../auth.json", f"{data}/./auth.json"):
        assert _run(fs.ReadFileTool, str(path))["exit_code"] == 1, path


def test_state_is_matched_without_regard_to_case(data):
    # What a case-insensitive volume would hand back for /srv/DATA/auth.json.
    assert te._is_app_state_path(str(data.parent / "DATA" / "auth.json"))


def test_user_content_and_workspace_stay_usable(data):
    for folder in ("agent_workspace", "uploads", "mail-attachments", "personal_docs",
                   "personal_uploads", "generated_images"):
        assert NEEDLE in _run(fs.ReadFileTool, str(data / folder / "ok.txt"))["output"]
    assert _run(fs.WriteFileTool, f"{data / 'agent_workspace/new/a.txt'}\nhi")["exit_code"] == 0
    assert "agent_workspace" in _run(fs.GrepTool, NEEDLE)["output"]  # default root


def test_misconfigured_folder_does_not_reopen_the_state(data, monkeypatch):
    monkeypatch.setattr("src.constants.MAIL_ATTACHMENTS_DIR", str(data))
    assert te._is_app_state_path(str(data / "auth.json"))


# ── search and listing ──

@pytest.mark.parametrize("with_rg", [True, False])
def test_grep_over_a_parent_skips_state(data, monkeypatch, with_rg):
    if not with_rg:
        _no_rg(monkeypatch)
    elif not shutil.which("rg"):
        pytest.skip("rg not installed")
    for extra in ({}, {"glob": "*.json"}, {"glob": ".app_key"}, {"glob": "*"}):
        out = _run(fs.GrepTool, {"pattern": NEEDLE, "path": str(data.parent), **extra})["output"]
        assert f"{NEEDLE} state" not in out, extra
    out = _run(fs.GrepTool, {"pattern": NEEDLE, "path": str(data.parent)})["output"]
    assert "project.txt:1:needle project" in out and "uploads/ok.txt:1:" in out


def test_glob_and_ls_do_not_reveal_state(data):
    out = _run(fs.GlobTool, {"pattern": "*", "path": str(data.parent)})["output"]
    assert "project.txt" in out and "uploads/ok.txt" in out
    listing = _run(fs.LsTool, str(data.parent))["output"]
    assert "project.txt" in listing and "data/" not in listing
    for rel in SECRET_FILES:
        assert os.path.basename(rel) not in out
    assert _run(fs.LsTool, str(data))["exit_code"] == 1


def test_glob_pattern_cannot_climb_out_of_its_root(data):
    ws = str(data / "agent_workspace")
    outside = data.parent / "project.txt"
    for pattern in ("../../project.txt", "../auth.json", "../../../*", str(outside)):
        result = _run(fs.GlobTool, {"pattern": pattern, "path": ws})
        assert "project.txt" not in result.get("output", "").replace(repr(pattern), "")
        assert "auth.json" not in result.get("output", "").replace(repr(pattern), "")


# ── secret names anywhere ──

SECRET_NAMES = (".env", ".env.production", "id_rsa", "ID_RSA", "Id_Ed25519", "known_hosts",
                ".SSH/config", ".netrc", ".ssh/id_custom")


@pytest.mark.parametrize("with_rg", [True, False])
def test_secret_names_are_skipped_by_every_search(tmp_path, monkeypatch, with_rg):
    if not with_rg:
        _no_rg(monkeypatch)
    elif not shutil.which("rg"):
        pytest.skip("rg not installed")
    for rel in SECRET_NAMES + ("plain.txt", ".env.example"):
        path = tmp_path / rel
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"{NEEDLE} {rel}")
    (tmp_path / "alias.txt").symlink_to(tmp_path / "id_rsa")
    for glob in ("", "*", ".env*", "*[rR][sS][aA]", "**/.ssh/**", "known_hosts"):
        out = _run(fs.GrepTool, {"pattern": NEEDLE, "path": str(tmp_path), "glob": glob})["output"]
        for rel in SECRET_NAMES:
            assert f"{NEEDLE} {rel}\n" not in out + "\n", (glob, rel)
        assert "alias.txt" not in out
    assert "plain.txt" in _run(fs.GrepTool, {"pattern": NEEDLE, "path": str(tmp_path)})["output"]
    found = _run(fs.GlobTool, {"pattern": "*", "path": str(tmp_path)})["output"].split("\n")
    names = {os.path.relpath(p, tmp_path) for p in found}
    assert names & {*SECRET_NAMES, "alias.txt"} == set()
    assert {"plain.txt", ".env.example"} <= names


@pytest.mark.parametrize("path,sensitive", [
    ("/h/.SSH/x", True), ("/h/AUTHORIZED_KEYS", True), ("C:\\Users\\x\\.ssh\\id", True),
    ("/h/.ssh./x", True), ("/h/id_rsa ", True), ("/h/.Env", True), ("/h/.env.local", True),
    ("/h/.env.example", False), ("/h/environment.md", False), ("/h/id_rsa_notes.md", False),
    ("/h/settings.json", False),
])
def test_sensitive_names(path, sensitive):
    assert te._is_sensitive_path(path) is sensitive


def test_shell_and_file_tools_share_the_workspace():
    env = te._agent_subprocess_env()
    assert env["HOME"] == te._AGENT_WORKDIR
    assert not te._is_denied_tool_path(os.path.realpath(te._AGENT_WORKDIR))
