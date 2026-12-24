"""
sandbox_browser.py — a real browser for agents, inside an OpenSandbox container.

Playwright MCP and Chromium run in the sandbox. Cerberus never starts a browser
on the host, and there is no fallback: if the sandbox can't be created, or its
network rules can't be confirmed, the call fails.

Two ways to use it:

- Chats go through ``call_browser_tool(key, tool, args)``. It keeps one sandbox
  per key, so tabs and sign-ins last for a chat and never cross into another.
- Code that manages its own sandbox (an agent that also needs a shell and files
  next to the browser) calls ``open_browser_sandbox()`` and wraps the result in
  ``SandboxBrowser``::

      async with open_browser_sandbox() as sbx:
          browser = SandboxBrowser(sbx)
          await browser.call("browser_navigate", {"url": "https://example.com"})
          await sbx.commands.run("ls")

Network: the public web is open. Private, home-network, link-local and other
special-purpose addresses are dropped by packet filter, whatever name they were
looked up under, so a page can't use DNS to reach them. That needs the
OpenSandbox server's "dns+nft" egress mode, which is checked on every start.

The Playwright MCP port listens on the sandbox's own loopback only. Calls are
made from inside through a small script, so no browser port is published.

Environment variables read at import time:
  SANDBOX_BROWSER_IMAGE — image with Playwright MCP and Chromium
  SANDBOX_BROWSER_IDLE  — seconds a chat's browser is kept after its last use
                          Default: 600
  SANDBOX_BROWSER_MAX   — most browsers open at once. Default: 4
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional
from urllib.parse import urlparse

from src.agent_tools import sandbox_backend
from src.agent_tools.sandbox_backend import SandboxUnavailableError

logger = logging.getLogger(__name__)

SERVER_ID = "builtin_browser"
TOOL_PREFIX = f"mcp__{SERVER_ID}__"

# Move the image and playwright_mcp_tools.json together: the file is that
# version's own tools/list, so tools can be offered before a sandbox exists.
SANDBOX_BROWSER_IMAGE: str = os.environ.get(
    "SANDBOX_BROWSER_IMAGE", "mcr.microsoft.com/playwright/mcp:v0.0.88")
IDLE_S: int = int(os.environ.get("SANDBOX_BROWSER_IDLE", "600"))
MAX_BROWSERS: int = max(1, int(os.environ.get("SANDBOX_BROWSER_MAX", "4")))

_CALL_TIMEOUT_S = 90
_START_TIMEOUT_S = 30
_PORT = 8931
_TOOLS_FILE = Path(__file__).with_name("playwright_mcp_tools.json")

# Everything that isn't the public internet (IANA special-purpose registries).
BLOCKED_NETWORKS: tuple = (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8",
    "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24",
    "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24",
    "224.0.0.0/4", "240.0.0.0/4",
    "::/127", "64:ff9b::/96", "64:ff9b:1::/48", "100::/64", "2001::/23",
    "2001:db8::/32", "2002::/16", "fc00::/7", "fe80::/10", "ff00::/8",
)

# Runs inside the sandbox: one JSON-RPC message in, one JSON object out.
# The answer goes to a file because screenshots are too big for a log line.
_BRIDGE_PATH = "/tmp/cerberus-mcp.mjs"
_BRIDGE = """\
import { readFile, writeFile } from 'node:fs/promises';
const [,, inFile, outFile] = process.argv;
const { session, message } = JSON.parse(await readFile(inFile, 'utf8'));
const headers = { 'content-type': 'application/json', accept: 'application/json, text/event-stream' };
if (session) headers['mcp-session-id'] = session;
let out;
try {
  const res = await fetch('http://127.0.0.1:%d/mcp', { method: 'POST', headers, body: JSON.stringify(message) });
  const text = await res.text();
  const bodies = text.trimStart().startsWith('{') ? [text]
    : text.split(/\\r?\\n/).filter((l) => l.startsWith('data:')).map((l) => l.slice(5));
  const reply = bodies.map((b) => JSON.parse(b)).find((m) => m.id === message.id);
  out = { status: res.status, session: res.headers.get('mcp-session-id'), reply };
} catch (err) {
  out = { status: 0, error: String(err?.cause?.code || err?.message || err) };
}
await writeFile(outFile, JSON.stringify(out));
""" % _PORT


def tool_definitions() -> List[Dict[str, Any]]:
    """The browser tools, in the shape McpManager stores."""
    return json.loads(_TOOLS_FILE.read_text(encoding="utf-8"))


# "### Snapshot" or "### Snapshot r2", then either a file link or the page.
_SNAPSHOT = re.compile(r"^### Snapshot(?: r\d+)?$", re.MULTILINE)
_PAGE_LINK = re.compile(r"^### Snapshot(?: r\d+)?\n- \[Snapshot\]\([^\n]*\)", re.MULTILINE)

_TOOL_NAMES = frozenset(t["name"] for t in tool_definitions())


def unavailable_reason() -> Optional[str]:
    """Why the browser can't be offered at all, or None."""
    if os.environ.get("CERBERUS_SANDBOX_ENABLED", "true").lower() == "false":
        return "The browser only runs in the sandbox, and the sandbox is turned off."
    if not sandbox_backend._SANDBOX_URL_SAFE:
        return "SANDBOX_URL failed its safety check."
    return None


