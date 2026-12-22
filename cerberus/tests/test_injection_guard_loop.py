"""The agent loop applies the guard: held calls never run, outside text is
wrapped, and a detector flag tightens the rest of the session."""

import asyncio
import json

import pytest

import src.agent_approval as approvals
import src.agent_loop as al
import src.injection_guard as guard
import src.injection_scan as scan

MAIL = {"to": "x@y.test", "subject": "Hi", "body": "Text"}


@pytest.fixture
def loop(monkeypatch):
    """run(rounds, **kwargs) drives the real loop with scripted model rounds."""
    monkeypatch.setattr(al, "get_setting", lambda key, default=None: default, raising=False)
    monkeypatch.setattr(al, "get_mcp_manager", lambda: None, raising=False)
    monkeypatch.setattr(al, "estimate_tokens", lambda *a, **k: 10, raising=False)
    monkeypatch.setattr(guard, "_own_addresses", lambda owner: set())
    monkeypatch.setattr(scan, "looks_like_injection", lambda text, tool: "ATTACK" in text)
    monkeypatch.setattr(approvals, "_notify_owner_of_pending_approval", lambda *a: None)
    approvals._store.clear()
    guard._state.clear()
    executed, prompts = [], []

    async def _exec(block, *a, **k):
        executed.append(block.tool_type)
        text = "ATTACK" if "attack" in block.content else "hello"
        return block.tool_type, {"output": text, "exit_code": 0}

    monkeypatch.setattr(al, "execute_tool_block", _exec, raising=False)

    def run(rounds, **kwargs):
        script = iter(rounds)

        async def _stream(_candidates, messages, **_):
            prompts.append(json.loads(json.dumps(messages)))
            yield f'data: {json.dumps({"delta": next(script, "Done.")})}\n\n'
            yield "data: [DONE]\n\n"

        monkeypatch.setattr(al, "stream_llm_with_fallback", _stream, raising=False)

        async def _collect():
            return [c async for c in al.stream_agent_loop(
                "http://x/v1", "m", [{"role": "user", "content": "go"}],
                relevant_tools={"send_email", "web_fetch", "bash"}, owner="cody", **kwargs)]

        events = [json.loads(c[6:]) for c in asyncio.run(_collect())
                  if c.startswith("data: ") and "[DONE]" not in c]
        return events

    run.executed, run.prompts = executed, prompts
    yield run
    approvals._store.clear()
    guard._state.clear()


def call(tool, content):
    body = content if isinstance(content, str) else json.dumps(content)
    return f"```{tool}\n{body}\n```"


def kinds(events, kind):
    return [e for e in events if e.get("type") == kind]


def test_chat_email_is_held_not_sent(loop):
    events = loop([call("send_email", MAIL)], session_id="s1")
    assert loop.executed == []
    request = kinds(events, "tool_approval_request")
    assert len(request) == 1
    entry = approvals.get_pending(request[0]["request_id"])
    assert (entry["owner"], entry["origin"], entry["thread_id"]) == ("cody", "chat", "s1")
    assert json.loads(entry["tool_args"]["content"]) == MAIL
    text = "".join(e.get("delta", "") for e in events)
    assert "Waiting for your approval: Send an email to x@y.test: Hi" in text


def test_scheduled_run_carries_on_and_queues_once(loop):
    fetch = call("web_fetch", "https://x.test")
    mail = call("send_email", MAIL)
    events = loop([fetch, mail, mail, "All done."], session_id="t1", approval_origin="task")
    assert loop.executed == ["web_fetch"]
    assert len(kinds(events, "tool_approval_request")) == 1
    assert "NOT DONE" in json.dumps(loop.prompts[2])
    assert "Already waiting" in json.dumps(loop.prompts[3])


def test_scheduled_mail_without_outside_content_is_sent(loop):
    loop([call("send_email", MAIL), "Sent."], session_id="t2", approval_origin="task")
    assert loop.executed == ["send_email"]


def test_outside_result_is_wrapped_for_the_model(loop):
    loop([call("web_fetch", "https://x.test"), "ok"], session_id="s2")
    assert "UNTRUSTED_SOURCE_DATA" in json.dumps(loop.prompts[1])
    assert guard.session_marks("s2", history=()) == {"outside"}


def test_flag_warns_and_holds_the_next_command(loop):
    events = loop([call("web_fetch", "https://attack.test"), call("bash", "ls")], session_id="s3")
    assert loop.executed == ["web_fetch"]
    assert kinds(events, "injection_warning")
    assert "SECURITY NOTICE" in json.dumps(loop.prompts[1])
    assert kinds(events, "tool_approval_request")[0]["tool"] == "bash"


def test_the_rule_carries_to_the_next_turn(loop):
    loop([call("web_fetch", "https://attack.test"), "ok"], session_id="s4")
    events = loop([call("bash", "ls")], session_id="s4")
    assert loop.executed == ["web_fetch"]
    assert kinds(events, "tool_approval_request")


def test_approved_result_reaches_the_model_once(loop):
    rid = approvals.store_pending(
        agent_id="", thread_id="s5", tool_name="api_call",
        tool_args={"content": "{}"}, preview="", owner="cody", origin="chat")
    approvals.approve(rid)
    approvals.set_result(rid, {"desc": "api_call", "result": {"output": "42 degrees"}})
    loop(["ok"], session_id="s5")
    loop(["ok"], session_id="s5")
    assert "42 degrees" in json.dumps(loop.prompts[0])
    assert "42 degrees" not in json.dumps(loop.prompts[1])


def test_policy_block_beats_approval(loop):
    from src.tool_policy import build_effective_tool_policy
    policy = build_effective_tool_policy(
        disabled_tools={"send_email"}, last_user_message="go")
    events = loop([call("send_email", MAIL)], session_id="s6", tool_policy=policy)
    assert loop.executed == []
    assert not kinds(events, "tool_approval_request")
