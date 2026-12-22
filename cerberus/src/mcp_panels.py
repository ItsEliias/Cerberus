"""Interactive panels from MCP servers (the "MCP Apps" extension, 2026-01-26).

A tool can name a ``ui://`` page to show with its result. The page is written by
whoever wrote the server, so it is treated as hostile:

- It is served with ``Content-Security-Policy: sandbox``, so the browser gives it
  an origin of its own. It can't read Cerberus's page, cookies or storage.
- The policy blocks every network address the server didn't list for the panel,
  and a panel may never list a private address or Cerberus itself.
- It talks to Cerberus only by messages to static/js/mcpPanel.js. Through that it
  can use its own server's tools; anything that isn't read-only asks the user.

``McpManager`` attaches a panel to a tool result, ``tool_execution`` saves it
here for the chat's owner, and routes/mcp_panel_routes.py serves it.
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import logging
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from src.constants import DATA_DIR

logger = logging.getLogger(__name__)

EXTENSION = "io.modelcontextprotocol/ui"
MIME_TYPE = "text/html;profile=mcp-app"
PANEL_DIR = Path(DATA_DIR) / "mcp_panels"

MAX_HTML_BYTES = 5 * 1024 * 1024
MAX_SAVED = 300          # oldest go first; their chats keep the text result
_LOAD_TIMEOUT_S = 15
_ID = re.compile(r"[A-Za-z0-9_-]{22}")


# ── Talking to the server ────────────────────────────────────────────────────

def client_session(read_stream, write_stream):
    """A ClientSession that tells servers Cerberus can show panels.

    The 1.x library has no option for this, but it keeps extra capability
    fields, so the field is added as the handshake goes out.
    """
    from mcp import ClientSession
    from mcp.types import InitializeRequest

    class PanelClientSession(ClientSession):
        async def send_request(self, request, *args, **kwargs):
            inner = getattr(request, "root", request)
            if isinstance(inner, InitializeRequest):
                inner.params.capabilities.extensions = {EXTENSION: {"mimeTypes": [MIME_TYPE]}}
            return await super().send_request(request, *args, **kwargs)

    return PanelClientSession(read_stream, write_stream)


def tool_ui(tool: Any) -> Optional[Dict[str, Any]]:
    """{"uri", "visibility"} from a tool's _meta, or None for ordinary tools."""
    meta = getattr(tool, "meta", None)
    if not isinstance(meta, dict):
        return None
    ui = meta.get("ui") if isinstance(meta.get("ui"), dict) else {}
    uri = ui.get("resourceUri") or meta.get("ui/resourceUri")  # older servers
    visibility = ui.get("visibility")
    if not isinstance(visibility, list) or not visibility:
        visibility = ["model", "app"]
    uri = uri if isinstance(uri, str) and uri.startswith("ui://") else None
    if not uri and visibility == ["model", "app"]:
        return None
    return {"uri": uri, "visibility": visibility}


def model_may_use(tool: Dict[str, Any]) -> bool:
    return "model" in (tool.get("ui") or {}).get("visibility", ["model"])


def panel_may_use(tool: Dict[str, Any]) -> bool:
    return "app" in (tool.get("ui") or {}).get("visibility", ["app"])


async def load_view(session, uri: str) -> Dict[str, Any]:
    """The panel's HTML and what it asks for. Raises if there is no usable page."""
    from pydantic import AnyUrl
    found = await asyncio.wait_for(session.read_resource(AnyUrl(uri)), _LOAD_TIMEOUT_S)
    for item in found.contents:
        if (item.mimeType or "").replace(" ", "").lower() != MIME_TYPE:
            continue
        html = getattr(item, "text", None)
        if html is None:
            html = base64.b64decode(item.blob).decode("utf-8", "replace")
        if len(html.encode("utf-8")) > MAX_HTML_BYTES:
            raise ValueError("the panel's page is too big")
        ui = _ui_meta(item)
        if ui is None:
            ui = await _listed_ui(session, uri)
        return {"html": html, "csp": ui.get("csp") or {}, "border": ui.get("prefersBorder") is not False}
    raise ValueError(f"no {MIME_TYPE} page at {uri}")


def _ui_meta(thing: Any) -> Optional[Dict[str, Any]]:
    meta = getattr(thing, "meta", None)
    ui = meta.get("ui") if isinstance(meta, dict) else None
    return ui if isinstance(ui, dict) else None