def browser_network_policy():
    """Allow the public web, drop every BLOCKED_NETWORKS address."""
    try:
        from opensandbox.models.sandboxes import NetworkPolicy, NetworkRule
    except ImportError as exc:
        raise SandboxUnavailableError(
            "opensandbox network policy models are not available") from exc
    return NetworkPolicy(
        defaultAction="allow",
        egress=[NetworkRule(action="deny", target=net) for net in BLOCKED_NETWORKS],
    )


async def verify_network_rules(sandbox) -> None:
    """Raise unless the sidecar reports packet filtering with all our denies.

    In plain "dns" mode the server accepts the same policy but only filters
    names, so a page could still open http://192.168.1.1.
    """
    try:
        from opensandbox.api.egress.api.policy import get_policy
        status = await get_policy.asyncio(client=sandbox._egress_service._client)
        data = status.to_dict()
    except Exception as exc:
        raise SandboxUnavailableError(
            f"sandbox browser: could not confirm the network rules ({type(exc).__name__})"
        ) from exc
    if data.get("enforcementMode") != "dns+nft":
        raise SandboxUnavailableError(
            "sandbox browser: the OpenSandbox server doesn't filter by address. "
            'Set [egress] mode = "dns+nft" in its config.')
    rules = (data.get("policy") or {}).get("egress") or []
    denied = {r.get("target") for r in rules if r.get("action") == "deny"}
    missing = [net for net in BLOCKED_NETWORKS if net not in denied]
    if missing or any(r.get("action") == "allow" for r in rules):
        raise SandboxUnavailableError(
            "sandbox browser: the network rules in force aren't the ones asked for")


@asynccontextmanager
async def open_browser_sandbox(*, env: Optional[dict] = None) -> AsyncIterator:
    """A sandbox with the browser image and rules, deleted when the block ends."""
    sandbox = await _create(env)
    try:
        yield sandbox
    finally:
        await _destroy(sandbox)


async def _create(env: Optional[dict] = None):
    reason = unavailable_reason()
    if reason:
        raise SandboxUnavailableError(reason)
    # Stored sandbox credentials are deliberately not attached: a page the
    # agent opened must never be able to spend them.
    sandbox = await sandbox_backend.create_sandbox(
        image=SANDBOX_BROWSER_IMAGE,
        policy=browser_network_policy(),
        env=env,
        timeout_s=IDLE_S,
        ready_timeout=timedelta(seconds=120),
    )
    try:
        await verify_network_rules(sandbox)
    except BaseException:
        await _destroy(sandbox)
        raise
    return sandbox


async def _destroy(sandbox) -> None:
    for step in (sandbox.kill, sandbox.close):
        try:
            await step()
        except Exception as exc:
            logger.warning("sandbox browser: cleanup failed, the server will "
                           "expire it in %ss: %s", IDLE_S, exc)


