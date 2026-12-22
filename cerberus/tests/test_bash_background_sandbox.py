"""The `#!bg` marker must not carry a bash command out of the sandbox."""

import asyncio
from types import SimpleNamespace

import pytest

import src.bg_jobs as bg_jobs
import src.tool_execution as te
from src.agent_tools import sandbox_backend, subprocess_tools


@pytest.fixture
def launched(monkeypatch):
    calls = []

    def launch(command, **kwargs):
        calls.append((command, kwargs))
        return {"id": "job1"}

    monkeypatch.setattr(bg_jobs, "launch", launch)
    monkeypatch.setattr(te, "owner_is_admin_or_single_user", lambda owner: True)
    monkeypatch.setattr(te, "get_mcp_manager", lambda: None)
    return calls


def _bash(content):
    block = SimpleNamespace(tool_type="bash", content=content)
    return asyncio.run(te.execute_tool_block(block, session_id="s1", owner="root"))[1]


@pytest.mark.parametrize("marker", sorted(te._BG_MARKERS) + ["  #!BG  "])
def test_background_marker_stays_in_the_sandbox(launched, monkeypatch, marker):
    monkeypatch.setattr(subprocess_tools, "_SANDBOX_ENABLED", True)
    seen = []

    async def run_in_sandbox(command, **_kw):
        seen.append(command)
        return {"stdout": "done", "stderr": "", "exit_code": 0, "timed_out": False}

    monkeypatch.setattr(sandbox_backend, "run_in_sandbox", run_in_sandbox)
    assert _bash(f"{marker}\nid") == {"output": "done", "exit_code": 0}
    assert launched == [] and seen == ["id"]


def test_background_marker_fails_closed_when_sandbox_is_down(launched, monkeypatch):
    monkeypatch.setattr(subprocess_tools, "_SANDBOX_ENABLED", True)

    async def down(command, **_kw):
        raise sandbox_backend.SandboxUnavailableError("down")

    monkeypatch.setattr(sandbox_backend, "run_in_sandbox", down)
    assert _bash("#!bg\nid")["exit_code"] == 1
    assert launched == []


def test_host_background_job_gets_no_credentials(launched, monkeypatch):
    monkeypatch.setattr(subprocess_tools, "_SANDBOX_ENABLED", False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
    assert _bash("#!bg\nid")["bg_job_id"] == "job1"
    command, kwargs = launched[0]
    assert command == "id" and "PATH" in kwargs["env"]
    assert "OPENAI_API_KEY" not in kwargs["env"]


def test_launch_passes_the_environment_to_the_process(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(bg_jobs, "_JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(bg_jobs, "_STORE", tmp_path / "jobs.json")
    monkeypatch.setattr(bg_jobs.subprocess, "Popen",
                        lambda argv, **kw: seen.update(kw) or SimpleNamespace(pid=1))
    bg_jobs.launch("id", session_id="s", env={"PATH": "/bin"})
    assert seen["env"] == {"PATH": "/bin"}
