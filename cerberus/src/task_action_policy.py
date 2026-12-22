"""Shared privilege policy for scheduled task actions."""

from __future__ import annotations

from typing import Optional

# Actions that run a program on the Cerberus host (or over SSH from it).
HOST_SHELL_TASK_ACTIONS = frozenset({"run_local", "run_script", "ssh_command"})

# Host shell actions, plus the Cookbook launcher, which reaches admin-only
# model-serving routes with the internal tool token.
ADMIN_ONLY_TASK_ACTIONS = HOST_SHELL_TASK_ACTIONS | {"cookbook_serve"}


def is_admin_only_task_action(task_type: Optional[str], action: Optional[str]) -> bool:
    return (task_type or "llm") == "action" and (action or "") in ADMIN_ONLY_TASK_ACTIONS


def owner_has_admin_task_privileges(owner: Optional[str]) -> bool:
    """True for admins, the internal tool marker, and single-user installs."""
    try:
        from src.auth_helpers import _auth_disabled

        if _auth_disabled() or owner == "internal-tool":
            return True
        from core.auth import AuthManager

        auth = AuthManager()
        if not auth.is_configured:
            # Unconfigured single-user deploy: trust the local owner.
            return True
        return bool(owner and auth.is_admin(owner))
    except Exception:
        return False


def agent_host_shell_action_denied(task_type: Optional[str], action: Optional[str]) -> Optional[str]:
    """Reason an agent turn may not write this task's content, or None.

    With the code sandbox on, bash and python never touch the host. A
    scheduled shell action does, so letting a turn author one would be a way
    out of the sandbox for any admin's chat. People can still create these
    tasks on the Tasks page. With the sandbox switched off the agent already
    has a host shell, so nothing changes there.
    """
    if (task_type or "llm") != "action" or (action or "") not in HOST_SHELL_TASK_ACTIONS:
        return None
    from src.agent_tools import subprocess_tools

    if not subprocess_tools._SANDBOX_ENABLED:
        return None
    return (
        f"Action '{action}' runs on the Cerberus host, outside the code sandbox, so it can't be "
        "created or changed from chat. Ask the user to set it up on the Tasks page."
    )
