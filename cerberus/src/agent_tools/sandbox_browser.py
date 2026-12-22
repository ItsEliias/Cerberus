"""
sandbox_browser.py — a browser that only ever runs inside a sandbox.

``SandboxBrowser`` drives the ``agent-browser`` command line inside a sandbox
that is already running. It needs one thing from the caller: an async ``run``
that executes an argument list in that sandbox. It never starts a sandbox,
never touches the host, and has no fallback, so whoever owns the sandbox stays
in charge of its image, network rules and lifetime.

Why agent-browser and not Playwright MCP: every action is one short command
over the exec channel the sandbox already has, so there is no second server or
open port to look after, and the page comes back as compact text with a ref
(``@e1``) for each element. It drives Debian's Chromium, which exists for
arm64, so it works on Apple Silicon.

What comes back from a page is untrusted. ``BrowserResult.text`` is wrapped in
the untrusted-content guard; use ``raw`` only for display.
"""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence
from urllib.parse import urlparse

from src.prompt_security import untrusted_context_message

BIN = "agent-browser"
SCREENSHOT_PATH = "/tmp/cerberus-browser.jpg"
COMMAND_TIMEOUT_S = 60
MAX_PAGE_CHARS = 20_000
MAX_SCREENSHOT_BYTES = 4 * 1024 * 1024

ACTIONS = (
    "open", "read", "snapshot", "click", "fill", "press", "select",
    "scroll", "back", "wait", "screenshot", "close",
)
# Actions that change the page, so the reply carries a fresh snapshot.
CHANGES_PAGE = frozenset({"open", "click", "fill", "press", "select", "scroll", "back", "wait"})

_REF_RE = re.compile(r"@?e\d{1,6}")
_KEY_RE = re.compile(r"[A-Za-z0-9+]{1,40}")
_DIRECTIONS = ("up", "down", "left", "right")

# (argv, timeout seconds) -> (exit code, combined output)
Runner = Callable[[Sequence[str], float], Awaitable[tuple]]


class BrowserError(ValueError):
    """The request itself is wrong. Safe to show to the model."""


@dataclass
class BrowserResult:
    ok: bool
    raw: str
    text: str
    jpeg: Optional[bytes] = None

    @property
    def jpeg_base64(self) -> str:
        return base64.b64encode(self.jpeg).decode("ascii") if self.jpeg else ""


def _clean_url(raw: Any) -> str:
    url = str(raw or "").strip()
    if url and "://" not in url:
        url = "https://" + url
    try:
        parsed = urlparse(url)
        host = parsed.hostname
        _ = parsed.port  # raises when what follows the colon is not a port
    except ValueError:
        host = None
    if not host or parsed.scheme not in ("http", "https"):
        raise BrowserError("url must be an http or https address")
    if any(ord(c) < 33 for c in url):
        raise BrowserError("url must not contain spaces or control characters")
    return url


def _clean_ref(raw: Any) -> str:
    ref = str(raw or "").strip()
    if not _REF_RE.fullmatch(ref):
        raise BrowserError("ref must be an element ref from the last snapshot, such as @e3")
    return "@" + ref.lstrip("@")


def build_args(action: str, params: Dict[str, Any]) -> List[str]:
    """Turn one browser action into an argument list, or raise BrowserError.

    Values from the model are only ever separate arguments, placed after ``--``
    where the command accepts free text, so they can't become options.
    """
    if action == "open":
        return ["open", _clean_url(params.get("url"))]
    if action == "read":
        return ["read"]
    if action == "snapshot":
        return ["snapshot", "-c"]
    if action == "click":
        return ["click", _clean_ref(params.get("ref"))]
    if action == "fill":
        return ["fill", _clean_ref(params.get("ref")), "--", str(params.get("text") or "")]
    if action == "select":
        return ["select", "--", _clean_ref(params.get("ref")), str(params.get("text") or "")]
    if action == "press":
        key = str(params.get("text") or "").strip()
        if not _KEY_RE.fullmatch(key):
            raise BrowserError("text must be a key such as Enter or Control+a")
        return ["press", key]
    if action == "scroll":
        direction = str(params.get("text") or "down").strip().lower()
        if direction not in _DIRECTIONS:
            raise BrowserError("text must be up, down, left or right")
        return ["scroll", direction, "600"]
    if action == "back":
        return ["back"]
    if action == "wait":
        try:
            seconds = float(params.get("seconds") or 2)
        except (TypeError, ValueError):
            raise BrowserError("seconds must be a number") from None
        return ["wait", str(int(min(max(seconds, 0.1), 20) * 1000))]
    if action == "screenshot":
        return [
            "screenshot", "--screenshot-format", "jpeg", "--screenshot-quality", "70", SCREENSHOT_PATH,
        ]
    if action == "close":
        return ["close"]
    raise BrowserError(f"action must be one of: {', '.join(ACTIONS)}")


class SandboxBrowser:
    def __init__(self, run: Runner, read_bytes: Callable[[str], Awaitable[bytes]]):
        self._run = run
        self._read_bytes = read_bytes

    async def act(self, action: str, params: Optional[Dict[str, Any]] = None) -> BrowserResult:
        """Do one action. Page-changing actions return the page as it is after."""
        code, output = await self._run(
            [BIN, *build_args(action, params or {})], COMMAND_TIMEOUT_S,
        )
        if code == 0 and action == "screenshot":
            return await self._load_screenshot()
        if code == 0 and action in CHANGES_PAGE:
            _, page = await self._run([BIN, "snapshot", "-c"], COMMAND_TIMEOUT_S)
            output = f"{output.strip()}\n\n{page}"
        return self._result(code == 0, output)

    async def screenshot(self) -> Optional[bytes]:
        """The current page as JPEG for a person to look at, or None."""
        code, _ = await self._run([BIN, *build_args("screenshot", {})], COMMAND_TIMEOUT_S)
        return (await self._load_screenshot()).jpeg if code == 0 else None

    async def _load_screenshot(self) -> BrowserResult:
        jpeg = await self._read_bytes(SCREENSHOT_PATH)
        if not jpeg.startswith(b"\xff\xd8\xff") or len(jpeg) > MAX_SCREENSHOT_BYTES:
            return self._result(False, "The screenshot could not be read.")
        return BrowserResult(True, "Screenshot taken.", "Screenshot of the current page.", jpeg)

    @staticmethod
    def _result(ok: bool, output: str) -> BrowserResult:
        raw = (output or "").strip() or "(no output)"
        if len(raw) > MAX_PAGE_CHARS:
            raw = raw[:MAX_PAGE_CHARS] + "\n[page cut here: scroll, or read a part of it]"
        return BrowserResult(ok, raw, untrusted_context_message("web page in the sandbox browser", raw)["content"])