async def _listed_ui(session, uri: str) -> Dict[str, Any]:
    """Servers may put the settings on the resource list instead."""
    try:
        listed = await asyncio.wait_for(session.list_resources(), _LOAD_TIMEOUT_S)
    except Exception:
        return {}
    return next((_ui_meta(r) or {} for r in listed.resources if str(r.uri) == uri), {})


async def open_panel(session, uri: str, tool: Dict[str, Any], arguments: Dict[str, Any], result) -> Optional[Dict[str, Any]]:
    """Everything needed to show the panel, or None. The text result still stands."""
    try:
        view = await load_view(session, uri)
    except Exception as exc:
        logger.warning("panel %s for %s didn't load: %s", uri, tool["name"], exc)
        return None
    return {
        **view,
        "tool": {
            "name": tool["name"],
            "description": tool.get("description") or "",
            "inputSchema": tool.get("input_schema") or {"type": "object"},
        },
        "arguments": arguments,
        "result": wire_result(result),
    }


def wire_result(result) -> Dict[str, Any]:
    return result.model_dump(mode="json", by_alias=True, exclude_none=True)


# ── The policy a panel runs under ────────────────────────────────────────────

_HOST = re.compile(r"(\*\.)?([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]")
_PRIVATE_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home", ".corp", ".home.arpa", ".ts.net")


def allowed_origins(listed: Any, own_host: str, schemes=("https",)) -> List[str]:
    """The public origins from a server's list. Everything else is dropped."""
    kept = []
    for value in listed if isinstance(listed, list) else []:
        try:
            parts = urlsplit(str(value).strip().lower())
            host, port = parts.hostname or "", parts.port
        except ValueError:
            continue
        if parts.scheme not in schemes or parts.path not in ("", "/") or parts.username:
            continue
        if not _HOST.fullmatch(host) or host.endswith(_PRIVATE_SUFFIXES):
            continue
        bare = host.removeprefix("*.")
        if own_host == bare or own_host.endswith("." + bare):
            continue  # Cerberus itself, or a wildcard that covers it
        origin = f"{parts.scheme}://{host}" + (f":{port}" if port else "")
        if origin not in kept:
            kept.append(origin)
    return kept[:50]


def build_csp(csp: Dict[str, Any], own_host: str) -> str:
    own_host = own_host.lower().rstrip(".")
    try:
        ipaddress.ip_address(own_host.strip("[]"))
        own_host = ""  # an address can't match a listed name
    except ValueError:
        pass
    files = " ".join(allowed_origins(csp.get("resourceDomains"), own_host))
    connect = " ".join(allowed_origins(csp.get("connectDomains"), own_host, ("https", "wss")))

    def rule(name: str, *base: str) -> str:
        return " ".join(part for part in (name, *base, files) if part)

    # No 'self' anywhere: that would mean Cerberus's own files.
    return "; ".join([
        "default-src 'none'",
        rule("script-src", "'unsafe-inline'", "blob:"),
        rule("style-src", "'unsafe-inline'"),
        rule("img-src", "data:", "blob:"),
        rule("font-src", "data:"),
        rule("media-src", "data:", "blob:"),
        f"connect-src {connect or chr(39) + 'none' + chr(39)}",
        "worker-src blob:",
        "frame-src 'none'",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'none'",
        "frame-ancestors 'self'",
        "sandbox allow-scripts allow-forms",
    ])


# ── Saved panels ─────────────────────────────────────────────────────────────

def save(panel: Dict[str, Any], *, owner: Optional[str], server_id: str) -> Optional[str]:
    """Keep a panel for this owner's chat. Returns its id, or None."""
    panel_id = secrets.token_urlsafe(16)
    data = {**panel, "owner": owner or "", "server_id": server_id, "created_at": time.time()}
    try:
        PANEL_DIR.mkdir(parents=True, exist_ok=True)
        path = PANEL_DIR / f"{panel_id}.json"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        _prune()
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("could not save the panel: %s", exc)
        return None
    return panel_id


def get(panel_id: str, owner: str) -> Optional[Dict[str, Any]]:
    if not _ID.fullmatch(panel_id or ""):
        return None
    try:
        data = json.loads((PANEL_DIR / f"{panel_id}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if data.get("owner") == (owner or "") else None


def _prune() -> None:
    files = sorted(PANEL_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for path in files[MAX_SAVED:]:
        path.unlink(missing_ok=True)
