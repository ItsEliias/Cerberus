"""Text from models, chats, mail and documents must not stall the parsers.

Every input here made its parser quadratic (or worse) before, blocking the
event loop for seconds. The exact results on ordinary text are pinned below.
"""
import asyncio
import time

import pytest

import routes.skills_routes as skills_routes
import src.llm_core as llm_core
from routes.calendar_routes import _parse_dt, parse_due_for_user
from routes.chat_helpers import _normalize_thinking
from routes.document_helpers import _derive_title
from services.memory.skill_format import parse_body
from services.search.query import _split_multi_part
from src.agent_loop import _assistant_requested_followup, _is_explicit_continuation
from src.agent_tools.document_tools import (
    _first_element, _sniff_doc_language, parse_edit_blocks, parse_suggest_blocks,
)
from src.cerberus_project_index_v2 import _parse_llm_json
from src.chat_helpers import extract_urls
from src.deep_research import DeepResearcher
from src.integrations import _strip_html_tags
from src.pdf_form_doc import parse_markdown_annotations, parse_markdown_to_values
from src.task_scheduler import TaskScheduler
from src.teacher_escalation import _extract_skill_json
from src.visual_report import _extract_headings

LIMIT_SECONDS = 1.5
researcher = DeepResearcher.__new__(DeepResearcher)


def _reply(monkeypatch, text):
    async def fake(*args, **kwargs):
        return text
    monkeypatch.setattr(skills_routes, "llm_call_async", fake, raising=False)
    monkeypatch.setattr(llm_core, "llm_call_async", fake)


def _judge():
    return asyncio.run(skills_routes._eval_skill_run("skill", "task", "log", "u", "m", None))


def _improve():
    return asyncio.run(skills_routes._improve_skill_md("skill", {"verdict": "fail"}, "log", "u", "m", None))


def _followup(text):
    return _assistant_requested_followup([
        {"role": "assistant", "content": text}, {"role": "user", "content": "yes"}])


def _quiet(parse):
    def run(text):
        try:
            parse(text)
        except ValueError:
            pass  # "not a date" is a fine answer, as long as it comes quickly
    return run


HOSTILE = [
    ("code sniffing", _sniff_doc_language, " import " + "\n" * 20000 + "x"),
    ("css sniffing", _sniff_doc_language, "#-aa{" + ":x" * 20000),
    ("edit blocks", parse_edit_blocks, "<<<FIND>>>\nx\n<<<REPLACE>>>\nx" * 3000),
    ("suggest blocks", parse_suggest_blocks, "<<<FIND>>>\nx\n<<<SUGGEST>>>\nx\n<<<REASON>>" * 3000),
    ("document tags", lambda s: _first_element(s, "title"), "<title>" + " \n" * 2000 + "</titl" + " \n" * 2000),
    ("url punctuation", extract_urls, "http://a" + "!" * 40000 + "x"),
    ("url parentheses", extract_urls, "http://a" + ")" * 40000),
    ("quotes", _normalize_thinking, "Thinking: " + "\u201caaaaaaaaaaa" * 4000),
    ("skill heading", parse_body, "##" + " " * 20000 + "x" + " " * 20000 + "x"),
    ("event time", _quiet(_parse_dt), "1" + " " * 20000 + "x"),
    ("note due time", _quiet(parse_due_for_user), "a" + " " * 20000 + "x"),
    ("research object", researcher._parse_json_object, "{" * 40000),
    ("project index", _parse_llm_json, "{" * 40000),
    ("search query", _split_multi_part, "a" + " " * 20000 + "b"),
    ("teacher skill", _extract_skill_json, "```\n{" * 12000),
    ("html tags", _strip_html_tags, "<" * 60000),
    ("document title", _derive_title, "<h1" * 40000),
    ("pdf field", parse_markdown_to_values, "- " + " " * 1500 + "x" + " " * 1500 + "x"),
    ("pdf choice", parse_markdown_to_values, "- " + "**[" * 7000 + "<!-- field=a type=choice -->"),
    ("pdf annotation", parse_markdown_annotations, "- " + " " * 1500 + "x" + " " * 1500 + "x"),
    ("mail subject", TaskScheduler._format_email_output, "[1] a" + " " * 20000 + "x"),
    ("chat reply", _is_explicit_continuation, "yes" + " " * 20000 + "x"),
    ("report heading", _extract_headings, "## " + "[" * 20000),
]


@pytest.mark.parametrize("parse, text", [h[1:] for h in HOSTILE], ids=[h[0] for h in HOSTILE])
def test_hostile_text_is_parsed_quickly(parse, text):
    start = time.perf_counter()
    parse(text)
    assert time.perf_counter() - start < LIMIT_SECONDS


@pytest.mark.parametrize("run, reply", [
    (_judge, "{" * 20000), (_judge, "<think>" * 12000), (_judge, "verdict" + " " * 20000 + "x"),
    (_improve, "---\n" * 20000), (_improve, "<think>" * 12000),
])
def test_hostile_skill_review_replies_are_parsed_quickly(monkeypatch, run, reply):
    _reply(monkeypatch, reply)
    start = time.perf_counter()
    run()
    assert time.perf_counter() - start < LIMIT_SECONDS