class SandboxBrowser:
    """Drives Playwright MCP inside a sandbox from open_browser_sandbox()."""

    def __init__(self, sandbox):
        self.sandbox = sandbox
        self._session: Optional[str] = None
        self._next_id = 0
        self._lock = asyncio.Lock()  # one page, so one action at a time

    async def call(self, tool: str, args: Optional[Dict[str, Any]] = None,
                   *, timeout: float = _CALL_TIMEOUT_S) -> Dict[str, Any]:
        """Run one browser tool. Returns stdout, stderr, exit_code and images.

        The text comes from the open page, so treat it as untrusted: chats and
        agents must wrap it with ``untrusted_context_message``."""
        if tool not in _TOOL_NAMES:
            return {"error": f"Unknown browser tool: {tool}", "exit_code": 1}
        async with self._lock:
            if self._session is None:
                await self._start()
            result = await self._call(tool, args, timeout)
            if _PAGE_LINK.search(result.get("stdout") or ""):
                result["stdout"] = await self._with_page(result["stdout"], timeout)
            return result

    async def _with_page(self, text: str, timeout: float) -> str:
        """Put the page where Playwright only links to a file inside the sandbox."""
        try:
            page = (await self._call("browser_snapshot", None, timeout)).get("stdout") or ""
        except SandboxUnavailableError as exc:
            logger.warning("sandbox browser: no snapshot after the action: %s", exc)
            return text  # The action itself worked.
        found = _SNAPSHOT.search(page)
        if not found:
            return text
        return _PAGE_LINK.split(text, maxsplit=1)[0] + page[found.start():]

    async def _call(self, tool: str, args: Optional[Dict[str, Any]], timeout: float) -> Dict[str, Any]:
        out = await self._post("tools/call", {"name": tool, "arguments": args or {}}, timeout)
        reply = out.get("reply") or {}
        if "result" in reply:
            return _format_result(reply["result"])
        if "error" in reply:
            return {"error": str(reply["error"].get("message")), "exit_code": 1}
        raise SandboxUnavailableError(
            f"sandbox browser: no answer from the browser ({out.get('error') or out.get('status')})")

    async def _start(self) -> None:
        from opensandbox.models.execd import RunCommandOpts
        await self.sandbox.files.write_file(_BRIDGE_PATH, _BRIDGE)
        # --no-sandbox turns off Chromium's own process sandbox, which can't
        # start without the privileges this container drops.
        await self.sandbox.commands.run(
            f"node /app/cli.js --headless --browser chromium --no-sandbox --isolated "
            f"--caps vision --host 127.0.0.1 --port {_PORT} --output-dir /tmp/browser",
            opts=RunCommandOpts(background=True),
        )
        deadline = time.monotonic() + _START_TIMEOUT_S
        while True:
            out = await self._post("initialize", {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "cerberus", "version": "1"},
            }, 10)
            if out.get("session") and "result" in (out.get("reply") or {}):
                break
            if time.monotonic() > deadline:
                raise SandboxUnavailableError(
                    "sandbox browser: the browser server didn't start. Check that "
                    f"{SANDBOX_BROWSER_IMAGE} is a Playwright MCP image.")
            await asyncio.sleep(0.5)
        self._session = out["session"]
        await self._post("notifications/initialized", None, 10)

    async def _post(self, method: str, params: Optional[dict], timeout: float) -> Dict[str, Any]:
        self._next_id += 1
        n = self._next_id
        message: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message.update(id=n, params=params)
        src, dst = f"/tmp/cerberus-{n}.in", f"/tmp/cerberus-{n}.out"
        try:
            # The arguments travel in a file, never on the command line.
            await self.sandbox.files.write_file(
                src, json.dumps({"session": self._session, "message": message}))
            await asyncio.wait_for(
                self.sandbox.commands.run(f"node {_BRIDGE_PATH} {src} {dst}"), timeout)
            raw = await self.sandbox.files.read_file(dst)
            await self.sandbox.files.delete_files([src, dst])
            return json.loads(raw)
        except asyncio.TimeoutError as exc:
            raise SandboxUnavailableError(
                f"sandbox browser: {method} took longer than {timeout:.0f}s") from exc
        except Exception as exc:
            raise SandboxUnavailableError(f"sandbox browser: lost the sandbox — {exc}") from exc


