"""
agent_sandbox_server.py

The only tools Claude Code gets in the Claude subscription's agent mode: run,
read, write and the browser_* tools. Claude Code starts this process; every call runs in the
one sandbox Cerberus created for the chat, named by CERBERUS_AGENT_SANDBOX_ID.

This server can't create a sandbox, pick an image or change network rules, and
it has no code path that runs anything on the host. If the sandbox is gone, the
call fails.

Not registered in src/builtin_mcp.py on purpose: other agents must not get it.
"""

import asyncio
import base64
import os
import sys
from pathlib import Path

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, ImageContent, TextContent, Tool

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.agent_tools.agent_sandbox import (  # noqa: E402
    MAX_COMMAND_S, WORKDIR, AgentSandbox, sandbox_path,
)
from src.agent_tools.sandbox_backend import SandboxUnavailableError  # noqa: E402
from src.agent_tools.sandbox_browser import SandboxBrowser, tool_definitions  # noqa: E402
from src.injection_guard import is_outside_source  # noqa: E402
from src.prompt_security import untrusted_context_message  # noqa: E402

SANDBOX_ID_ENV = "CERBERUS_AGENT_SANDBOX_ID"
SCREENSHOT_ENV = "CERBERUS_AGENT_SCREENSHOT"
MAX_PAGE_CHARS = 40_000
_SNAPSHOT = "### Snapshot"
BROWSER_TOOLS = frozenset(t["name"] for t in tool_definitions())
# After these the person gets to see the page.
CHANGES_PAGE = frozenset({
    "browser_navigate", "browser_navigate_back", "browser_click", "browser_type",
    "browser_fill_form", "browser_select_option", "browser_press_key", "browser_drag",
    "browser_mouse_click_xy", "browser_mouse_wheel", "browser_wait_for", "browser_tabs",
})
MAX_READ_LINES = 2000
MAX_READ_CHARS = 30_000

server = Server("sandbox")
_sandbox = None
# One browser and one working folder: calls made side by side would race.
_lock = asyncio.Lock()


async def _get_sandbox() -> AgentSandbox:
    global _sandbox
    if _sandbox is None:
        sandbox_id = os.environ.get(SANDBOX_ID_ENV, "").strip()
        if not sandbox_id:
            raise SandboxUnavailableError("No sandbox was given to this tool server.")
        _sandbox = await AgentSandbox.attach(sandbox_id)
    return _sandbox


@server.list_tools()
async def list_tools() -> list[Tool]:
    return [
        Tool(
            name="run",
            description=(
                f"Run a bash command in the sandbox, starting in {WORKDIR}. Python 3, Node, git and "
                "curl are installed. Each call is a new shell, so chain steps with &&. The reply "
                "starts with the exit code."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "The bash command."},
                    "timeout_seconds": {
                        "type": "integer", "minimum": 1, "maximum": MAX_COMMAND_S,
                        "description": "Stop the command after this long. Default 120.",
                    },
                },
                "required": ["command"],
            },
        ),
        Tool(
            name="read",
            description=f"Read a text file in the sandbox. Relative paths start in {WORKDIR}.",
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "start_line": {"type": "integer", "minimum": 1, "description": "Default 1."},
                    "lines": {"type": "integer", "minimum": 1, "maximum": MAX_READ_LINES},
                },
                "required": ["path"],
            },
        ),
        Tool(
            name="write",
            description=(
                f"Create or replace a text file in the sandbox. Relative paths start in {WORKDIR}; "
                "missing folders are created."
            ),
            inputSchema={
                "type": "object",
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                "required": ["path", "content"],
            },
        ),
        *(
            Tool(name=t["name"], description=t["description"], inputSchema=t["input_schema"])
            for t in tool_definitions()
        ),
    ]


def _reply(text: str, *, error: bool = False, images: list | None = None) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text), *(images or [])], isError=error)


