"""
sandbox_backend.py — OpenSandbox connection and lifecycle helpers.

Wraps the opensandbox Python SDK so BashTool and PythonTool can delegate
execution to an isolated container sandbox instead of the host shell.

Design constraints:
- One sandbox per agent task; torn down on completion (no persistent pools).
- Egress: deny-by-default NetworkPolicy; only the explicit EGRESS_ALLOWLIST is
  permitted.  The list is intentionally conservative — operators extend it via
  the SANDBOX_EGRESS_ALLOWLIST env var.
- The server URL is internal-only (localhost / compose network).
- Fails closed: when the server is unreachable, the network policy can't be
  built or a credential can't be attached, SandboxUnavailableError is raised and
  nothing runs. Callers must never fall back to the host.
- Credentials an admin enabled (sandbox_credentials.py) are written to the
  egress sidecar's Credential Vault, never into the sandbox itself.

Environment variables read at import time:
  SANDBOX_URL      — base URL of the opensandbox server
                     Default: http://localhost:8090
  SANDBOX_IMAGE    — Docker image used for sandboxes
                     Default: python:3.11-slim
  SANDBOX_TIMEOUT  — sandbox lifetime in seconds
                     Default: 300 (5 min)
  SANDBOX_API_KEY  — API key forwarded to the server
                     Default: the key the compose server made in
                     data/sandbox_api_key (see sandbox_api_key())
  SANDBOX_EGRESS_ALLOWLIST — comma-separated hostnames the sandbox may reach
                             Default: (empty — no outbound network)
"""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import warnings
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import AsyncIterator, Iterable, List, Optional
from urllib.parse import urlparse

from src.constants import SANDBOX_API_KEY_FILE

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration (read once at import time, never from user input)
# ---------------------------------------------------------------------------

SANDBOX_URL: str = os.environ.get("SANDBOX_URL", "http://localhost:8090")
SANDBOX_IMAGE: str = os.environ.get("SANDBOX_IMAGE", "python:3.11-slim")
SANDBOX_TIMEOUT_S: int = int(os.environ.get("SANDBOX_TIMEOUT", "300"))
SANDBOX_API_KEY: str = os.environ.get("SANDBOX_API_KEY", "cerberus-local-dev")

# Hostnames the sandbox may reach via outbound network (deny-by-default).
# An empty allowlist means no egress at all.
_EGRESS_ENV: str = os.environ.get("SANDBOX_EGRESS_ALLOWLIST", "")
EGRESS_ALLOWLIST: List[str] = (
    [h.strip() for h in _EGRESS_ENV.split(",") if h.strip()]
    if _EGRESS_ENV else []
)

# The key every install used to share, so it protects nothing.
_DEFAULT_API_KEY = "cerberus-local-dev"

# Validated once at module load so misconfiguration is caught before the first
# execution attempt, not silently deferred to runtime.
_SANDBOX_URL_SAFE: bool = True  # set False by _validate_sandbox_config()


def sandbox_api_key() -> str:
    """The key to send: the configured one, else the one the server made.

    docker-compose.yml has the server write a random key to the data folder when
    none is set. It is read for each sandbox because the server may start after
    Cerberus. With no key file the server predates this and still takes the old
    shared default.
    """
    if SANDBOX_API_KEY and SANDBOX_API_KEY != _DEFAULT_API_KEY:
        return SANDBOX_API_KEY
    try:
        with open(SANDBOX_API_KEY_FILE, encoding="utf-8") as f:
            return f.read().strip() or _DEFAULT_API_KEY
    except FileNotFoundError:
        return _DEFAULT_API_KEY
    except OSError as exc:
        logger.warning("could not read %s: %s", SANDBOX_API_KEY_FILE, exc)
        return _DEFAULT_API_KEY


