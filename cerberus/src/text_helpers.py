"""Text-cleanup helpers shared across LLM-output paths.

Single source of truth for `<think>`-tag stripping, Qwen-style "Thinking
Process" blocks, and the soft "reasoning prose" heuristic that catches
chain-of-thought leaks from models that don't tag their reasoning.

Before this module, six different files (`email_routes.py`,
`chat_helpers.py`, `note_routes.py`, `builtin_actions.py`, `research_utils.py`,
`agent_loop.py`) each had their own variant of the same regex. They all
broke in slightly different ways on the edges (unclosed `<think>`, nested
tags, model emitting `<thinking>` instead of `<think>`).
"""

from __future__ import annotations

import re

from src.text_scanning import iter_tags, sub_delimited, sub_tags

_THINK_TAG_NAME = r"(?:think(?:ing)?|thought|reason(?:ing)?|scratchpad)"

# Model output is untrusted, so these are only ever the start of a tag or one
# whole tag: `src.text_scanning` pairs them up in a single forward pass. One
# pattern spanning `<think ...>...</think>` takes quadratic time on output full
# of openers.
_THINK_OPEN_RE = re.compile(rf"<{_THINK_TAG_NAME}>", re.IGNORECASE)
_THINK_CLOSE_RE = re.compile(rf"</{_THINK_TAG_NAME}>\s*", re.IGNORECASE)
# Any opening or closing tag, whatever follows the name.
_THINK_TAG_HEAD_RE = re.compile(rf"</?{_THINK_TAG_NAME}", re.IGNORECASE)
# Streaming models occasionally emit `<thinking time="0.42">`-style attributes.
# Normalize to a plain `<think>` so the patterns above catch them.
_THINK_ATTR_HEAD_RE = re.compile(rf"<{_THINK_TAG_NAME}(?=\s)", re.IGNORECASE)
_THINK_ATTR_CLOSE_HEAD_RE = re.compile(rf"</{_THINK_TAG_NAME}(?=\s)", re.IGNORECASE)
_GEMMA_THOUGHT_OPEN_RE = re.compile(r"<\|channel>thought\s*\n?[\s\S]*$", re.IGNORECASE)
_GEMMA_RESPONSE_OPEN_RE = re.compile(r"<\|channel>response\s*\n?", re.IGNORECASE)
_GEMMA_CHANNEL_CLOSE_RE = re.compile(r"<channel\|>", re.IGNORECASE)
_THOUGHT_TAG_HEAD_RE = re.compile(r"<thought(?=[\s>])", re.IGNORECASE)
_THOUGHT_TAG_CLOSE_RE = re.compile(r"</thought>", re.IGNORECASE)
_GEMMA_THOUGHT_START_RE = re.compile(r"<\|channel>thought\s*", re.IGNORECASE)
_GEMMA_THOUGHT_END_RE = re.compile(r"<channel\|>\s*", re.IGNORECASE)
# Qwen and a few other models prefix the response with a "Thinking Process:"
# block before the real answer.
_QWEN_THINKING_RE = re.compile(
    r"^Thinking Process:.*?(?=\n\n#|\n\n\*\*|\Z)",
    re.IGNORECASE | re.DOTALL,
)
# Leaked prompt-echo headers (a few models replay the request before answering).
_PROMPT_ECHO_RES = (
    re.compile(r"^The user asks:.*?(?=\n\n#|\n\n\*\*[A-Z]|\Z)", re.DOTALL),
    re.compile(r"^We need to.*?(?=\n\n#|\n\n\*\*[A-Z]|\Z)", re.DOTALL),
)

# Aggressive heuristic for untagged reasoning prose (models that don't wrap
# CoT in `<think>` tags). Only applied as opt-in (`prose=True`) because it
# false-positives on legit user content like "Looking at the attached file…".
_REASONING_PREFIX_RE = re.compile(
    r"^\s*(?:"
    r"the user (?:wants|is|asks|needs|wrote|said|told|messaged|requested)|"
    r"i (?:need|should|have|'ll|will|am going)(?: to)? (?:write|draft|reply|respond|read|check|look|review|consider|think|provide|generate|produce|craft|compose|acknowledge|summarize|answer|give|keep|aim|make|address|focus|use|just|simply|analyze|format|create|build|note|decide)|"
    r"let me (?:think|look|see|check|read|review|consider|draft|write|analyze|format|summarize|create|produce|craft|note|extract|identify|figure)|"
    r"looking at (?:the|this|that)|"
    r"(?:okay|alright|hmm|right|so|well|first|next|now)[,.]?\s+(?:the|i|let|so|now|this|here)|"
    r"based on (?:the|this|what|context)|"
    r"to (?:draft|write|reply|respond|summarize|answer)"
    r")\b",
    re.IGNORECASE,
)


def _strip_reasoning_prose(text: str) -> str:
    if not text or not text.strip():
        return text
    paragraphs = re.split(r"\n\s*\n", text.strip())
    if len(paragraphs) <= 1:
        return text
    # Strip only a LEADING contiguous run of reasoning paragraphs. Keeping the
    # text after the *last* reasoning paragraph destroyed the real answer when a
    # reasoning-style sentence trailed it: keep became empty and the function
    # returned that trailing sentence instead of the answer above it.
    first_keep = 0
    for i, p in enumerate(paragraphs):
        if _REASONING_PREFIX_RE.match(p):
            first_keep = i + 1
        else:
            break
    if first_keep == 0:
        return text
    keep = paragraphs[first_keep:]
    return "\n\n".join(keep).strip() if keep else text


