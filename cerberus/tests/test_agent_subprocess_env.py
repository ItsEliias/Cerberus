"""Agent-run host subprocesses must not inherit Cerberus's credentials.

Ported from odysseus 2a3d0c6: the env handed to bash/python tools on the host
backend is built from an allowlist, never from os.environ wholesale.
"""

from src import tool_execution


def test_agent_env_drops_credentials(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-leak")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "bot-should-not-leak")
    monkeypatch.setenv("DATABASE_URL", "postgres://u:p@h/db")
    monkeypatch.setenv("CERBERUS_ADMIN_PASSWORD", "nope")
    monkeypatch.setenv("SANDBOX_API_KEY", "nope")

    env = tool_execution._agent_subprocess_env()

    for name in ("ANTHROPIC_API_KEY", "DISCORD_BOT_TOKEN", "DATABASE_URL",
                 "CERBERUS_ADMIN_PASSWORD", "SANDBOX_API_KEY"):
        assert name not in env
    assert "sk-should-not-leak" not in env.values()


def test_agent_env_keeps_what_a_shell_needs(monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("LANG", "en_AU.UTF-8")

    env = tool_execution._agent_subprocess_env()

    assert env["PATH"] == "/usr/bin:/bin"
    assert env["LANG"] == "en_AU.UTF-8"
    assert env["HOME"] == tool_execution._AGENT_WORKDIR
    assert env["TERM"] == "xterm-256color"


def test_agent_env_is_used_by_direct_fallback():
    import inspect
    src = inspect.getsource(tool_execution._direct_fallback)
    assert "_agent_subprocess_env()" in src
    assert "**os.environ" not in src
