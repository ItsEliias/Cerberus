"""Linear-time scanning for delimited text.

A pattern such as ``open[\\s\\S]*?close`` looks harmless, but when the closer is
missing ``re`` walks to the end of the text again from every opener. Text full
of openers then takes quadratic time, and the event loop is blocked meanwhile.
These helpers find the same spans in one forward pass: once an opener has no
closer after it, no later opener can have one either, so the scan stops.

Checking "is there a closer anywhere?" first is not enough, because one stray
closer ahead of the openers passes that check.
"""

from __future__ import annotations

import bisect
import re
from typing import Callable, Dict, Iterator, List, Optional, Sequence, Tuple

_SPACE_RE = re.compile(r"\s*")


def iter_delimited(text: str, open_re, close_re, pos: int = 0) -> Iterator[Tuple[re.Match, re.Match]]:
    """Yield ``(open_match, close_match)`` for each ``open[\\s\\S]*?close``."""
    while True:
        om = open_re.search(text, pos)
        if om is None:
            return
        cm = close_re.search(text, om.end())
        if cm is None:
            return
        yield om, cm
        pos = cm.end()


def sub_delimited(text: str, open_re, close_re, repl: Callable[[str], str] = lambda inner: "") -> str:
    """``re.sub`` of ``open([\\s\\S]*?)close``; ``repl`` receives the inner text."""
    out: List[str] = []
    last = 0
    for om, cm in iter_delimited(text, open_re, close_re):
        out.append(text[last:om.start()])
        out.append(repl(text[om.end():cm.start()]))
        last = cm.end()
    if not out:
        return text
    out.append(text[last:])
    return "".join(out)


def iter_tags(text: str, head_re) -> Iterator[Tuple[re.Match, int]]:
    """Yield ``(head_match, end)`` for each ``head[^>]*>``.

    ``head_re`` matches the tag up to its attributes and ``end`` is just past
    the ``>``. Attributes may contain ``<``.
    """
    pos = 0
    while True:
        head = head_re.search(text, pos)
        if head is None:
            return
        close = text.find(">", head.end())
        if close < 0:
            return
        yield head, close + 1
        pos = close + 1


def sub_tags(text: str, head_re, repl: Callable[[re.Match, str], str], *, eat_space: bool = False) -> str:
    """``re.sub`` of ``head([^>]*)>``; ``repl`` receives the head match and the
    attributes. ``eat_space`` also drops the whitespace after the tag."""
    out: List[str] = []
    last = 0
    for head, end in iter_tags(text, head_re):
        out.append(text[last:head.start()])
        out.append(repl(head, text[head.end():end - 1]))
        last = _SPACE_RE.match(text, end).end() if eat_space else end
    if not out:
        return text
    out.append(text[last:])
    return "".join(out)


_WORD_TAG_OPEN_RE = re.compile(r"<(\w+)>")
_WORD_TAG_CLOSE_RE = re.compile(r"</(\w+)>")


def iter_word_tags(text: str) -> Iterator[Tuple[str, str]]:
    """Yield ``(name, inner)`` for each ``<(\\w+)>([\\s\\S]*?)</\\1>``.

    Closers are indexed by name first, so many different unclosed names cost no
    more than one repeated name.
    """
    closers: Dict[str, List[int]] = {}
    for cm in _WORD_TAG_CLOSE_RE.finditer(text):
        closers.setdefault(cm.group(1), []).append(cm.start())
    if not closers:
        return
    pos = 0
    while True:
        om = _WORD_TAG_OPEN_RE.search(text, pos)
        if om is None:
            return
        name = om.group(1)
        starts = closers.get(name, ())
        i = bisect.bisect_left(starts, om.end())
        if i == len(starts):
            pos = om.end()
            continue
        yield name, text[om.end():starts[i]]
        pos = starts[i] + len(name) + 3


def iter_sections(text: str, markers: Sequence[str]) -> Iterator[Tuple[str, ...]]:
    """Yield the texts between ``markers`` for each ``m0(.*?)m1(.*?)m2...``."""
    pos = 0
    while True:
        start = text.find(markers[0], pos)
        if start < 0:
            return
        pos = start + len(markers[0])
        parts = []
        for marker in markers[1:]:
            end = text.find(marker, pos)
            if end < 0:
                return
            parts.append(text[pos:end])
            pos = end + len(marker)
        yield tuple(parts)


def outer_span(text: str, opener: str, closer: str) -> Optional[str]:
    """The text from the first ``opener`` to the last ``closer``, both included,
    as a greedy ``\\[[\\s\\S]*\\]`` finds it. None when there is no such span."""
    start, end = text.find(opener), text.rfind(closer)
    return text[start:end + len(closer)] if 0 <= start < end else None


def drop_tags(text: str) -> str:
    """``re.sub(r"<[^>]+>", "", text)``."""
    out: List[str] = []
    last = pos = 0
    while True:
        start = text.find("<", pos)
        end = text.find(">", start + 1) if start >= 0 else -1
        if end < 0:
            break
        if end > start + 1:
            out.append(text[last:start])
            last = end + 1
        pos = end + 1
    return "".join(out) + text[last:]


_FENCE_OPEN_RE = re.compile(r"```(?:json)?\s*")
_FENCE_RE = re.compile(r"```")
_FENCE_MARKER_RE = re.compile(r"^```(?:json)?\s*|```$", re.MULTILINE)


def fenced_body(text: str) -> Optional[str]:
    """The stripped contents of the first ``` or ```json block, or None."""
    for om, cm in iter_delimited(text, _FENCE_OPEN_RE, _FENCE_RE):
        return text[om.end():cm.start()].strip()
    return None


def drop_fence_markers(text: str) -> str:
    """Remove ``` and ```json lines from around a JSON reply."""
    return _FENCE_MARKER_RE.sub("", text).strip()
