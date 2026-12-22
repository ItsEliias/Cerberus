#!/usr/bin/env python3
"""Check the sandboxes against your own OpenSandbox server.

    python scripts/check_sandbox_browser.py [private-host ...]

Covers the Claude subscription's agent sandbox and the browser that chats use.
Each one opens a public page, then tries to reach your computer, your home
network and cloud metadata addresses. All of those must fail. Add the address of
something you know is on your network (your router, a NAS) to test it by name.
"""

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.agent_tools.sandbox_check import check_all  # noqa: E402


async def main() -> int:
    checks = await check_all(sys.argv[1:])
    for check in checks:
        print(f"{'PASS' if check['ok'] else 'FAIL'}  {check['name']}"
              + (f": {check['detail']}" if check["detail"] else ""))
    return 0 if all(check["ok"] for check in checks) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
