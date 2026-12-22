"""API tokens reach only the mail routes their scope covers, as their owner."""
import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

import routes.email_helpers as eh
import routes.email_routes as er

READ, DRAFT, SEND = "email:read", "email:draft", "email:send"
TOKEN_ROUTES = {
    ("GET", "/list"): READ, ("GET", "/contacts"): READ, ("GET", "/search"): READ,
    ("GET", "/read/{uid}"): READ, ("GET", "/attachments/{uid}"): READ,
    ("GET", "/attachment/{uid}/{index}"): READ, ("GET", "/folders"): READ,
    ("GET", "/scheduled"): READ, ("GET", "/resolve-contact"): READ, ("POST", "/summarize"): READ,
    ("POST", "/ai-reply"): DRAFT, ("POST", "/draft"): DRAFT,
    ("POST", "/send"): SEND, ("POST", "/schedule"): SEND, ("DELETE", "/scheduled/{sid}"): SEND,
}


@pytest.fixture
def router(monkeypatch):
    monkeypatch.setenv("CERBERUS_INPROCESS_POLLERS", "0")
    monkeypatch.setenv("AUTH_ENABLED", "true")
    return er.setup_email_routes()


def _client(router, scopes, owner="alice"):
    app = FastAPI()

    @app.middleware("http")
    async def as_token(request: Request, call_next):
        request.state.current_user = "api"
        request.state.api_token = True
        request.state.api_token_scopes = scopes
        request.state.api_token_owner = owner
        return await call_next(request)

    app.include_router(router)
    return TestClient(app)


def _routes(router):
    for r in router.routes:
        for m in r.methods:
            yield m, r.path.removeprefix("/api/email"), r


def _dep(route):
    return next(d.call for d in route.dependant.dependencies)


def test_every_mail_route_is_closed_to_a_token_without_a_mail_scope(router):
    client = _client(router, ["chat"])
    for method, path, _ in _routes(router):
        url = "/api/email" + path.format(uid="1", index=0, token="t", sid="s", account_id="a")
        res = client.request(method, url, json={} if method in ("POST", "PUT") else None)
        # 422: the request died on its (missing) arguments before the handler ran.
        assert res.status_code in (403, 422), (method, path, res.status_code)
        assert _dep(_) in (eh.require_owner, eh.require_user, eh.require_email_read,
                           eh.require_email_draft, eh.require_email_send), path


def test_only_the_listed_routes_accept_tokens_at_all(router):
    want = {READ: eh.require_email_read, DRAFT: eh.require_email_draft, SEND: eh.require_email_send}
    for method, path, route in _routes(router):
        scope = TOKEN_ROUTES.get((method, path))
        expected = {want[scope]} if scope else {eh.require_owner, eh.require_user}
        assert _dep(route) in expected, (method, path)
    assert {(m, p) for m, p, _ in _routes(router)} >= set(TOKEN_ROUTES)


def _request(scopes, owner="alice", token=True, user="api"):
    from types import SimpleNamespace
    return SimpleNamespace(state=SimpleNamespace(
        current_user=user, api_token=token, api_token_scopes=scopes, api_token_owner=owner))


@pytest.mark.parametrize("dep,scopes,ok", [
    (eh.require_email_read, [READ], True), (eh.require_email_read, [SEND], True),
    (eh.require_email_draft, [READ], False), (eh.require_email_draft, [DRAFT], True),
    (eh.require_email_send, [READ, DRAFT], False), (eh.require_email_send, [SEND], True),
    (eh.require_email_read, [], False), (eh.require_email_read, None, False),
])
def test_scope_ladder(dep, scopes, ok):
    if ok:
        assert dep(_request(scopes), account_id=None) == "alice"
    else:
        with pytest.raises(HTTPException) as exc:
            dep(_request(scopes), account_id=None)
        assert exc.value.status_code == 403


def test_scope_is_checked_before_accounts_and_ownership_still_applies(monkeypatch):
    looked_up = []
    monkeypatch.setattr(eh, "_assert_owns_account", lambda a, o: looked_up.append((a, o)))
    with pytest.raises(HTTPException):
        eh.require_email_read(_request(["chat"]), account_id="acct")
    assert looked_up == []
    eh.require_email_read(_request([READ]), account_id="acct")
    assert looked_up == [("acct", "alice")]


def test_ownerless_token_is_refused_and_sessions_are_unchanged():
    with pytest.raises(HTTPException):
        eh.require_email_read(_request([READ], owner=None), account_id=None)
    session = _request(None, owner=None, token=False, user="bob")
    assert eh.require_email_send(session, account_id=None) == "bob"
    assert eh.require_user(session) == "bob"
    for dep in (eh.require_user, lambda r: eh.require_owner(r, account_id=None)):
        with pytest.raises(HTTPException):
            dep(_request([READ, DRAFT, SEND]))