def _slice(text: str, start: int, count: int) -> str:
    lines = text.splitlines()
    part = "\n".join(lines[start - 1:start - 1 + count])
    if len(part) > MAX_READ_CHARS:
        part = part[:MAX_READ_CHARS] + "\n[cut here]"
    end = min(start - 1 + count, len(lines))
    if end < len(lines):
        part += f"\n[lines {start} to {end} of {len(lines)}]"
    return part or "(empty)"


async def _browse(browser: SandboxBrowser, name: str, args: dict) -> CallToolResult:
    result = await browser.call(name, args)
    failed = bool(result.get("exit_code"))
    text = str(result.get("error") or result.get("stderr") or result.get("stdout") or "Done.")
    if not failed and "- [Snapshot](" in text and "filename" not in args:
        # Playwright only links to a file with the page in it. Put the page itself
        # here, so Claude doesn't need a second call to see what happened.
        page = (await browser.call("browser_snapshot")).get("stdout") or ""
        if _SNAPSHOT in page:
            text = text.split(_SNAPSHOT, 1)[0] + _SNAPSHOT + page.split(_SNAPSHOT, 1)[1]
    if len(text) > MAX_PAGE_CHARS:
        text = text[:MAX_PAGE_CHARS] + "\n[page cut here: use browser_find, or a snapshot of one part]"
    images = [
        ImageContent(type="image", data=i["data"], mimeType=i["mimeType"])
        for i in result.get("images") or []
    ]
    if name in CHANGES_PAGE and not failed:
        await _show_person(browser)
    return _reply(_untrusted(name, text), error=failed, images=images)


async def _show_person(browser: SandboxBrowser) -> None:
    """Save what the page looks like for the chat. Claude isn't sent this
    picture, so it uses none of the person's allowance."""
    path = os.environ.get(SCREENSHOT_ENV)
    if not path:
        return
    try:
        shot = await browser.call("browser_take_screenshot", {"type": "jpeg"}, timeout=15)
        data = base64.b64decode(shot["images"][0]["data"])
        with open(path + ".part", "wb") as f:
            f.write(data)
        os.replace(path + ".part", path)
    except (SandboxUnavailableError, KeyError, IndexError, ValueError, OSError):
        pass  # The card just has no picture.


def _untrusted(label: str, text: str) -> str:
    return untrusted_context_message(f"sandbox {label}", text)["content"]


async def _dispatch(sandbox: AgentSandbox, name: str, args: dict) -> CallToolResult:
    if name == "run":
        command = str(args.get("command") or "")
        if not command.strip():
            return _reply("command is required", error=True)
        code, output = await sandbox.run(command, args.get("timeout_seconds") or 120)
        output = output or "(no output)"
        if is_outside_source("bash", command):
            output = _untrusted("command output", output)
        return _reply(f"[exit code {code}]\n{output}", error=code != 0)

    if name == "read":
        path = sandbox_path(args.get("path"))
        text = (await sandbox.read_bytes(path)).decode("utf-8", errors="replace")
        return _reply(_slice(
            text, max(int(args.get("start_line") or 1), 1),
            min(int(args.get("lines") or MAX_READ_LINES), MAX_READ_LINES),
        ))

    if name == "write":
        path = sandbox_path(args.get("path"))
        content = str(args.get("content") or "")
        await sandbox.write_file(path, content)
        return _reply(f"Wrote {len(content)} characters to {path}")

    if name in BROWSER_TOOLS:
        return await _browse(sandbox.browser, name, args)

    return _reply(f"Unknown tool: {name}", error=True)


@server.call_tool()
async def call_tool(name: str, arguments: dict) -> CallToolResult:
    async with _lock:
        try:
            return await _dispatch(await _get_sandbox(), name, arguments or {})
        except (ValueError, OSError) as exc:
            return _reply(str(exc), error=True)
        except SandboxUnavailableError as exc:
            return _reply(f"{exc}\nTools only work in the sandbox. If this keeps happening, tell the user.", error=True)


async def main() -> None:
    try:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, server.create_initialization_options())
    finally:
        # Cerberus owns the sandbox and deletes it; only the connection is ours.
        if _sandbox is not None:
            await _sandbox.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