def _is_safe_sandbox_host(hostname: str) -> bool:
    """Return True if hostname is a loopback address or a bare compose-network name.

    Allowed:
      - "localhost"
      - 127.x.x.x or ::1 (loopback IP)
      - a simple identifier with no dots (docker-compose service name, e.g. "opensandbox")
      - RFC-1918 addresses (10.x, 172.16-31.x, 192.168.x) — LAN / overlay network

    Rejected: any hostname that looks like a public-internet FQDN or routable IP.
    """
    hostname = hostname.lower().split(":")[0]  # strip port if present
    if hostname in ("localhost", "::1", ""):
        return True
    # bare label (no dots) — docker compose service name
    if "." not in hostname:
        return True
    try:
        addr = ipaddress.ip_address(hostname)
        return addr.is_loopback or addr.is_private
    except ValueError:
        pass
    # Multi-label hostname — treat as external FQDN
    return False


def _validate_sandbox_config() -> None:
    """Validate SANDBOX_URL and warn on insecure SANDBOX_API_KEY.

    Logs an ERROR and sets _SANDBOX_URL_SAFE=False if SANDBOX_URL resolves to
    a potential external address, so run_in_sandbox() can fail fast.
    Logs a WARNING if the sandbox is enabled and the only key is the old shared
    default.
    """
    global _SANDBOX_URL_SAFE
    try:
        parsed = urlparse(SANDBOX_URL)
        host = parsed.hostname or ""
        if not _is_safe_sandbox_host(host):
            logger.error(
                "SECURITY: SANDBOX_URL %r hostname %r does not appear to be a "
                "loopback or compose-network address. "
                "Sandbox execution will be blocked until SANDBOX_URL is corrected.",
                SANDBOX_URL, host,
            )
            _SANDBOX_URL_SAFE = False
    except Exception as exc:
        logger.error("SANDBOX_URL validation failed: %s", exc)
        _SANDBOX_URL_SAFE = False

    _sandbox_enabled = os.environ.get("CERBERUS_SANDBOX_ENABLED", "true").lower() != "false"
    if _sandbox_enabled and sandbox_api_key() == _DEFAULT_API_KEY:
        logger.warning(
            "SANDBOX_API_KEY is still the shared default. Update and restart the "
            "sandbox server (docker compose up -d) so it makes its own key, or set "
            "OPENSANDBOX_API_KEY in .env.",
        )


class SandboxUnavailableError(RuntimeError):
    """Raised when the OpenSandbox server cannot be reached."""


# Run startup validation now that all helpers and constants are defined.
_validate_sandbox_config()


def _build_connection_config(request_timeout_s: float = SANDBOX_TIMEOUT_S):
    """Return a ConnectionConfig for the local opensandbox server.

    Traffic to a sandbox goes through the server. The address the server gives
    out for a sandbox only resolves inside Docker, so without this nothing works
    when Cerberus runs outside it (start-macos.sh, uvicorn).
    """
    if not _SANDBOX_URL_SAFE:
        raise SandboxUnavailableError(
            f"SANDBOX_URL {SANDBOX_URL!r} failed startup safety check — "
            "must be a loopback or compose-network address. "
            "Correct SANDBOX_URL and restart to enable sandbox execution."
        )
    try:
        from opensandbox.config import ConnectionConfig
    except ImportError as exc:
        raise SandboxUnavailableError(
            "opensandbox package is not installed — run: pip install opensandbox"
        ) from exc

    # Strip trailing slash; the SDK expects bare domain[:port]
    domain = SANDBOX_URL.removeprefix("http://").removeprefix("https://").rstrip("/")
    protocol = "https" if SANDBOX_URL.startswith("https://") else "http"
    with warnings.catch_warnings():
        # The SDK prefers direct connections, which only work inside Docker here.
        warnings.simplefilter("ignore", DeprecationWarning)
        return ConnectionConfig(
            api_key=sandbox_api_key(),
            domain=domain,
            protocol=protocol,
            request_timeout=timedelta(seconds=request_timeout_s),
            use_server_proxy=True,
        )


