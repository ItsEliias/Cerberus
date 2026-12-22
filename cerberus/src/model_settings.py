"""Per-model settings: reasoning effort, context size and native tool calling.

An admin sets these for one model on one endpoint (Settings → Model endpoints).
They live as JSON on ``ModelEndpoint.model_settings``, keyed by model id, and
apply to every call that reaches that endpoint: chat, agents, scheduled tasks
and background utility calls. A setting left blank keeps the old behaviour.

Adapted from odysseus ``src/model_customization.py`` (AGPL-3.0). Cerberus stores
the settings on the endpoint row instead of a separate file, covers reasoning
effort and native tools, and leaves out the sampling overrides.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import threading
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

CONTEXT_MIN = 1024
CONTEXT_MAX = 2_000_000

# Reasoning levels each provider's request format accepts. Not every model of a
# provider supports every level; the provider then answers with its own error.
_OPENAI_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh")
EFFORT_LEVELS: Dict[str, tuple] = {
    "anthropic": ("low", "medium", "high", "xhigh", "max"),
    "ollama": ("none", "low", "medium", "high"),
    "chatgpt-subscription": ("low", "medium", "high", "xhigh"),
    # Runs through the Claude Code program, which takes none of these fields.
    "claude-subscription": (),
}

_LOOKUP_TTL = 5.0
_lock = threading.Lock()
_cache: Dict[str, Any] = {"at": None, "rows": []}


class ModelSettingsError(ValueError):
    """A setting is not valid. Safe to show to an admin."""


def _provider(url: str) -> str:
    from src.llm_core import _detect_provider
    return _detect_provider(url)


def effort_levels(url: str) -> tuple:
    return EFFORT_LEVELS.get(_provider(url), _OPENAI_LEVELS)


# ── Validation and storage format ───────────────────────────────────────────

def validate(settings: Any, url: str) -> Dict[str, Any]:
    """Return the settings that are set, or raise naming the bad one."""
    if not isinstance(settings, dict):
        raise ModelSettingsError("settings must be an object")
    unknown = set(settings) - {"reasoning_effort", "context_length", "native_tools"}
    if unknown:
        raise ModelSettingsError(f"unknown setting: {sorted(unknown)[0]}")

    clean: Dict[str, Any] = {}

    effort = settings.get("reasoning_effort")
    if effort not in (None, ""):
        levels = effort_levels(url)
        if not levels:
            raise ModelSettingsError("this provider has no reasoning effort setting")
        if effort not in levels:
            raise ModelSettingsError(f"reasoning_effort must be one of {', '.join(levels)}")
        clean["reasoning_effort"] = effort

    context = settings.get("context_length")
    if context not in (None, ""):
        if isinstance(context, bool) or not isinstance(context, int):
            raise ModelSettingsError("context_length must be a whole number")
        if not CONTEXT_MIN <= context <= CONTEXT_MAX:
            raise ModelSettingsError(
                f"context_length must be from {CONTEXT_MIN} to {CONTEXT_MAX}"
            )
        clean["context_length"] = context

    native_tools = settings.get("native_tools")
    if native_tools not in (None, ""):
        if not isinstance(native_tools, bool):
            raise ModelSettingsError("native_tools must be true, false or blank")
        clean["native_tools"] = native_tools
    return clean


def parse(raw: Optional[str]) -> Dict[str, Dict[str, Any]]:
    """Stored column → {model id: settings}. Malformed data reads as none."""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("Ignoring malformed model settings on an endpoint")
        return {}
    if not isinstance(data, dict):
        return {}
    return {m: s for m, s in data.items() if isinstance(s, dict) and s}


def dump(settings: Dict[str, Dict[str, Any]]) -> Optional[str]:
    kept = {m: s for m, s in settings.items() if s}
    return json.dumps(kept, sort_keys=True) if kept else None


# ── Lookup by the URL and model of a call ───────────────────────────────────

_CHAT_SUFFIXES = (
    "/v1/chat/completions", "/chat/completions", "/v1/messages", "/api/chat",
    "/responses", "/models", "/completions", "/v1", "/api",
)


def _server_key(url: str) -> str:
    """One key for every URL form of the same endpoint."""
    url = (url or "").strip().rstrip("/")
    for suffix in _CHAT_SUFFIXES:
        if url.endswith(suffix):
            return url[: -len(suffix)].rstrip("/")
    return url


def invalidate() -> None:
    """Forget cached rows after an endpoint changes."""
    with _lock:
        _cache["at"] = None
        _cache["rows"] = []


def _rows() -> List[Dict[str, Any]]:
    """Enabled endpoints that hold settings, re-read every few seconds."""
    now = time.monotonic()
    with _lock:
        if _cache["at"] is not None and now - _cache["at"] < _LOOKUP_TTL:
            return _cache["rows"]
    # Code that never opened the database has no endpoints to look up, and
    # importing it here would create one as a side effect.
    if "core.database" not in sys.modules:
        return []
    rows: List[Dict[str, Any]] = []
    try:
        from core.database import ModelEndpoint, SessionLocal
        from src.endpoint_resolver import build_chat_url

        db = SessionLocal()
        try:
            found = db.query(ModelEndpoint).filter(
                ModelEndpoint.is_enabled == True,  # noqa: E712
                ModelEndpoint.model_settings.isnot(None),
            ).all()
            for ep in found:
                keys = {_server_key(ep.base_url)}
                try:
                    keys.add(_server_key(build_chat_url(ep.base_url)))
                except Exception:
                    pass
                rows.append({"keys": keys, "settings": parse(ep.model_settings)})
        finally:
            db.close()
    except Exception as exc:
        logger.debug("model settings lookup failed: %s", exc)
        return []
    with _lock:
        _cache["at"] = now
        _cache["rows"] = rows
    return rows


def for_call(url: str, model: str) -> Dict[str, Any]:
    """Settings for a call, or {} when none apply.

    Two endpoints on the same server can disagree about one model. A call only
    carries the URL, so guessing between them would be arbitrary: neither applies.
    """
    if not url or not model:
        return {}
    key = _server_key(url)
    matches = [
        row["settings"][model] for row in _rows()
        if key in row["keys"] and model in row["settings"]
    ]
    if not matches:
        return {}
    if any(m != matches[0] for m in matches[1:]):
        logger.warning("Two endpoints on one server set %s differently; using neither", model)
        return {}
    return dict(matches[0])


def context_length(url: str, model: str) -> Optional[int]:
    return for_call(url, model).get("context_length")


def native_tools(url: str, model: str) -> Optional[bool]:
    return for_call(url, model).get("native_tools")


# ── Writing the settings into a request ─────────────────────────────────────

# OpenAI's chat completions API refuses reasoning_effort together with tools
# from GPT-5.4 on. Leaving it out keeps those requests working.
_OPENAI_NO_EFFORT_WITH_TOOLS = re.compile(r"^(?:openai/)?gpt-(?:5[.\-][4-9]|[6-9])")


def apply(payload: Dict[str, Any], url: str, model: str) -> Dict[str, Any]:
    """Add this model's settings to a built provider payload, in place."""
    settings = for_call(url, model)
    if not settings:
        return payload
    from src.llm_core import _host_match, _is_ollama_openai_compat_url

    provider = _provider(url)
    effort = settings.get("reasoning_effort")
    if effort and effort not in effort_levels(url):
        effort = None

    if provider == "ollama":
        # The builder skips its own default window, so set the chosen one here.
        if settings.get("context_length"):
            payload.setdefault("options", {})["num_ctx"] = settings["context_length"]
        if effort == "none":
            payload["think"] = False
        elif effort:
            # Only gpt-oss takes levels. Other thinking models are on or off.
            payload["think"] = effort if "gpt-oss" in model.lower() else True
        return payload

    if not effort:
        return payload
    if provider == "anthropic":
        payload["output_config"] = {**payload.get("output_config", {}), "effort": effort}
    elif provider == "chatgpt-subscription":
        payload["reasoning"] = {"effort": effort}
    elif provider == "openrouter":
        payload["reasoning"] = {"effort": effort}
    elif (
        payload.get("tools")
        and _host_match(url, "openai.com")
        and _OPENAI_NO_EFFORT_WITH_TOOLS.match(model.lower())
    ):
        logger.debug("Leaving out reasoning_effort for %s with tools", model)
    else:
        payload["reasoning_effort"] = effort
        # An explicit choice replaces the default that turns thinking off.
        if effort != "none" and _is_ollama_openai_compat_url(url):
            payload.pop("think", None)
    return payload