@pytest.mark.parametrize("text, language", [
    ("  import os\n", "python"), ("text\n\n  def run():", "python"), ("const x = 1", "javascript"),
    ("SELECT a FROM b", "sql"), (".box { color: red; }", "css"),
    ("a { b: c; d: e }", "css"), ("I import goods from Spain", "markdown"),
])
def test_language_sniffing_is_unchanged(text, language):
    assert _sniff_doc_language(text) == language


def test_edit_and_suggest_blocks_are_unchanged():
    assert parse_edit_blocks(
        "<<<FIND>>>\na\nb\n<<<REPLACE>>>\n\n<<<END>>>\n<<<FIND>>>\nc\n<<<REPLACE>>>\nd\n<<<END>>>"
    ) == [{"find": "a\nb", "replace": ""}, {"find": "c", "replace": "d"}]
    assert parse_suggest_blocks(
        "<<<FIND>>>\na\n<<<SUGGEST>>>\nb\n<<<REASON>>>\nshorter \n<<<END>>>"
    ) == [{"id": "sugg-1", "find": "a", "replace": "b", "reason": "shorter"}]
    assert _first_element("<Title>\n My doc </TITLE><content>x</content>", "title") == "My doc"
    assert _first_element("<title>open", "title") is None


@pytest.mark.parametrize("text, urls", [
    ("see https://e.org/a_(b).", ["https://e.org/a_(b)"]),
    ("(see https://e.org/a).", ["https://e.org/a"]),
    ("https://e.org/a).,)!", ["https://e.org/a"]),
])
def test_url_trimming_is_unchanged(text, urls):
    assert extract_urls(text) == urls


@pytest.mark.parametrize("text, saved", [
    ("The user said hi.\n<think>Hey!</think>", "<think>The user said hi.</think>\nHey!"),
    ("Hello\n<think>Hey!", "Hello\n<think>Hey!"),
    ('Thinking: short\n\n* "a quoted final reply"', '<think>short\n\n* "a quoted final reply"</think>\n\na quoted final reply'),
])
def test_inline_reasoning_is_still_wrapped(text, saved):
    assert _normalize_thinking(text) == saved


@pytest.mark.parametrize("text, hour, minute", [
    ("tomorrow  at 3 p . m", 15, 0), ("today 9:30am", 9, 30), ("next monday 14:05", 14, 5), ("7 pm", 19, 0),
])
def test_event_times_are_unchanged(text, hour, minute):
    parsed = _parse_dt(text)
    assert (parsed.hour, parsed.minute) == (hour, minute)


def test_json_replies_are_unchanged(monkeypatch):
    assert researcher._parse_json_array('Example: ["x"]\n```json\n["a", "b"]\n```') == ["a", "b"]
    assert researcher._parse_json_object('```json\n{"a": {"b": 1}}\n```') == {"a": {"b": 1}}
    assert _parse_llm_json('Sure: {"a": {"b": 1}} done') == {"a": {"b": 1}}
    assert _extract_skill_json('x\n```json\n{"a": {"b": 1}}\n```') == {"a": {"b": 1}}
    _reply(monkeypatch, '<think>{"verdict": "fail"}</think>{"verdict": "pass", "confidence": 1}')
    assert _judge()["verdict"] == "pass"
    _reply(monkeypatch, "My verdict: 'needs_work'")
    assert _judge()["verdict"] == "needs_work"
    _reply(monkeypatch, "Old:\n---\nname: a\n---\nNew:\n---\nname: b\ndescription: c\n---\nBody\n")
    assert _improve() == "---\nname: b\ndescription: c\n---\nBody"


def test_other_small_parsers_are_unchanged():
    assert _split_multi_part("cats and dogs or  birds; fish") == ["cats", "dogs", "birds", "fish"]
    assert _strip_html_tags("<p>a <> b</p>\n<br/>c") == "a <> b c"
    assert _derive_title('<h2 class="x">Plan</h2>') == "Plan"
    assert _derive_title("<h1><b>no</b></h1><h2>Yes</h2>") == "Yes"
    assert parse_body("## When to Use  \nnow\n## Procedure\n1. go")["procedure"] == ["go"]
    assert _is_explicit_continuation("Go ahead !!") and not _is_explicit_continuation("yes but")
    assert _followup("What should go on the todo?") and _followup("what kind of list?")
    assert not _followup("what is that?") and not _followup("what now?\nlist")
    assert [h["text"] for h in _extract_headings("## [A](u) `b`\n### C")] == ["A b", "C"]
    assert TaskScheduler._format_email_output("[12] Re: Lunch From: Bob | Mon") == "- Bob \u2014 Re: Lunch"


def test_pdf_markers_are_unchanged():
    assert parse_markdown_to_values("\n".join([
        "- **Email *:** a:** b <!-- field=mail type=text -->",
        "- **Size** [S, M]: M <!-- field=size type=choice -->",
        "- **No value** [S, M] <!-- field=none type=choice -->",
        "- [x] **Agree** <!-- field=ok%20now type=checkbox -->",
        "- **Gone:** _(empty)_ <!-- field=gone type=text -->",
    ])) == {"mail": "a:** b", "size": "M", "none": "", "ok now": True, "gone": ""}
    notes = parse_markdown_annotations(
        "- two words <!-- annotation id=n1 page=2 x=1.5 y=2 w=30 h=4 kind=text lh=1.2 -->\n"
        "-  <!-- annotation id=n2 page=1 x=1 y=2 w=3 h=4 -->\n")
    assert [(n["id"], n["value"]) for n in notes] == [("n1", "two words"), ("n2", "")]