def _build_network_policy(extra_hosts: Iterable[str] = ()):
    """
    Return a deny-by-default NetworkPolicy that allows only EGRESS_ALLOWLIST hosts
    plus ``extra_hosts`` (the hosts enabled credentials are bound to).
    An empty allowlist produces a completely isolated policy.
    """
    try:
        from opensandbox.models.sandboxes import NetworkPolicy, NetworkRule
    except ImportError as exc:
        # Without a policy the server would start the sandbox with open egress.
        raise SandboxUnavailableError(
            "opensandbox network policy models are not available"
        ) from exc

    rules = [
        NetworkRule(action="allow", target=host)
        for host in dict.fromkeys([*EGRESS_ALLOWLIST, *extra_hosts])
    ]
    return NetworkPolicy(defaultAction="deny", egress=rules)


async def create_sandbox(
    *,
    image: str,
    policy,
    env: Optional[dict] = None,
    timeout_s: int = SANDBOX_TIMEOUT_S,
    config=None,
    **options,
):
    """
    Create a sandbox and return the SDK object. The caller must kill() and
    close() it; prefer open_sandbox() unless the sandbox has to outlive one call.

    ``policy`` is required, because without one the server starts the sandbox
    with open egress. Every failure raises SandboxUnavailableError.
    """
    if policy is None:
        raise SandboxUnavailableError("sandbox: a network policy is required")
    try:
        from opensandbox.sandbox import Sandbox
        from opensandbox.exceptions import SandboxException
    except ImportError as exc:
        raise SandboxUnavailableError(
            "opensandbox package is not installed"
        ) from exc
    config = config or _build_connection_config()
    try:
        return await Sandbox.create(
            image,
            connection_config=config,
            timeout=timedelta(seconds=timeout_s),
            env=env or {},
            network_policy=policy,
            **options,
        )
    except SandboxException as exc:
        hint = ""
        if getattr(exc, "status_code", None) in (401, 403):
            hint = (
                ". The server refused the API key. Copy the one in "
                "data/sandbox_api_key on the server (or OPENSANDBOX_API_KEY in its "
                ".env) to Settings → Sandbox, then restart Cerberus."
            )
        raise SandboxUnavailableError(
            f"sandbox: server returned error — {exc}{hint}"
        ) from exc
    except Exception as exc:
        raise SandboxUnavailableError(
            f"sandbox: could not connect to {SANDBOX_URL} — {exc}. "
            "Docker-backed code execution needs a running Docker/OpenSandbox "
            "server: start Docker, then enable and point the sandbox at it in "
            "Settings → Sandbox (SANDBOX_URL)."
        ) from exc


@asynccontextmanager
async def open_sandbox(
    *,
    image: Optional[str] = None,
    env: Optional[dict] = None,
    vault=None,
) -> AsyncIterator:
    """
    Async context manager that creates a sandbox, yields it, and tears it down.

    Usage::

        async with open_sandbox() as sbx:
            result = await sbx.commands.run("echo hello")

    Raises SandboxUnavailableError if the server is unreachable or the SDK is
    not installed.
    """
    if vault is None:
        vault = _load_vault()
    policy = _build_network_policy(vault.hosts)
    _image = image or SANDBOX_IMAGE

    # Only passed when needed, so sandboxes without credentials don't get their
    # HTTPS traffic decrypted by the sidecar.
    vault_args = {}
    if vault:
        try:
            from opensandbox.models.sandboxes import CredentialProxyConfig
        except ImportError as exc:
            raise SandboxUnavailableError(
                "sandbox credentials need opensandbox 1.1 or newer"
            ) from exc
        vault_args["credential_proxy"] = CredentialProxyConfig(enabled=True)

    logger.debug(
        "sandbox: creating sandbox image=%s timeout=%ss egress=%s",
        _image, SANDBOX_TIMEOUT_S, EGRESS_ALLOWLIST or "[]",
    )

    sandbox = await create_sandbox(
        image=_image,
        policy=policy,
        env={**vault.env, **(env or {})},
        **vault_args,
    )

    # Leaving `async with sandbox` closes the SDK's HTTP client, so the remote
    # container has to be killed before that or the call can't be sent.
    async with sandbox:
        try:
            if vault:
                await _attach_vault(sandbox, vault)
            yield sandbox
        finally:
            try:
                await sandbox.kill()
            except Exception as exc:
                logger.warning(
                    "sandbox: kill failed, the server will expire it in %ss: %s",
                    SANDBOX_TIMEOUT_S, exc,
                )