def normalize_thinking_markup(text: str) -> str:
    """Canonicalize supported thinking wrappers to `<think>` markup.

    The chat UI and persistence layer already understand `<think>...</think>`.
    Gemma 4 may instead emit `<|channel>thought\n...<channel|>`, and some
    gateways/models emit `<thought>...</thought>`. Normalize those shapes into
    the existing representation and strip empty thought channels.
    """
    if not text:
        return text
    out = sub_tags(text, _THOUGHT_TAG_HEAD_RE, lambda _head, attrs: f"<think{attrs}>")
    out = _THOUGHT_TAG_CLOSE_RE.sub("</think>", out)

    def _replace_gemma_thought(inner: str) -> str:
        thought = inner.strip()
        return f"<think>{thought}</think>\n" if thought else ""

    out = sub_delimited(out, _GEMMA_THOUGHT_START_RE, _GEMMA_THOUGHT_END_RE, _replace_gemma_thought)
    out = sub_delimited(out, _GEMMA_RESPONSE_OPEN_RE, _GEMMA_CHANNEL_CLOSE_RE, lambda inner: inner)
    out = _GEMMA_RESPONSE_OPEN_RE.sub("", out)
    out = _GEMMA_CHANNEL_CLOSE_RE.sub("", out)
    return out


_PLAIN_THINK_OPEN_RE = re.compile(r"<think(?:ing)?>", re.IGNORECASE)
_PLAIN_THINK_CLOSE_RE = re.compile(r"</think(?:ing)?>", re.IGNORECASE)


def strip_closed_think(text: str) -> str:
    """Remove complete ``<think>...</think>`` blocks and nothing else: a block
    that was never closed and a stray closing tag both stay."""
    return sub_delimited(text or "", _PLAIN_THINK_OPEN_RE, _PLAIN_THINK_CLOSE_RE)


def has_think_tag(text: str) -> bool:
    """Whether the text holds any opening or closing reasoning tag."""
    return next(iter_tags(text or "", _THINK_TAG_HEAD_RE), None) is not None


def strip_think(text: str, *, prose: bool = False, prompt_echo: bool = True) -> str:
    """Strip `<think>` blocks from model output.

    Args:
      prose: also strip untagged "reasoning prose" paragraphs. Risky on user
        content (false-positives on phrases like "Looking at the attached
        file…"); only enable for short LLM-only outputs and only when a
        `<think>` tag was actually present in the input — callers can use
        the `had_think` semantics by passing `prose=True` only when they
        know the input is LLM-only.
      prompt_echo: also strip Qwen "Thinking Process:" blocks and
        "The user asks:" / "We need to" leaked prompt echoes.

    Robust to:
      * closed `<think>...</think>` (any depth, plus `<thinking>`/`<thought>`)
      * dangling unclosed `<think>...` / `<thought>...`
      * stray opener/closer tags
      * `<think time="0.42">`-style attributes
      * Gemma 4 `<|channel>thought...<channel|>` wrappers
    """
    if not text:
        return ""
    # Gemma 4 thinking-capable models use channel control tokens rather than
    # XML tags when the runtime does not split reasoning into a separate field.
    # The thought channel can be empty in non-thinking mode; either way it is
    # not user-facing content. A response channel, when present, is only a
    # wrapper around the final answer.
    text = normalize_thinking_markup(text)
    text = _GEMMA_THOUGHT_OPEN_RE.sub("", text)
    # Normalize attributes so the closed/open regexes can catch them.
    out = sub_tags(text, _THINK_ATTR_CLOSE_HEAD_RE, lambda _head, _attrs: "</think>")
    # One pass takes out every block, nested ones included. More are needed only
    # when removing a block joins the halves of another tag around it, so a
    # small cap is plenty and keeps crafted output from asking for thousands.
    for _ in range(5):
        prev = out = sub_tags(out, _THINK_ATTR_HEAD_RE, lambda _head, _attrs: "<think>")
        out = sub_delimited(out, _THINK_OPEN_RE, _THINK_CLOSE_RE)
        if out == prev:
            break
    # Dangling opener with no closer: drop everything from it onwards.
    dangling = _THINK_OPEN_RE.search(out)
    if dangling:
        out = out[:dangling.start()]
    # Orphan tags that survive.
    out = sub_tags(out, _THINK_TAG_HEAD_RE, lambda _head, _attrs: "", eat_space=True)
    if prompt_echo:
        out = _QWEN_THINKING_RE.sub("", out)
        for _re in _PROMPT_ECHO_RES:
            out = _re.sub("", out)
    if prose:
        out = _strip_reasoning_prose(out)
    return out.strip()


# Back-compat alias for the deep-research code path. Keeps existing imports
# from `src.research_utils` working while delegating to the central impl.
def strip_thinking(text: str) -> str:
    return strip_think(text or "", prose=False, prompt_echo=True)
