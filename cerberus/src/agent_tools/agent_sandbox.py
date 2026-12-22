"""
agent_sandbox.py — the sandbox behind the Claude subscription's agent mode.

One long-lived OpenSandbox container per chat, holding a shell, a working
folder and a browser. Cerberus decides everything about it here: the image, the
network rules, how long it lives and what is mounted (nothing). Neither the
model nor the tool server can change any of that.

How it differs from the one-command sandboxes in sandbox_backend.py:

- It can reach the public web, because a browser is no use without it. Private,
  home-network, link-local and cloud-metadata addresses are blocked at packet
  level, so a public name that resolves to a private address is blocked too.
- Stored sandbox credentials are never attached. With the web open, a hostile
  page could otherwise spend them.
- Its traffic goes through the OpenSandbox server, so it works both when
  Cerberus runs in Docker and when it runs natively on a Mac.

Everything fails closed: with no server, no image or no network policy there is
no sandbox and SandboxUnavailableError is raised. Nothing here runs on the host.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shlex
import warnings
from datetime import timedelta
from typing import List, Optional, Sequence

from src.agent_tools import sandbox_backend
from src.agent_tools.sandbox_backend import SandboxUnavailableError, _join_output
from src.agent_tools.sandbox_browser import SandboxBrowser

logger = logging.getLogger(__name__)

IMAGE = os.environ.get("AGENT_SANDBOX_IMAGE", "cerberus/agent-sandbox:1")
WORKDIR = "/workspace"
# Docker's default for a container is unlimited; a browser needs about this.
RESOURCES = {"cpu": "2", "memory": "4Gi"}
MAX_COMMAND_S = 600
MAX_OUTPUT_CHARS = 30_000
MAX_FILE_BYTES = 1024 * 1024

# Everywhere a sandbox must never reach: this machine, the home or office
# network, VPN ranges, link-local (cloud metadata) and special-use blocks.
BLOCKED_IPV4 = (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "169.254.0.0/16",
    "172.16.0.0/12", "192.0.0.0/24", "192.168.0.0/16", "198.18.0.0/15",
    "224.0.0.0/4", "240.0.0.0/4",
)
# All of IPv6: devices at home usually have public IPv6 addresses, so no list of
# private ranges would cover them. Sites stay reachable over IPv4.
BLOCKED_IPV6 = ("::/0",)
# Mail ports, so a hijacked sandbox can't send spam from the owner's address.
BLOCKED_PORTS = (25, 465, 587)


def network_policy():
    """Public web allowed, private addresses denied. Deny rules win."""
    try:
        from opensandbox.models.sandboxes import NetworkPolicy, NetworkRule
    except ImportError as exc:
        raise SandboxUnavailableError("opensandbox is not installed") from exc
    rules = [NetworkRule(action="deny", target=net) for net in (*BLOCKED_IPV4, *BLOCKED_IPV6)]
    rules.append(NetworkRule(action="deny", ports=list(BLOCKED_PORTS)))
    return NetworkPolicy(defaultAction="allow", egress=rules)


def _connection_config():
    # The base config carries the loopback/compose-only check on SANDBOX_URL.
    base = sandbox_backend._build_connection_config()
    from opensandbox.config import ConnectionConfig
    with warnings.catch_warnings():
        # The proxied path is in maintenance, but it is the only one that works
        # from both sides of Docker Desktop's virtual machine.
        warnings.simplefilter("ignore", DeprecationWarning)
        return ConnectionConfig(
            api_key=base.api_key, domain=base.domain, protocol=base.protocol,
            request_timeout=timedelta(seconds=MAX_COMMAND_S + 30),
            use_server_proxy=True,
        )


class AgentSandbox:
    """A running sandbox. Use :meth:`create` or :meth:`attach`."""

    def __init__(self, sandbox):
        self._sandbox = sandbox
        self.browser = SandboxBrowser(self.run_argv, self.read_bytes)

    @property
    def id(self) -> str:
        return str(self._sandbox.id)

    @classmethod
    async def create(cls, lifetime_s: int) -> "AgentSandbox":
        """Start a fresh sandbox that the server deletes after ``lifetime_s``."""
        try:
            from opensandbox.sandbox import Sandbox
        except ImportError as exc:
            raise SandboxUnavailableError("opensandbox is not installed") from exc
        config, policy = _connection_config(), network_policy()
        try:
            sandbox = await Sandbox.create(
                IMAGE,
                connection_config=config,
                timeout=timedelta(seconds=lifetime_s),
                ready_timeout=timedelta(seconds=90),
                network_policy=policy,
                resource=dict(RESOURCES),
                metadata={"cerberus": "claude-agent"},
            )
        except Exception as exc:
            raise SandboxUnavailableError(
                f"The sandbox could not start: {exc}. Check that Docker is running, that the "
                f"OpenSandbox server answers at {sandbox_backend.SANDBOX_URL}, and that the "
                f"image {IMAGE} has been built."
            ) from exc
        self = cls(sandbox)
        try:
            await self._check_network_rules()
        except BaseException:
            await self.kill()
            raise
        return self

    async def _check_network_rules(self) -> None:
        """Refuse a sandbox whose server only filters names, not addresses.

        With ``[egress] mode = "dns"`` the server accepts the block list and
        silently doesn't enforce it, which would open the home network.
        """
        import httpx

        config = self._sandbox.connection_config
        url = f"{config.protocol}://{config.domain}/v1/sandboxes/{self.id}/networkpolicy"
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                reply = await client.get(url, headers={"OPEN-SANDBOX-API-KEY": config.api_key or ""})
                reply.raise_for_status()
                status = reply.json()
            mode = status.get("enforcementMode")
            denied = {
                rule.get("target") for rule in (status.get("policy") or {}).get("egress") or []
                if rule.get("action") == "deny"
            }
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            raise SandboxUnavailableError(
                f"The sandbox's network rules could not be checked: {_reason(exc)}"
            ) from exc
        if mode != "dns+nft" or not denied.issuperset((*BLOCKED_IPV4, *BLOCKED_IPV6)):
            raise SandboxUnavailableError(
                "The sandbox server doesn't block private addresses. It needs OpenSandbox 1.3 "
                'with [egress] mode = "dns+nft", as in this repo\'s docker-compose.yml.'
            )

    @classmethod
    async def attach(cls, sandbox_id: str) -> "AgentSandbox":
        """Connect to a sandbox that Cerberus already started."""
        try:
            from opensandbox.sandbox import Sandbox
            return cls(await Sandbox.connect(sandbox_id, connection_config=_connection_config()))
        except SandboxUnavailableError:
            raise
        except Exception as exc:
            raise SandboxUnavailableError(f"The sandbox is gone: {exc}") from exc

    async def extend(self, lifetime_s: int) -> None:
        """Move the server's own deletion time, for a follow-up message."""
        try:
            await self._sandbox.renew(timedelta(seconds=lifetime_s))
        except Exception as exc:
            raise SandboxUnavailableError(f"The sandbox is gone: {exc}") from exc

    async def kill(self) -> bool:
        """Delete the sandbox. True once the server has accepted the deletion."""
        try:
            await self._sandbox.kill()
            return True
        except Exception as exc:
            logger.warning(
                "agent sandbox %s: delete failed, the server will expire it: %s", self.id, exc,
            )
            return False
        finally:
            await self.disconnect()

    async def disconnect(self) -> None:
        """Close the local connection and leave the sandbox running."""
        try:
            await self._sandbox.close()
        except Exception:
            logger.debug("agent sandbox: closing the client failed", exc_info=True)

    async def run(self, command: str, timeout_s: float = 120) -> tuple:
        """Run a shell command in the sandbox. Returns (exit code, output)."""
        from opensandbox.exceptions import SandboxException
        from opensandbox.models.execd import ExecutionHandlers, RunCommandOpts

        timeout_s = min(max(float(timeout_s), 1), MAX_COMMAND_S)
        chunks: List[str] = []
        kept = 0

        async def collect(message) -> None:
            nonlocal kept
            text = getattr(message, "text", "") or ""
            # Keep a little over the cap so the cut below can say it was cut.
            if kept <= MAX_OUTPUT_CHARS:
                chunks.append(text)
                kept += len(text)

        try:
            result = await asyncio.wait_for(
                self._sandbox.commands.run(
                    command,
                    opts=RunCommandOpts(
                        working_directory=WORKDIR, timeout=timedelta(seconds=timeout_s),
                    ),
                    handlers=ExecutionHandlers(on_stdout=collect, on_stderr=collect),
                ),
                timeout=timeout_s + 15,
            )
        except asyncio.TimeoutError:
            return 124, _cut(_join_output(chunks)) + f"\n[stopped after {timeout_s:.0f} seconds]"
        except SandboxException as exc:
            raise SandboxUnavailableError(f"The sandbox stopped answering: {exc}") from exc
        # No exit code means the command never reported a clean finish.
        code = 1 if result.exit_code is None else result.exit_code
        output = _cut(_join_output(chunks))
        if code and result.error is not None and not output.strip():
            output = str(getattr(result.error, "value", "") or result.error)
        return code, output

    async def run_argv(self, argv: Sequence[str], timeout_s: float = 60) -> tuple:
        return await self.run(shlex.join(argv), timeout_s)

    async def read_bytes(self, path: str) -> bytes:
        try:
            return bytes(await self._sandbox.files.read_bytes(path))
        except Exception as exc:
            raise FileNotFoundError(f"{path} could not be read: {_reason(exc)}") from exc

    async def write_file(self, path: str, content: str) -> None:
        if len(content.encode("utf-8")) > MAX_FILE_BYTES:
            raise ValueError(f"content is over {MAX_FILE_BYTES // 1024} KB; write it in parts")
        parent = path.rpartition("/")[0]
        if parent:
            code, output = await self.run_argv(["mkdir", "-p", "--", parent], 15)
            if code:
                raise ValueError(f"{parent} could not be created: {output.strip()}")
        try:
            await self._sandbox.files.write_file(path, content)
        except Exception as exc:
            raise ValueError(f"{path} could not be written: {_reason(exc)}") from exc


def sandbox_path(raw: Optional[str]) -> str:
    """An absolute path inside the sandbox; relative paths start in /workspace."""
    path = str(raw or "").strip()
    if not path or "\x00" in path:
        raise ValueError("path is required")
    # posixpath, because the sandbox is Linux whatever Cerberus runs on.
    import posixpath
    return posixpath.normpath(posixpath.join(WORKDIR, path))


def _cut(text: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    return text[:MAX_OUTPUT_CHARS] + "\n[output cut here]"


def _reason(exc: Exception) -> str:
    return str(exc).splitlines()[0][:300] if str(exc) else type(exc).__name__
