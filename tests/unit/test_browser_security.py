"""BrowserSecurity: every deny branch, header hygiene and the single replayed body."""

import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from panestria.api import security
from panestria.api.auth import GoalApi
from panestria.api.limits import MAX_BODY_BYTES, MAX_HEADER_LINE_BYTES
from panestria.api.phone import PhoneBoundary
from panestria.api.security import BrowserSecurity

HOST = "127.0.0.1:8765"
ORIGIN = "http://127.0.0.1:8765"


def _run(
    *,
    method="GET",
    path="/v1/health",
    headers=None,
    query=b"",
    chunks=(b"",),
    scope_type="http",
    client="10.0.0.1",
    middleware=None,
    app=None,
):
    seen, server = {}, app

    async def answer(scope, receive, send):
        message = await receive()
        seen["body"] = message["body"]
        seen["again"] = await receive()
        await send({"type": "http.response.start", "status": 200, "headers": [(b"x-frame-options", b"SAMEORIGIN")]})
        await send({"type": "http.response.body", "body": b"{}"})

    subject = middleware or BrowserSecurity(answer, SimpleNamespace(host=HOST, origin=ORIGIN))
    pending = [
        {"type": "http.request", "body": chunk, "more_body": i < len(chunks) - 1} for i, chunk in enumerate(chunks)
    ]
    pending.append({"type": "http.disconnect"})
    sent = []

    async def receive():
        return pending.pop(0)

    async def send(message):
        sent.append(message)

    scope = {
        "type": scope_type,
        "scheme": "https",
        "method": method,
        "path": path,
        "query_string": query,
        "client": (client, 5000),
        "headers": [(b"host", HOST.encode())] if headers is None else headers,
        "app": server,
    }
    asyncio.run(subject(scope, receive, send))
    start = next((m for m in sent if m["type"] == "http.response.start"), None)
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start, body, seen, sent


def _code(body):
    return json.loads(body)["code"] if body else None


def test_allowed_request_replays_the_body_once_and_overrides_framing_headers():
    start, _, seen, _ = _run(
        method="POST",
        headers=[(b"host", HOST.encode()), (b"content-type", b"application/json")],
        chunks=(b'{"a"', b":1}"),
    )
    assert start["status"] == 200
    assert seen["body"] == b'{"a":1}' and seen["again"] == {"type": "http.disconnect"}
    headers = dict(start["headers"])
    assert headers[b"x-frame-options"] == b"DENY" and headers[b"cache-control"] == b"no-store"
    assert [name for name, _ in start["headers"]].count(b"x-frame-options") == 1


@pytest.mark.parametrize(
    ("kwargs", "status", "code"),
    [
        ({"headers": [(b"host", HOST.encode()), (b"x-big", b"v" * MAX_HEADER_LINE_BYTES)]}, 431, "headers_too_large"),
        (
            {"headers": [(b"host", HOST.encode())] + [(b"x-%d" % i, b"v" * 7000) for i in range(5)]},
            431,
            "headers_too_large",
        ),
        ({"headers": [(b"host", HOST.encode()), (b"Host", HOST.encode())]}, 400, "ambiguous_headers"),
        ({"headers": [(b"host", HOST.encode()), (b"cookie", b"a"), (b"cookie", b"b")]}, 400, "ambiguous_headers"),
        ({"headers": [(b"host", b"evil.example")]}, 403, "invalid_host"),
        ({"headers": []}, 403, "invalid_host"),
        ({"headers": [(b"host", HOST.encode()), (b"origin", b"http://evil.example")]}, 403, "origin_denied"),
        ({"query": b"a=\xff"}, 422, "invalid_query"),
        ({"query": b"&".join(b"k%d=v" % i for i in range(65))}, 422, "invalid_query"),
        ({"query": b"x=1&TOKEN=abc"}, 400, "credential_in_url_denied"),
        ({"query": b"pairing_code=1"}, 400, "credential_in_url_denied"),
        (
            {"method": "POST", "headers": [(b"host", HOST.encode()), (b"content-type", b"text/plain")]},
            415,
            "unsupported_media_type",
        ),
        ({"method": "DELETE"}, 415, "unsupported_media_type"),
        (
            {
                "method": "POST",
                "headers": [(b"host", HOST.encode()), (b"content-type", b"application/json")],
                "chunks": (b"x" * MAX_BODY_BYTES, b"x"),
            },
            413,
            "body_too_large",
        ),
        (
            {
                "method": "POST",
                "headers": [(b"host", HOST.encode()), (b"content-type", b"application/json")],
                "chunks": (b"\xff",),
            },
            422,
            "invalid_body",
        ),
    ],
    ids=lambda value: value if isinstance(value, str) else None,
)
def test_each_deny_branch_returns_its_code_and_never_reaches_the_app(kwargs, status, code):
    start, body, seen, _ = _run(**kwargs)
    assert start["status"] == status and _code(body) == code
    assert seen == {}
    assert dict(start["headers"])[b"x-content-type-options"] == b"nosniff"


