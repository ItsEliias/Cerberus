"""Tool-call and <think> parsing must stay linear on hostile model output.

Model output can be steered by any page, mail or file the model reads. These
inputs took from several seconds to minutes, with the event loop blocked, while
one pattern spanned a whole block. Each also has a stray closing tag variant,
because "is there a closer at all?" is not a sufficient guard.
"""
import random
import re
import time

import pytest

from src.agent_tools import parse_tool_blocks, strip_tool_blocks
from src.text_helpers import (
    has_think_tag, normalize_thinking_markup, strip_closed_think, strip_think,
)
from src.text_scanning import (
    drop_tags, fenced_body, iter_delimited, iter_sections, iter_tags, iter_word_tags,
    outer_span, sub_delimited,
)

LIMIT_SECONDS = 1.5

HOSTILE = {
    "think openers": "<think>" * 20000,
    "think without >": "</think>" + "<think x" * 20000,
    "thought without >": "<thought " * 20000,
    "gemma channel": "<channel|>" + "<|channel>thought\n<|channel>response " * 8000,
    "split think tags": "<th" * 4000 + "<think>x</think>" + "ink>y</think>" * 4000,
    "fence and newlines": "```bash" + "\n" * 30000,
    "[TOOL_CALL]": "[TOOL_CALL]{" * 15000,
    "[TOOL_CALL] after a closer": "}[/TOOL_CALL]" + "[TOOL_CALL]{" * 15000,
    "<tool_call>": "<tool_call>" * 15000,
    "<tool_call> and spaces": "<tool_call>" + " " * 30000,
    "<invoke>": '<invoke name="bash">' * 12000,
    "<parameter>": '<invoke name="bash">' + '<parameter name="a">' * 12000 + "</invoke>",
    "<tool_code>": "<tool_code>{" * 15000,
    "tool_code args and spaces": '<tool_code>{tool => "bash", args => x' + " " * 3000 + "y}</tool_code>",
    "tool_code with many tags": '<tool_code>{tool => "bash", args => '
    + "".join(f"<t{i}>" for i in range(15000)) + "}</tool_code>",
    "args braces": '[TOOL_CALL]{tool: "bash", ' + "args:{" * 20000 + "}[/TOOL_CALL]",
}


@pytest.mark.parametrize("name", HOSTILE)
def test_hostile_output_is_parsed_quickly(name):
    text = HOSTILE[name]
    start = time.perf_counter()
    for parse in (parse_tool_blocks, strip_tool_blocks, strip_think, normalize_thinking_markup, has_think_tag):
        parse(text)
    assert time.perf_counter() - start < LIMIT_SECONDS


@pytest.mark.parametrize("text, tool, content", [
    ("```bash\nls -la\n```", "bash", "ls -la"),
    ('[TOOL_CALL]{tool => "bash", args => {--command "ls"}}[/TOOL_CALL]', "bash", "ls"),
    ('<tool_call><invoke name="bash"><parameter name="command">ls</parameter></invoke></tool_call>', "bash", "ls"),
    ('<invoke name="bash"><parameter name="command">ls</parameter></invoke>', "bash", "ls"),
    ("<tool_code>{tool => 'bash', args => '<command>ls</command>'}</tool_code>", "bash", "ls"),
])
def test_every_tool_format_still_parses_and_strips(text, tool, content):
    blocks = parse_tool_blocks(f"before\n{text}\nafter")
    assert [(b.tool_type, b.content) for b in blocks] == [(tool, content)]
    left = strip_tool_blocks(f"before\n{text}\nafter")
    assert "before" in left and "after" in left and "ls" not in left


@pytest.mark.parametrize("text, answer", [
    ("<think>a</think>b", "b"),
    ("<THINKING time='1'>a</THINKING>\n\nb", "b"),
    ("<think>a<think>b</think>c</think>d", "cd"),
    ("x <think>never closed", "x"),
    ("<|channel>thought\nplan<channel|>answer", "answer"),
    ("no tags < here >", "no tags < here >"),
])
def test_think_blocks_are_still_stripped(text, answer):
    assert strip_think(text, prompt_echo=False).strip() == answer


def _samples(tokens, count=4000):
    rng = random.Random(7)
    for _ in range(count):
        yield "".join(rng.choice(tokens) for _ in range(rng.randint(0, 10)))


def test_scanners_agree_with_the_patterns_they_replace():
    open_re, close_re = re.compile(r"<a>\s*"), re.compile(r"</a>")
    for text in _samples(["<a>", "</a>", " ", "\n", "x", "<", ">", "<b>", "</b>"]):
        pairs = [text[o.end():c.start()] for o, c in iter_delimited(text, open_re, close_re)]
        assert pairs == re.findall(r"<a>\s*([\s\S]*?)</a>", text)
        assert sub_delimited(text, open_re, close_re) == re.sub(r"<a>\s*[\s\S]*?</a>", "", text)
        assert drop_tags(text) == re.sub(r"<[^>]+>", "", text)
        assert list(iter_word_tags(text)) == re.findall(r"<(\w+)>([\s\S]*?)</\1>", text)
        assert ([(h.start(), end) for h, end in iter_tags(text, re.compile("<a"))]
                == [m.span() for m in re.finditer("<a[^>]*>", text)])


def test_json_helpers_agree_with_the_patterns_they_replace():
    for text in _samples(["```", "```json", "\n", "{", "}", "x", " "]):
        fence = re.search(r"```(?:json)?\s*\n?([\s\S]*?)```", text)
        assert fenced_body(text) == (fence.group(1).strip() if fence else None)
        span = re.search(r"\{[\s\S]*\}", text)
        assert outer_span(text, "{", "}") == (span.group() if span else None)


def test_sections_agree_with_the_pattern_they_replace():
    for text in _samples(["<F>\n", "\n<R>\n", "\n<E>", "\n", "x", "<F>", "<R>"]):
        assert (list(iter_sections(text, ("<F>\n", "\n<R>\n", "\n<E>")))
                == re.findall(r"<F>\n(.*?)\n<R>\n(.*?)\n<E>", text, re.DOTALL))


def test_strip_closed_think_keeps_open_and_stray_tags():
    for text in _samples(["<think>", "</think>", "<Thinking>", "</THINKING>", "x", "\n"]):
        assert strip_closed_think(text) == re.sub(
            r"<think(?:ing)?>[\s\S]*?</think(?:ing)?>", "", text, flags=re.I)
