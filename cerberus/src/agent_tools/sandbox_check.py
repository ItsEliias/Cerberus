"""Try the sandboxes for real: do they start, work, and stay off the home network?

Used by Settings (Test the sandbox) and scripts/check_sandbox_browser.py. It
covers the two sandboxes that have the public web open: the Claude
subscription's agent sandbox and the browser that chats use.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Sequence

from src.agent_tools import sandbox_browser
from src.agent_tools.agent_sandbox import AgentSandbox
from src.agent_tools.sandbox_backend import SandboxUnavailableError

# Connects to each host and port and prints the ones that answered. A refusal
# counts: a blocked packet gets no answer at all.
_PROBE = """
const net = require('node:net'), fs = require('node:fs');
const hosts = JSON.parse(process.argv[2]);
for (const line of fs.readFileSync('/proc/net/route', 'utf8').split('\\n').slice(1)) {
  const f = line.split('\\t');
  if (f[1] === '00000000') hosts.push(f[2].match(/../g).reverse().map((h) => parseInt(h, 16)).join('.'));
}
const targets = [...new Set(hosts)].flatMap((h) => [22, 80, 443, 7000, 7860, 8090].map((p) => [h, p]));
Promise.all(targets.map(([host, port]) => new Promise((done) => {
  const s = net.connect({ host, port, timeout: 4000 });
  const end = (hit) => { s.destroy(); done(hit && host + ':' + port); };
  s.on('connect', () => end(true)); s.on('timeout', () => end(false));
  s.on('error', (e) => end(e.code === 'ECONNREFUSED'));
}))).then((r) => { console.log(JSON.stringify(r.filter(Boolean))); process.exit(0); });
"""
_HOSTS = (
    "host.docker.internal", "gateway.docker.internal", "192.168.65.254", "172.17.0.1",
    "192.168.0.1", "192.168.1.1", "10.0.0.1", "169.254.169.254",
)


def _result(name: str, ok: bool, detail: str = "") -> Dict[str, Any]:
    return {"name": name, "ok": bool(ok), "detail": "" if ok else str(detail).strip()[:300]}


async def _open_page(browser) -> Dict[str, Any]:
    page = await browser.call("browser_navigate", {"url": "https://example.com"})
    ok = page.get("exit_code") == 0 and "Example Domain" in page.get("stdout", "")
    return _result("Browser opens a public page", ok,
                   page.get("error") or page.get("stderr") or page.get("stdout") or "")


async def _home_is_blocked(box: AgentSandbox, extra_hosts: Sequence[str]) -> Dict[str, Any]:
    await box.write_file("/tmp/cerberus-probe.cjs", _PROBE)
    code, output = await box.run_argv(
        ["node", "/tmp/cerberus-probe.cjs", json.dumps([*_HOSTS, *extra_hosts])], 60)
    try:
        reached = json.loads(output) if code == 0 else None
    except ValueError:
        reached = None
    detail = f"Reached {', '.join(reached)}" if reached else f"The test didn't run: {output}"
    return _result("Home network is blocked", reached == [], detail)


async def check_agent_sandbox(extra_hosts: Sequence[str] = ()) -> List[Dict[str, Any]]:
    try:
        box = await AgentSandbox.create(180)
    except SandboxUnavailableError as exc:
        return [_result("Sandbox starts", False, str(exc))]
    checks = [_result("Sandbox starts", True)]
    try:
        code, output = await box.run("python3 --version && git --version && node --version", 30)
        checks.append(_result("Commands run", code == 0, output))
        checks.append(await _open_page(box.browser))
        checks.append(await _home_is_blocked(box, extra_hosts))
    except (SandboxUnavailableError, ValueError) as exc:
        checks.append(_result("Sandbox keeps answering", False, str(exc)))
    finally:
        deleted = await box.kill()
    checks.append(_result("Sandbox is deleted", deleted, "The server will delete it within minutes."))
    return checks


async def check_chat_browser(extra_hosts: Sequence[str] = ()) -> List[Dict[str, Any]]:
    """The browser that ordinary chats use, in its own sandbox."""
    checks: List[Dict[str, Any]] = []
    try:
        async with sandbox_browser.open_browser_sandbox() as sandbox:
            checks.append(_result("Sandbox starts", True))
            checks.append(await _open_page(sandbox_browser.SandboxBrowser(sandbox)))
            checks.append(await _home_is_blocked(AgentSandbox(sandbox, workdir="/tmp"), extra_hosts))
    except (SandboxUnavailableError, ValueError) as exc:
        checks.append(_result("Sandbox keeps answering" if checks else "Sandbox starts", False, str(exc)))
    return [{**c, "name": f"Chat browser: {c['name'][0].lower()}{c['name'][1:]}"} for c in checks]


async def check_all(extra_hosts: Sequence[str] = ()) -> List[Dict[str, Any]]:
    # One after the other, so a small machine isn't running two browsers.
    return [*await check_agent_sandbox(extra_hosts), *await check_chat_browser(extra_hosts)]