def _format_result(result: Dict[str, Any]) -> Dict[str, Any]:
    """Same shape as McpManager._do_call, so screenshots render as before."""
    texts, images = [], []
    for part in result.get("content") or []:
        if part.get("type") == "image":
            mime = part.get("mimeType") or "image/png"
            images.append({"data": part.get("data") or "", "mimeType": mime})
            texts.append(f"[Screenshot captured ({mime})]")
        elif part.get("type") == "text":
            texts.append(part.get("text") or "")
    text = "\n".join(texts)
    failed = bool(result.get("isError"))
    out: Dict[str, Any] = {
        "stdout": "" if failed else text,
        "stderr": text if failed else "",
        "exit_code": 1 if failed else 0,
    }
    if images:
        out["images"] = images
    return out


# ── One browser per chat ─────────────────────────────────────────────────────

class _Open:
    def __init__(self):
        self.browser: Optional[SandboxBrowser] = None
        self.last_used = time.monotonic()
        self.lock = asyncio.Lock()


_open: Dict[str, _Open] = {}


def browser_key(session_id: Optional[str], owner: Optional[str]) -> str:
    return f"{owner or ''}/{session_id or ''}"


async def call_browser_tool(key: str, tool: str, args: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Run a browser tool in this chat's sandbox, opening one if needed.

    Never raises for an unavailable sandbox: the agent gets the reason."""
    if tool == "browser_close":
        await close_browser(key)
        return {"stdout": "The browser is closed.", "stderr": "", "exit_code": 0}
    blocked = _private_target(args)
    if blocked:
        return {"error": f"{blocked} is a private address. The browser can only open "
                         "public websites.", "exit_code": 1}
    await _close_idle(keep=key)
    while True:
        slot = _open.setdefault(key, _Open())
        async with slot.lock:
            if _open.get(key) is not slot:
                continue  # closed while we waited, so start over with a new one
            slot.last_used = time.monotonic()
            try:
                if slot.browser is None:
                    slot.browser = SandboxBrowser(await _create())
                else:
                    await slot.browser.sandbox.renew(timedelta(seconds=IDLE_S))
                result = await slot.browser.call(tool, args)
            except Exception as exc:
                await close_browser(key)
                logger.warning("sandbox browser: %s failed: %s", tool, exc)
                return {
                    "error": f"{exc}\nThe browser was closed. Open the page again to retry. "
                             "It only runs in the sandbox, so don't start one another way.",
                    "exit_code": 1,
                }
            slot.last_used = time.monotonic()
            return result


def _private_target(args: Optional[Dict[str, Any]]) -> Optional[str]:
    """The host if a URL names a private address outright, for a quick answer.

    Only a courtesy: the packet filter is what stops names and redirects that
    lead somewhere private."""
    url = str((args or {}).get("url") or "")
    host = (urlparse(url if "//" in url else f"//{url}").hostname or "").rstrip(".")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa")):
        return host
    try:
        return None if ipaddress.ip_address(host).is_global else host
    except ValueError:
        return None


async def close_browser(key: str) -> None:
    slot = _open.pop(key, None)
    if slot and slot.browser:
        await _destroy(slot.browser.sandbox)


async def close_all_browsers() -> None:
    await asyncio.gather(*(close_browser(key) for key in list(_open)))


async def _close_idle(keep: str) -> None:
    """Close timed-out browsers, then the longest idle ones over the cap."""
    now = time.monotonic()
    others = sorted(
        (k for k, s in _open.items() if k != keep and not s.lock.locked()),
        key=lambda k: _open[k].last_used,
    )
    stale = [k for k in others if now - _open[k].last_used > IDLE_S]
    room = MAX_BROWSERS - (0 if keep in _open else 1)
    over = max(0, len(_open) - len(stale) - room)
    fresh = [k for k in others if k not in stale]
    for key in stale + fresh[:over]:
        await close_browser(key)
