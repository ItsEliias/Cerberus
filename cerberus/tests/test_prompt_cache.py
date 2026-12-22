"""The start of a chat has to stay byte for byte the same between requests, or
the provider reads (and bills) the whole conversation again."""

import copy
import json

import pytest

from src import llm_core, prompt_cache
from src.context_compactor import trim_for_context

SHORT = {"type": "ephemeral"}
LONG = {"type": "ephemeral", "ttl": "1h"}
TOOLS = [{"type": "function", "function": {"name": n, "description": n, "parameters": {}}} for n in ("a", "b")]


@pytest.fixture
def clock(monkeypatch):
    now = {"t": 10_000.0}
    monkeypatch.setattr(prompt_cache.time, "monotonic", lambda: now["t"])
    monkeypatch.setattr(prompt_cache, "_chats", type(prompt_cache._chats)())
    return now


def _chat(turns, newest="next"):
    out = [{"role": "system", "content": "sys"}]
    for i in range(turns):
        out += [{"role": "user", "content": f"q{i}"}, {"role": "assistant", "content": f"a{i}"}]
    return out + [{"role": "user", "content": newest}]


def _payload(messages, tools=None, session_id=None):
    return llm_core._build_anthropic_payload(
        "claude", messages, 0.0, 1000, stream=True, tools=tools, session_id=session_id)


def _marks(payload):
    blocks = [b for m in payload["messages"] if isinstance(m["content"], list) for b in m["content"]]
    return [b["cache_control"] for b in payload["system"] + payload.get("tools", []) + blocks if "cache_control" in b]


# ── tools ────────────────────────────────────────────────────────────

def test_tools_a_chat_was_offered_stay_offered(clock):
    keep = prompt_cache.keep_tools
    assert keep("s", {"notes"}, False) == ({"notes"}, False)
    assert keep("s", {"web"}, True) == ({"notes", "web"}, True)
    # The same request later gets the same set, so the cache still matches.
    assert keep("s", {"notes"}, False) == ({"notes", "web"}, True)


def test_chats_do_not_share_tools(clock):
    prompt_cache.keep_tools("mine", {"bash"}, True)
    assert prompt_cache.keep_tools("theirs", {"notes"}, False) == ({"notes"}, False)


def test_no_session_keeps_nothing(clock):
    assert prompt_cache.keep_tools(None, {"a"}, False) == ({"a"}, False)
    assert prompt_cache.keep_tools(None, {"b"}, False) == ({"b"}, False)


def test_tools_start_again_when_too_many_for_the_model(clock):
    first = {f"t{i}" for i in range(7)}
    prompt_cache.keep_tools("s", first, True, context_length=8192)
    assert prompt_cache.keep_tools("s", {"x", "y"}, False, context_length=8192) == ({"x", "y"}, False)
    # The same tools fit a model with more room.
    prompt_cache.keep_tools("big", first, False, context_length=200_000)
    assert prompt_cache.keep_tools("big", {"x", "y"}, False, context_length=200_000)[0] == first | {"x", "y"}


def test_tools_start_again_after_an_idle_hour(clock):
    prompt_cache.keep_tools("s", {"notes"}, False)
    clock["t"] += 3601
    assert prompt_cache.keep_tools("s", {"web"}, False)[0] == {"web"}


def test_returned_set_is_the_callers_to_change(clock):
    prompt_cache.keep_tools("s", {"notes"}, False)[0].add("edit_document")
    assert prompt_cache.keep_tools("s", {"notes"}, False)[0] == {"notes"}


def test_old_chats_are_forgotten(clock, monkeypatch):
    monkeypatch.setattr(prompt_cache, "_MAX_CHATS", 2)
    for sid in ("one", "two", "three"):
        prompt_cache.keep_tools(sid, {sid}, False)
    assert list(prompt_cache._chats) == ["two", "three"]


# ── five minutes or an hour ──────────────────────────────────────────

def test_a_chat_that_pauses_moves_to_the_one_hour_cache(clock):
    assert prompt_cache.cache_control("s") == SHORT
    clock["t"] += 200
    assert prompt_cache.cache_control("s") == SHORT
    clock["t"] += 600
    assert prompt_cache.cache_control("s") == LONG
    clock["t"] += 5
    assert prompt_cache.cache_control("s") == LONG, "going back would write everything again"
    assert prompt_cache.cache_control("other") == SHORT


def test_a_day_old_chat_does_not_pay_for_an_hour(clock):
    prompt_cache.cache_control("s")
    clock["t"] += 86_400
    assert prompt_cache.cache_control("s") == SHORT


# ── marks for Claude ─────────────────────────────────────────────────

