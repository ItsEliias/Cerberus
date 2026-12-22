"""Keeps the start of a conversation identical between requests, so providers
can reuse the work they already did on it.

A provider only reuses a prompt up to the first byte that differs from an
earlier request. The order is tools, then system prompt, then messages, so one
extra tool throws away everything after it. This module:

- keeps the tools a chat has already been offered, instead of picking a new set
  for every message (`keep_tools`);
- marks where Claude may store and find the conversation (`mark_points`,
  `mark_openrouter`);
- moves to Claude's one-hour cache once a chat has shown it pauses for longer
  than the five-minute one lasts (`cache_control`).

The layout of the marks, skipping one-off requests and the move to one hour
follow hermes-agent agent/prompt_caching.py and agent/prompt_cache_lifecycle at
fc64a5df (MIT). hermes also re-sends requests while a chat is idle to keep its
cache alive. That spends money when nobody asked for anything, so it isn't here.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

_SHORT_S = 300
_LONG_S = 3600
_MAX_CHATS = 500

_TOOLS_MIN, _TOOLS_MAX = 8, 30
_TOKENS_PER_TOOL = 350


@dataclass
class _Chat:
    tools: Set[str] = field(default_factory=set)
    admin: bool = False
    tools_at: float = 0.0
    last_request: float = 0.0
    long_pauses: bool = False


_chats: "OrderedDict[str, _Chat]" = OrderedDict()
_lock = threading.Lock()


def _chat(session_id: str) -> _Chat:
    """The caller holds the lock."""
    chat = _chats.pop(session_id, None) or _Chat()
    _chats[session_id] = chat
    while len(_chats) > _MAX_CHATS:
        _chats.popitem(last=False)
    return chat


def keep_tools(session_id: Optional[str], picked: Set[str], needs_admin: bool,
               context_length: int = 0) -> Tuple[Set[str], bool]:
    """Add the tools this chat was offered before to the ones picked for this message.

    This only decides what is offered. Whether a tool may run is still checked
    separately, so a tool that has since been switched off stays off.

    Starts again with just `picked` when the set grows too large for the model,
    or when the chat was idle so long that no cache can still be alive.
    """
    if not session_id:
        return picked, needs_admin
    limit = _TOOLS_MAX
    if context_length > 0:
        # Leave at least seven eighths of the window for the conversation.
        limit = max(_TOOLS_MIN, min(_TOOLS_MAX, context_length // 8 // _TOKENS_PER_TOOL))
    now = time.monotonic()
    with _lock:
        chat = _chat(session_id)
        if now - chat.tools_at > _LONG_S:
            chat.tools, chat.admin = set(), False
        if len(chat.tools | picked) > limit:
            chat.tools, chat.admin = set(), False
        chat.tools = chat.tools | picked
        chat.admin = chat.admin or needs_admin
        chat.tools_at = now
        return set(chat.tools), chat.admin


def cache_control(session_id: Optional[str] = None) -> Dict[str, str]:
    """The mark for this request.

    Storing for an hour costs 2x the normal input price instead of 1.25x, so it
    only pays in a chat whose five-minute cache keeps running out.
    """
    if session_id:
        now = time.monotonic()
        with _lock:
            chat = _chat(session_id)
            if chat.last_request and _SHORT_S < now - chat.last_request < _LONG_S:
                chat.long_pauses = True
            chat.last_request = now
            if chat.long_pauses:
                return {"type": "ephemeral", "ttl": "1h"}
    return {"type": "ephemeral"}


def mark_points(messages: List[Dict]) -> List[int]:
    """Which messages (OpenAI format, no system message) end a reusable stretch.

    The last one, for the next round of the same turn. And the last reply before
    the newest user message, for the next turn: the newest message carries the
    time and other passing details that are gone from the history afterwards.
    Nothing is marked for a one-off request, because no later one could reuse it.
    """
    if not any(m.get("role") == "assistant" for m in messages):
        return []
    points = [len(messages) - 1]
    newest = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    for i in range(newest - 1, -1, -1):
        if messages[i].get("role") == "assistant" and not messages[i].get("tool_calls"):
            points.insert(0, i)
            break
    return points


def mark_message(message: Dict[str, Any], mark: Dict[str, str]) -> Dict[str, Any]:
    """A copy of `message` with the mark on its last block. Empty text can't be
    marked, so such a message comes back unchanged."""
    content = message.get("content")
    if isinstance(content, str):
        if not content.strip():
            return message
        return {**message, "content": [{"type": "text", "text": content, "cache_control": mark}]}
    if not isinstance(content, list) or not content or not isinstance(content[-1], dict):
        return message
    last = content[-1]
    if last.get("type") == "text" and not str(last.get("text") or "").strip():
        return message
    return {**message, "content": content[:-1] + [{**last, "cache_control": mark}]}


def mark_openrouter(payload: Dict[str, Any], session_id: Optional[str]) -> None:
    """Claude on OpenRouter reads the same marks from OpenAI-style messages.
    Every other model there does its own caching and needs none."""
    if not str(payload.get("model") or "").startswith("anthropic/"):
        return
    messages = payload.get("messages") or []
    system = [i for i, m in enumerate(messages) if m.get("role") == "system"][:1]
    offset = len(system)
    points = [offset + i for i in mark_points(messages[offset:])]
    if not points and not payload.get("tools"):
        return
    mark = cache_control(session_id)
    payload["messages"] = [
        mark_message(m, mark) if i in points or i in system else m for i, m in enumerate(messages)
    ]


def is_one_hour(payload: Dict[str, Any]) -> bool:
    blocks = (payload.get("tools") or [])[-1:] + (payload.get("system") or [])[-1:]
    return any((b.get("cache_control") or {}).get("ttl") == "1h" for b in blocks)


def anthropic_usage(usage: Dict[str, Any], one_hour: bool) -> Dict[str, int]:
    """Token counts from a Claude response.

    Claude reports only the uncached part as `input_tokens`. The context meter
    needs all of it, and the cost needs each part at its own price.
    """
    fresh = int(usage.get("input_tokens") or 0)
    read = int(usage.get("cache_read_input_tokens") or 0)
    write = int(usage.get("cache_creation_input_tokens") or 0)
    out = {"input_tokens": fresh + read + write}
    if read or write:
        out["cached_tokens"] = read
        out["cost_input_tokens"] = round(fresh + read * 0.1 + write * (2 if one_hour else 1.25))
    return out
