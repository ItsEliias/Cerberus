"""Says in plain words what a tool call waiting for approval would do.

Everything here is worked out from the arguments that will be run. The model
that asked for the action has no say in how its request is described.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

# How much of a long body goes to the browser. When it is cut, the card says so.
MAX_BODY = 20_000

_CALENDAR = {
    "create_event": "Add an event to your calendar",
    "update_event": "Change an event in your calendar",
    "delete_event": "Delete an event from your calendar",
}
_CALENDAR_ALIASES = {"create": "create_event", "update": "update_event", "delete": "delete_event"}


def _args(content: Any) -> Dict[str, Any]:
    from src.tool_implementations import _parse_tool_args
    try:
        parsed = _parse_tool_args(content)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return ", ".join(_text(v) for v in value)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


def _fields(args: Dict[str, Any], names: List[tuple]) -> List[Dict[str, str]]:
    return [{"label": label, "value": _text(args[key])}
            for key, label in names if args.get(key) not in (None, "", [])]


def describe(tool: str, content: Any) -> Dict[str, Any]:
    """title, effect, fields and body for an approval card.

    Arguments that don't fit the expected shape are shown raw. A card must never
    hide something it didn't understand.
    """
    raw = content if isinstance(content, str) else _text(content)
    title = f"Use {tool}"
    effect = "This can change something outside the chat."
    fields: List[Dict[str, str]] = []
    body = raw
    shown = set()

    if tool in ("mcp__email__send_email", "send_email"):
        args = _args(content)
        if args:
            title, effect = "Send an email", "It goes to other people and can't be taken back."
            names = [("to", "To"), ("cc", "Cc"), ("bcc", "Bcc"), ("subject", "Subject"), ("account", "From account")]
            fields, body = _fields(args, names), _text(args.get("body"))
            shown = {k for k, _ in names} | {"body"}
            fields += _others(args, shown)
    elif tool == "manage_calendar":
        args = _args(content)
        if isinstance(args.get("events"), list) and not args.get("action"):
            title = f"Add {len(args['events'])} events to your calendar"
            effect = "Your calendar changes straight away."
            body = json.dumps(args, ensure_ascii=False, indent=2)
        elif args:
            action = str(args.get("action") or "").replace("-", "_").strip().lower()
            action = _CALENDAR_ALIASES.get(action, action)
            title = _CALENDAR.get(action, "Change your calendar")
            effect = ("The event is removed straight away." if action == "delete_event"
                      else "Your calendar changes straight away.")
            names = [("summary", "Event"), ("title", "Event"), ("dtstart", "Starts"), ("dtend", "Ends"),
                     ("location", "Where"), ("uid", "Event id"), ("rrule", "Repeats")]
            fields, body = _fields(args, names), _text(args.get("description"))
            shown = {k for k, _ in names} | {"action", "description"}
            fields += _others(args, shown)
    elif tool == "write_file":
        path, _, text = raw.partition("\n")
        title, effect = "Write a file", "If the file already exists, all of it is replaced."
        fields, body = [{"label": "File", "value": path.strip()}], text
    elif tool == "edit_file":
        args = _args(content)
        if args.get("path"):
            title = "Edit a file"
            effect = ("Every match in the file is replaced." if args.get("replace_all")
                      else "One place in the file is replaced.")
            fields = [{"label": "File", "value": _text(args["path"])}]
            body = f"--- Remove\n{_text(args.get('old_string'))}\n+++ Put in its place\n{_text(args.get('new_string'))}"
            fields += _others(args, {"path", "old_string", "new_string", "replace_all"})

    return {
        "title": title,
        "effect": effect,
        "fields": fields,
        "body": body[:MAX_BODY],
        "hidden_chars": max(0, len(body) - MAX_BODY),
    }


def _others(args: Dict[str, Any], shown: set) -> List[Dict[str, str]]:
    return [{"label": key, "value": _text(val)} for key, val in sorted(args.items())
            if key not in shown and val not in (None, "", [])]