def test_websocket_is_closed_with_policy_violation():
    _, _, seen, sent = _run(scope_type="websocket")
    assert sent == [{"type": "websocket.close", "code": 1008}] and seen == {}


def test_pairing_is_limited_to_five_per_minute_per_client_and_separately_from_the_api():
    subject = BrowserSecurity(None, SimpleNamespace(host=HOST, origin=ORIGIN))

    async def app(scope, receive, send):
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    subject.app = app
    statuses = [_run(path="/v1/session/pair", middleware=subject)[0]["status"] for _ in range(6)]
    assert statuses == [200] * 5 + [429]
    assert _run(path="/v1/health", middleware=subject)[0]["status"] == 200
    assert _run(path="/v1/session/pair", client="10.0.0.2", middleware=subject)[0]["status"] == 200


def test_the_phone_server_says_when_to_pair_again():
    async def app(scope, receive, send):
        await receive()
        await send({"type": "http.response.start", "status": 401, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    boundary = PhoneBoundary(app, ("10.0.0.1",))
    answers = [_run(method="POST", path="/v1/session/pair", middleware=boundary)[:2] for _ in range(11)]
    assert [start["status"] for start, _ in answers] == [401] * 10 + [429]
    start, body = answers[-1]
    assert _code(body) == "rate_limited" and 1 <= int(dict(start["headers"])[b"retry-after"]) <= 60


TOKEN = "the-owner-token-of-this-test"
OWNER = {"token": [(b"authorization", f"Bearer {TOKEN}".encode())], "session": [(b"cookie", b"panestria_x=paired")]}
WRONG = {
    "token": [(b"authorization", b"Bearer the-wrong-token-of-this-test")],
    "session": [(b"cookie", b"panestria_x=expired")],
    "nothing": [],
}


class Clients:
    """Requests to one server, in which only OWNER's credentials are good."""

    def __init__(self, monkeypatch):
        self.now = 1000.0
        monkeypatch.setattr(security.time, "monotonic", lambda: self.now)
        self.good = {"paired"}
        self.app = SimpleNamespace(state=SimpleNamespace(goal_api=GoalApi(TOKEN, "owner", "project", "")))
        self.security = BrowserSecurity(self.answer, SimpleNamespace(host=HOST, origin=ORIGIN))

    async def answer(self, scope, receive, send):
        await receive()
        cookie = dict(scope["headers"]).get(b"cookie", b"").decode().rpartition("=")[2]
        if cookie:  # As ``BrowserAccess.authenticate`` does.
            scope.setdefault("state", {})["session" if cookie in self.good else "ended_session"] = cookie
        bearer = dict(scope["headers"]).get(b"authorization") == OWNER["token"][0][1]
        status = 200 if cookie in self.good or bearer or not scope["path"].startswith("/v1/") else 401
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    def send(self, headers, path="/v1/activity", times=1):
        """The status of the last answer, and the seconds after which it says to come back."""
        for _ in range(times):
            headers_sent = [(b"host", HOST.encode()), *headers]
            start, body, _, _ = _run(path=path, headers=headers_sent, middleware=self.security, app=self.app)
        again = dict(start["headers"]).get(b"retry-after")
        assert (start["status"] == 429) == (again is not None)
        if again:
            assert _code(body) == "rate_limited" and json.loads(body)["retryable"] is True
        return start["status"], again and int(again)


@pytest.fixture
def clients(monkeypatch):
    return Clients(monkeypatch)


@pytest.mark.parametrize("wrong", WRONG)
@pytest.mark.parametrize("owner", OWNER)
def test_a_stranger_uses_up_a_budget_of_their_own(clients, owner, wrong):
    clients.send(OWNER[owner])  # The first request of a session is still a stranger's.
    clients.send(WRONG[wrong], times=security.STRANGER_REQUESTS)
    assert clients.send(WRONG[wrong]) == (429, 60)
    assert clients.send(OWNER[owner], times=security.OWNER_REQUESTS - (owner == "token")) == (200, None)
    clients.now += 18.5
    assert clients.send(OWNER[owner]) == (429, 42)
    clients.now += 41.5
    assert clients.send(OWNER[owner]) == (200, None)


def test_a_wrong_token_does_not_keep_out_a_browser_after_a_restart(clients):
    # The new process has not seen the browser's session yet.
    clients.send(WRONG["token"], times=security.STRANGER_REQUESTS + 1)
    assert clients.send(OWNER["session"]) == (200, None)
    assert clients.send(OWNER["token"]) == (200, None)


def test_different_wrong_credentials_do_not_buy_more_requests(clients):
    for n in range(security.STRANGER_REQUESTS):
        assert clients.send([(b"cookie", b"panestria_x=%d" % n)]) == (401, None)
    assert clients.send([(b"cookie", b"panestria_x=another; panestria_y=one")])[0] == 429


def test_a_session_that_ended_has_no_budget_of_its_own(clients):
    assert clients.send(OWNER["session"]) == (200, None)
    clients.good.clear()
    assert clients.send(OWNER["session"], times=security.STRANGER_REQUESTS) == (401, None)
    assert clients.send(OWNER["session"])[0] == 429


def test_a_refusal_forgets_the_session_that_was_refused_and_no_other(clients):
    clients.send(OWNER["session"])
    # The first of these two cookies pays, and the route asks for the second one, which has ended.
    assert clients.send([(b"cookie", b"panestria_x=paired; panestria_y=expired")]) == (401, None)
    assert clients.send(OWNER["session"], times=security.OWNER_REQUESTS - 1) == (200, None)


def test_many_sessions_and_strangers_do_not_fill_the_memory(clients):
    clients.good.update(str(n) for n in range(300))
    for n in range(300):
        clients.now += 2
        assert clients.send([(b"cookie", b"panestria_x=%d" % n)]) == (200, None)
        clients.send([], "/healthz")
        clients.send(OWNER["session"])
        _run(client=f"10.0.1.{n}", middleware=clients.security, app=clients.app)
    assert len(clients.security._sessions) == len(clients.security.limits._buckets) == 128
    for n in range(127):  # The one that was used last is the last one to be forgotten.
        clients.now += 2
        clients.send([(b"cookie", b"panestria_x=%d" % n)])
    clients.send(WRONG["session"], times=security.STRANGER_REQUESTS)
    assert clients.send(OWNER["session"]) == (200, None)


def test_the_limits_are_the_documented_ones():
    text = (Path(__file__).resolve().parents[2] / "docs/testing/RATE_LIMITS.md").read_text()
    for who, limit in (
        ("The bearer token", 720),
        ("Each paired browser session", 720),
        ("Everybody else on one address, with a session cookie", 60),
        ("Everybody else on one address, with a wrong token", 60),
        ("Pairing attempts", 5),
        ("Health checks", 120),
    ):
        assert re.search(rf"^\| {who}[^|]*\| {limit} \|$", text, re.MULTILINE), who
    limits = security.OWNER_REQUESTS, security.STRANGER_REQUESTS, security.OPEN_REQUESTS, security.PAIRINGS
    assert limits == (720, 60, 120, 5)


@pytest.mark.parametrize(("path", "limit"), [("/", security.OPEN_REQUESTS), ("/v1/session/pair", security.PAIRINGS)])
def test_a_stranger_keeps_a_known_session_neither_from_the_page_nor_from_pairing(clients, path, limit):
    clients.send(OWNER["session"])
    clients.send([], path, times=limit)
    assert clients.send([], path)[0] == clients.send(WRONG["session"], path)[0] == 429
    known = clients.send(OWNER["session"], path, times=limit)
    assert known[1] is None and clients.send(OWNER["session"], path)[0] == 429


@pytest.mark.parametrize("path", ["/healthz", "/readyz", "/", "/ui/mission.js", "/ui/ask.css"])
def test_health_and_static_files_do_not_use_the_owners_budget(clients, path):
    clients.send(OWNER["session"])
    assert clients.send(OWNER["session"], path, times=security.OPEN_REQUESTS) == (200, None)
    assert clients.send(OWNER["session"], path)[0] == 429
    assert clients.send(OWNER["session"], times=security.OWNER_REQUESTS) == (200, None)


def test_client_disconnect_before_the_body_ends_reaches_nothing():
    start, _, seen, sent = _run(
        method="POST", headers=[(b"host", HOST.encode()), (b"content-type", b"application/json")], chunks=()
    )
    assert start is None and sent == [] and seen == {}