def test_conversation_is_marked_and_never_more_than_four_times(clock):
    p = _payload(_chat(6), tools=TOOLS)
    marked = [i for i, m in enumerate(p["messages"]) if isinstance(m["content"], list)]
    assert marked == [11, 12], "the last reply before the newest message, and the newest message"
    assert _marks(p) == [SHORT] * 4


def test_next_turn_repeats_what_the_last_one_stored(clock):
    """Everything up to the marked reply is the same in the following request."""
    def plain(p):
        return [[b["text"] for b in m["content"]] if isinstance(m["content"], list) else [m["content"]]
                for m in p["messages"]]
    first, second = _payload(_chat(3, "q3 at 10:01"), TOOLS), _payload(_chat(4), TOOLS)
    assert plain(first)[:6] == plain(second)[:6]
    assert first["messages"][5]["content"][-1]["cache_control"] == SHORT


def test_every_mark_in_a_request_lasts_equally_long(clock):
    _payload(_chat(2), TOOLS, "s")
    clock["t"] += 900
    p = _payload(_chat(3), TOOLS, "s")
    assert _marks(p) == [LONG] * 4
    assert prompt_cache.is_one_hour(p)


def test_one_off_requests_are_not_marked(clock):
    p = _payload([{"role": "system", "content": "sys"}, {"role": "user", "content": "title this"}])
    assert _marks(p) == []


def test_tool_results_are_marked_in_a_running_turn(clock):
    messages = _chat(1) + [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "function": {"name": "a", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "result"},
    ]
    p = _payload(messages, TOOLS)
    assert p["messages"][-1]["content"][-1]["type"] == "tool_result"
    assert p["messages"][-1]["content"][-1]["cache_control"] == SHORT
    assert len(_marks(p)) == 4


@pytest.mark.parametrize("content", ["", "  ", [], [{"type": "text", "text": ""}]])
def test_empty_text_is_never_marked(content):
    message = {"role": "assistant", "content": content}
    assert prompt_cache.mark_message(message, SHORT) is message


def test_marking_leaves_the_callers_messages_alone(clock):
    messages = _chat(3)
    messages[-1]["content"] = [{"type": "text", "text": "hello"}]
    before = copy.deepcopy(messages)
    _payload(messages, TOOLS)
    payload = {"model": "anthropic/claude", "messages": messages, "tools": TOOLS}
    prompt_cache.mark_openrouter(payload, None)
    assert messages == before


# ── OpenRouter ───────────────────────────────────────────────────────

def test_openrouter_marks_claude_only(clock):
    messages = _chat(2)
    claude = {"model": "anthropic/claude", "messages": messages}
    prompt_cache.mark_openrouter(claude, "s")
    assert [i for i, m in enumerate(claude["messages"]) if isinstance(m["content"], list)] == [0, 4, 5]
    other = {"model": "openai/gpt", "messages": messages}
    prompt_cache.mark_openrouter(other, "s")
    assert other["messages"] is messages


def test_openrouter_leaves_one_off_requests_alone(clock):
    payload = {"model": "anthropic/claude", "messages": _chat(0)}
    prompt_cache.mark_openrouter(payload, None)
    assert "cache_control" not in json.dumps(payload)


# ── what it cost ─────────────────────────────────────────────────────

def test_usage_counts_stored_tokens_at_their_own_price():
    usage = {"input_tokens": 100, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 200}
    assert prompt_cache.anthropic_usage(usage, False) == {
        "input_tokens": 1300, "cached_tokens": 1000, "cost_input_tokens": 100 + 100 + 250}
    assert prompt_cache.anthropic_usage(usage, True)["cost_input_tokens"] == 100 + 100 + 400


def test_usage_without_a_cache_is_unchanged():
    assert prompt_cache.anthropic_usage({"input_tokens": 7}, False) == {"input_tokens": 7}
    assert prompt_cache.anthropic_usage({"cache_read_input_tokens": None}, False) == {"input_tokens": 0}


# ── long chats that no longer fit ────────────────────────────────────

def test_a_full_chat_keeps_its_start_for_several_turns():
    starts = []
    for turns in range(20, 32):
        messages = _chat(0)[:1]
        for i in range(turns):
            messages += [{"role": "user", "content": f"q{i} " + "x" * 400},
                         {"role": "assistant", "content": f"a{i} " + "y" * 400}]
        kept = trim_for_context(messages + [{"role": "user", "content": "next"}], 4096)
        starts.append(next(m["content"].split()[0] for m in kept if m["role"] != "system"))
    changes = sum(a != b for a, b in zip(starts, starts[1:]))
    assert starts[0] != "q0", "the chat has to be too long for this to test anything"
    assert changes <= 3, starts
