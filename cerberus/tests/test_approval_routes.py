"""/api/approvals: only the owner decides, once, and never through the agent."""

import json

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

import src.agent_approval as approvals
from core.middleware import INTERNAL_TOOL_HEADER
from routes.approval_routes import setup_approval_routes

MAIL = {"to": "x@y.test", "bcc": "z@y.test", "subject": "Hi", "body": "Hello there"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(approvals, "_notify_owner_of_pending_approval", lambda *a: None)
    monkeypatch.setattr(approvals, "_save_row", lambda entry: None)
    approvals._store.clear()
    app = FastAPI()

    @app.middleware("http")
    async def _login(request: Request, call_next):
        request.state.current_user = request.headers.get("x-test-user")
        return await call_next(request)

    app.include_router(setup_approval_routes())
    ran = []

    async def _exec(block, session_id=None, owner=None, **_):
        ran.append((block.tool_type, block.content, session_id, owner))
        if "FAIL" in block.content:
            return "x", {"error": "smtp said no", "exit_code": 1}
        return "x", {"output": "sent", "exit_code": 0}

    import src.agent_tools
    monkeypatch.setattr(src.agent_tools, "execute_tool_block", _exec)
    test_client = TestClient(app, headers={"x-test-user": "cody"})
    test_client.ran = ran
    yield test_client
    approvals._store.clear()


def hold(owner="cody", origin="chat", args=MAIL, session="s1"):
    return approvals.store_pending(
        agent_id="", thread_id=session, tool_name="mcp__email__send_email",
        tool_args={"content": json.dumps(args)}, preview="", owner=owner,
        origin=origin, reason="because")


def test_list_shows_the_whole_mail(client):
    rid = hold()
    hold(owner="someone")
    hold(session="s2")
    pending = client.get("/api/approvals?session_id=s1").json()["pending"]
    assert [p["request_id"] for p in pending] == [rid]
    assert pending[0]["body"] == "Hello there"
    assert ["bcc", "z@y.test"] in pending[0]["fields"]
    assert pending[0]["tool"] == "send_email"
    assert len(client.get("/api/approvals").json()["pending"]) == 2


def test_approve_runs_exactly_what_was_shown_once(client):
    rid = hold()
    assert client.patch(f"/api/approvals/{rid}").json()["ok"] is True
    assert client.ran == [("mcp__email__send_email", json.dumps(MAIL), "s1", "cody")]
    assert client.patch(f"/api/approvals/{rid}").status_code == 404
    assert len(client.ran) == 1


def test_reject_runs_nothing(client):
    rid = hold()
    assert client.delete(f"/api/approvals/{rid}").status_code == 200
    assert client.patch(f"/api/approvals/{rid}").status_code == 404
    assert client.ran == []


def test_failure_is_reported(client):
    rid = hold(args={**MAIL, "body": "FAIL"})
    data = client.patch(f"/api/approvals/{rid}").json()
    assert data["ok"] is False and "smtp said no" in data["error"]


@pytest.mark.parametrize("result", [
    {"stdout": "Error: No SMTP-capable email account configured", "stderr": "", "exit_code": 0},
    {"output": 'Failed to send', "exit_code": 0},
    {"output": '{"success": false}', "exit_code": 0},
    {"output": "", "exit_code": 2},
])
def test_an_error_reported_as_plain_text_is_not_called_done(result):
    assert approvals.failure_text(result)
    assert not approvals.failure_text({"stdout": "Email sent to a@b.test", "exit_code": 0})


def test_nothing_runs_when_the_decision_cannot_be_saved(client, monkeypatch):
    rid = hold()
    approvals._store[rid]["saved"] = True
    monkeypatch.setattr(approvals, "_delete_rows", lambda ids: False)
    assert client.patch(f"/api/approvals/{rid}").status_code == 503
    assert client.ran == [] and approvals.get_pending(rid)["status"] == "pending"


@pytest.mark.parametrize("method", ["patch", "delete"])
def test_another_user_cannot_decide(client, method):
    rid = hold()
    res = getattr(client, method)(f"/api/approvals/{rid}", headers={"x-test-user": "eve"})
    assert res.status_code == 404
    assert approvals.get_pending(rid)["status"] == "pending"


@pytest.mark.parametrize("method", ["patch", "delete"])
def test_the_agent_cannot_decide_through_its_own_api_tool(client, method):
    rid = hold()
    res = getattr(client, method)(f"/api/approvals/{rid}", headers={INTERNAL_TOOL_HEADER: "tok"})
    assert res.status_code == 403
    assert client.ran == []


def test_signed_out_is_refused(client):
    rid = hold()
    assert client.patch(f"/api/approvals/{rid}", headers={"x-test-user": ""}).status_code == 401


def test_gateway_and_agent_entries_keep_their_own_checks(client):
    for origin in ("gateway", "agent"):
        rid = hold(origin=origin)
        assert client.patch(f"/api/approvals/{rid}").status_code == 403
    assert client.get("/api/approvals").json()["pending"] == []


def test_every_approve_route_refuses_the_agent():
    """A new approve endpoint must not forget the loopback check."""
    import inspect
    from routes import approval_routes, cerberus_agent_thread_routes as threads
    for router in (threads.setup_agent_thread_routes(), threads.setup_gateway_approval_routes()):
        for route in router.routes:
            if "approve" in route.path:
                assert "reject_agent_loopback(request)" in inspect.getsource(route.endpoint), route.path
    assert "reject_agent_loopback(request)" in inspect.getsource(approval_routes)


def test_app_api_blocks_the_approval_paths():
    from src.tool_implementations import _APP_API_BLOCKLIST_PREFIXES as blocked
    for path in ("/api/approvals/1", "/api/gateway/approve/1"):
        assert path.startswith(tuple(blocked))


def test_scheduled_approvals_outlive_the_default(monkeypatch):
    monkeypatch.setattr(approvals, "_TTL_SECONDS", 0.0)
    monkeypatch.setattr(approvals, "_notify_owner_of_pending_approval", lambda *a: None)
    rid = approvals.store_pending(
        agent_id="", thread_id="", tool_name="x", tool_args={}, preview="", ttl=60.0)
    assert approvals.get_pending(rid)
    approvals._store.clear()
