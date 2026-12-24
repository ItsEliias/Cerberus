"""Keeps credentials and forged lines out of the logs.

Secrets reach logs by accident: httpx logs every request URL (Google search
puts the API key in the query, Telegram puts the bot token in the path), and
exceptions quote the URL that failed. `SanitizingFormatter` cleans every line
at the point where it is written, so each `logger.info(...)` in the code base
doesn't have to get it right. Standard library only, because the chat gateway
imports it too.
"""

from __future__ import annotations

import copy
import logging
import re
from typing import Any
from urllib.parse import urlparse, urlunparse

# Bounded repetitions, so a hostile line can't make a pattern run away.
_ANSI_RE = re.compile(r"\x1b(?:\[[0-9;?]{0,32}[ -/]{0,4}[@-~]|\][^\x07\x1b]{0,256}(?:\x07|\x1b\\)|)")
_SECRET_NAME = (
    r"(?:x[_-])?(?:api[_-]?key|apikey|auth[_-]?token|access[_-]?token|refresh[_-]?token|id[_-]?token|bot[_-]?token|"
    r"client[_-]?secret|master[_-]?password|secret|password|passwd|pwd|authorization|bw_session)"
)
_REDACTIONS = (
    # https://user:pass@host
    (re.compile(r"\b([a-z][a-z0-9+.-]{1,15}://)[^\s/'\"`]{1,512}@", re.I), r"\1***@"),
    # ?api_key=…, &token=…
    (re.compile(rf"([?&](?:{_SECRET_NAME}|key|token|auth|sig|signature|code)=)[^\s&'\"`#]{{1,4096}}", re.I), r"\1***"),
    # {"api_key": "…"}, password='…'
    (re.compile(rf"({_SECRET_NAME}\\?[\"']?\s{{0,4}}[:=]\s{{0,4}}\\?[\"'])[^\"'\\]{{1,4096}}", re.I), r"\1***"),
    # Authorization: Bearer …
    (re.compile(r"\b(Bearer[ \t]{1,4}|authorization[\"']?[:=][ \t]{0,4}[\"']?(?:Basic|Token)[ \t]{1,4})"
                r"[A-Za-z0-9._~+/=-]{8,4096}", re.I), r"\1***"),
    # Secrets that are part of a URL path
    (re.compile(r"(/bot)\d{5,20}:[A-Za-z0-9_-]{20,128}"), r"\1***"),
    (re.compile(r"(/api/webhooks/\d{5,30}/)[A-Za-z0-9_-]{20,256}"), r"\1***"),
    (re.compile(r"(hooks\.slack\.com/(?:services|workflows)/)[A-Za-z0-9_/-]{10,256}"), r"\1***"),
    # Tokens recognisable by their prefix
    (re.compile(
        r"\b(?:sk-[A-Za-z0-9_-]{12,512}|gh[opsur]_[A-Za-z0-9]{20,256}|github_pat_[A-Za-z0-9_]{20,256}"
        r"|AIza[0-9A-Za-z_-]{20,256}|hf_[A-Za-z0-9]{20,256}|gsk_[A-Za-z0-9]{20,256}|tvly-[A-Za-z0-9_-]{12,256}"
        r"|xox[a-z]-[A-Za-z0-9-]{10,512}|xapp-[A-Za-z0-9-]{10,512}|ody_[A-Za-z0-9_-]{20,128})"
    ), "***"),
)
_CONTROLS = {i: None for i in (*range(0x00, 0x20), *range(0x7F, 0xA0))}
_ONE_LINE = str.maketrans({**{chr(k): v for k, v in _CONTROLS.items()}, "\r": "\\r", "\n": "\\n", "\t": " "})
_MULTI_LINE = str.maketrans({**{chr(k): v for k, v in _CONTROLS.items()}, "\n": "\n", "\t": "\t"})


def redact_secrets(value: Any) -> str:
    """`value` as text with credentials replaced by ***."""
    text = "" if value is None else str(value)
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def sanitize_log_text(value: Any, *, keep_newlines: bool = False) -> str:
    """Redact credentials and drop terminal escapes and control characters.

    Line breaks become a literal \\n unless `keep_newlines` is set, so text from
    outside can't forge a log line of its own.
    """
    text = _ANSI_RE.sub("", "" if value is None else str(value))
    return redact_secrets(text).translate(_MULTI_LINE if keep_newlines else _ONE_LINE)


def redact_url(url: str) -> str:
    """Scheme, host, port and path of `url`, without userinfo, query or fragment."""
    try:
        parsed = urlparse(url or "")
        host = parsed.hostname or ""
        if ":" in host:  # IPv6
            host = f"[{host}]"
        if parsed.port:
            host = f"{host}:{parsed.port}"
        return urlunparse((parsed.scheme, host, parsed.path, "", "", ""))
    except ValueError:
        return "<endpoint>"


def _one_record(value: Any) -> str:
    """Sanitized text whose continuation lines are marked, so none of them can
    pass for a log record of its own."""
    return sanitize_log_text(value, keep_newlines=True).replace("\n", "\n  | ")


class SanitizingFormatter(logging.Formatter):
    """`logging.Formatter` that sanitizes the message and any traceback."""

    def format(self, record: logging.LogRecord) -> str:
        # Work on a copy: other handlers share the record.
        safe = copy.copy(record)
        safe.msg = _one_record(record.getMessage())
        safe.args = None
        if record.exc_info:
            safe.exc_text = _one_record(self.formatException(record.exc_info))
        elif record.exc_text:
            safe.exc_text = _one_record(record.exc_text)
        if record.stack_info:
            safe.stack_info = _one_record(record.stack_info)
        return super().format(safe)


def configure_logging(level: Any, fmt: str) -> None:
    """`logging.basicConfig` to stderr with `SanitizingFormatter`."""
    handler = logging.StreamHandler()
    handler.setFormatter(SanitizingFormatter(fmt))
    logging.basicConfig(level=level, handlers=[handler])
