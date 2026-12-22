"""Background agent bash gets the same credential-free environment as foreground bash."""

import asyncio
import time

import pytest

from src import bg_jobs, tool_execution
from src.agent_tools import ToolBlock


@pytest.fixture
def job_dirs(tmp_path, monkeypatch):
    monkeypatch.setattr(bg_jobs, "_JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(bg_jobs, "_STORE", tmp_path / "bg_jobs.json")
    monkeypatch.setattr(tool_execution, "_AGENT_WORKDIR", str(tmp_path))
    monkeypatch.setattr(tool_execution, "_owner_is_admin", lambda _owner: True)


def test_background_bash_does_not_see_server_credentials(job_dirs, tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-leak")

    _, result = asyncio.run(tool_execution.execute_tool_block(
        ToolBlock("bash", '#!bg\necho "key=[$ANTHROPIC_API_KEY] home=[$HOME]"'),
        session_id="s1",
        owner=None,
    ))

    job_id = result["bg_job_id"]
    exit_path = tmp_path / "jobs" / f"{job_id}.exit"
    deadline = time.time() + 10
    while time.time() < deadline and not (exit_path.exists() and exit_path.read_text().strip()):
        time.sleep(0.05)
    output = (tmp_path / "jobs" / f"{job_id}.log").read_text()

    assert exit_path.read_text().strip() == "0"
    assert output.strip() == f"key=[] home=[{tmp_path}]"
