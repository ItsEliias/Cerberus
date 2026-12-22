#!/usr/bin/env python3
"""Check the sandboxed browser against your own OpenSandbox server.

    python scripts/check_sandbox_browser.py [extra-private-host ...]

Opens a public page, then tries to reach your computer, your home network and
cloud metadata addresses from inside the sandbox. All of those must fail. Add
the address of something you know is on your network (your router, a NAS) to
test it by name.
"""

import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.agent_tools import sandbox_browser as sb  # noqa: E402

# Connects to each host:port and prints the ones that answered. "refused"
# counts as reachable: a dropped packet times out, a refusal means it arrived.
PROBE = """
const net = require('node:net');
const targets = JSON.parse(process.argv[2]);
Promise.all(targets.map(([host, port]) => new Promise((done) => {
  const s = net.connect({ host, port, timeout: 4000 });
  const end = (r) => { s.destroy(); done([host + ':' + port, r]); };
  s.on('connect', () => end('open')); s.on('timeout', () => end('blocked'));
  s.on('error', (e) => end(e.code === 'ECONNREFUSED' ? 'refused' : 'blocked'));
}))).then((r) => console.log(JSON.stringify(r)));
"""


async def main() -> int:
    ok = True
    async with sb.open_browser_sandbox() as sbx:
        print("sandbox started, network rules confirmed")
        browser = sb.SandboxBrowser(sbx)
        page = await browser.call("browser_navigate", {"url": "https://example.com"})
        good = page.get("exit_code") == 0 and "Example Domain" in page.get("stdout", "")
        print(f"{'PASS' if good else 'FAIL'}  a public page opens")
        ok &= good

        route = await sbx.commands.run("cat /proc/net/route")
        rows = [line.split() for line in route.text.splitlines()[1:]]
        gateway = next((".".join(str(b) for b in reversed(bytes.fromhex(r[2])))
                        for r in rows if len(r) > 2 and r[1] == "00000000"), "172.17.0.1")
        hosts = [gateway, "host.docker.internal", "192.168.0.1", "192.168.1.1",
                 "10.0.0.1", "169.254.169.254", *sys.argv[1:]]
        targets = [[h, p] for h in hosts for p in (22, 80, 443, 7000, 8090)]
        await sbx.files.write_file("/tmp/probe.cjs", PROBE)
        await sbx.files.write_file("/tmp/targets", json.dumps(targets))
        command = 'node /tmp/probe.cjs "$(cat /tmp/targets)"'
        result = json.loads((await sbx.commands.run(command)).text)
        reached = [name for name, state in result if state != "blocked"]
        print(f"{'FAIL' if reached else 'PASS'}  private addresses are out of reach"
              + (f": reached {', '.join(reached)}" if reached else f" ({len(result)} tried)"))
        ok &= not reached
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except sb.SandboxUnavailableError as exc:
        print(f"FAIL  {exc}")
        sys.exit(1)