def _load_vault():
    """Enabled credentials as a VaultPayload, or fail closed."""
    from src.agent_tools.sandbox_credentials import (
        SandboxCredentialError, build_vault_payload,
    )
    try:
        return build_vault_payload()
    except SandboxCredentialError as exc:
        raise SandboxUnavailableError(f"sandbox credentials: {exc}") from exc


async def _attach_vault(sandbox, vault) -> None:
    """Write the credentials to the egress sidecar before any code runs."""
    try:
        await sandbox.credential_vault.create(
            credentials=vault.credentials, bindings=vault.bindings,
        )
    except Exception as exc:
        # Name the error type only: a validation error can quote its input.
        raise SandboxUnavailableError(
            "sandbox: the server could not attach the stored credentials "
            f"({type(exc).__name__}). It needs OpenSandbox 1.1 or newer with "
            '[egress] mode = "dns+nft".'
        ) from None


def _join_output(chunks: List[str]) -> str:
    """Join output events. Newer servers keep each line's own ending, older
    ones strip it, so add a newline only where one is missing."""
    out: List[str] = []
    for chunk in chunks:
        if out and out[-1] and not out[-1].endswith(("\n", "\r")):
            out.append("\n")
        out.append(chunk)
    return "".join(out).replace("\r\n", "\n")


async def run_in_sandbox(
    command: str,
    *,
    image: Optional[str] = None,
    env: Optional[dict] = None,
    timeout: float = float(SANDBOX_TIMEOUT_S),
) -> dict:
    """
    Run a shell command inside a fresh sandbox and return the result dict.

    Returns a dict with keys: stdout, stderr, exit_code, timed_out.
    Raises SandboxUnavailableError on connection failure.
    """
    import asyncio

    stdout_lines: list[str] = []
    stderr_lines: list[str] = []

    try:
        from opensandbox.exceptions import SandboxException
        from opensandbox.models.execd import ExecutionHandlers
    except ImportError as exc:
        raise SandboxUnavailableError("opensandbox not installed") from exc

    async def _on_stdout(msg):
        stdout_lines.append(getattr(msg, "text", str(msg)))

    async def _on_stderr(msg):
        stderr_lines.append(getattr(msg, "text", str(msg)))

    handlers = ExecutionHandlers(
        on_stdout=_on_stdout,
        on_stderr=_on_stderr,
    )

    from src.agent_tools.sandbox_credentials import redact
    vault = _load_vault()

    timed_out = False
    exit_code = 0

    async with open_sandbox(image=image, env=env, vault=vault) as sbx:
        try:
            result = await asyncio.wait_for(
                sbx.commands.run(command, handlers=handlers),
                timeout=timeout,
            )
            # No exit code means the run never reported a clean finish.
            exit_code = result.exit_code
            if exit_code is None:
                exit_code = 1
        except asyncio.TimeoutError:
            timed_out = True
            exit_code = 124
        except SandboxException as exc:
            raise SandboxUnavailableError(
                f"sandbox: lost the sandbox while the command ran — {exc}"
            ) from exc

    return {
        "stdout": redact(_join_output(stdout_lines), vault.secrets),
        "stderr": redact(_join_output(stderr_lines), vault.secrets),
        "exit_code": exit_code,
        "timed_out": timed_out,
    }


async def run_python_in_sandbox(
    code: str,
    *,
    env: Optional[dict] = None,
    timeout: float = float(SANDBOX_TIMEOUT_S),
) -> dict:
    """
    Execute Python code inside a fresh sandbox with `python3 -c`.

    Returns a dict with keys: stdout, stderr, exit_code, timed_out.
    """
    import shlex

    return await run_in_sandbox(
        f"python3 -c {shlex.quote(code)}",
        image=SANDBOX_IMAGE, env=env, timeout=timeout,
    )
