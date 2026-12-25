"""Where and when a browser session is checked: before and after a read, on its connection, off the request listener."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from datetime import timedelta
from typing import Any
from unittest.mock import Mock
from uuid import uuid4

import psycopg
import pytest
from test_owner_sessions import SESSION_SCOPES, Session, _session
from test_perf_request_budgets import Served, database, server  # noqa: F401  (fixtures)

from panestria.api import auth, event_stream, security
from panestria.api.db import DatabaseUnavailable
from panestria.api.routes import activity
from panestria.kernel.errors import KernelDenied
from panestria.kernel.event_replay import EventReplay
from panestria.kernel.sessions import SessionService

READS = {
    "/v1/activity": (activity, "project_activity"),
    "/v1/activity/reviews": (activity, "review_inbox"),
    "/v1/activity/goals/{goal}/events": (EventReplay, "read"),
}
WITHDRAWALS = {
    "revoked": "UPDATE panestria.browser_session SET revoked_at=clock_timestamp()",
    "expired": "UPDATE panestria.browser_session SET expires_at=clock_timestamp()",
}


@pytest.mark.parametrize("how", WITHDRAWALS)
@pytest.mark.parametrize("found", [True, False], ids=["found", "not found"])
@pytest.mark.parametrize("path", READS)
def test_nothing_is_shown_when_the_session_ends_during_the_read(
    server: Served,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    found: bool,
    how: str,
) -> None:
    where, name = READS[path]
    shipped = getattr(where, name)
    headers = _session(server.owner, "activity").headers()

    def read(*args: Any, **kwargs: Any) -> Any:
        value = shipped(*args, **kwargs)
        with server.database.connect() as other:  # Fails after two seconds if the first check still holds its lock.
            other.execute("SET lock_timeout = 2000")
            assert other.execute(WITHDRAWALS[how]).rowcount == 1
        if not found:
            raise KernelDenied("not_found")
        return value

    monkeypatch.setattr(where, name, read)
    response = server.owner.client().get(path.format(goal=server.goal), headers=headers)
    assert (response.status_code, response.json()["code"]) == (401, "unauthorized")


@pytest.mark.parametrize("path", READS)
def test_the_read_does_not_start_without_a_valid_session(
    server: Served,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    where, name = READS[path]
    headers = _session(server.owner, "activity").headers()
    with server.database.connect() as c:
        c.execute(WITHDRAWALS["revoked"])

    def read(*_: Any, **__: Any) -> Any:
        raise AssertionError("read before the check")

    monkeypatch.setattr(where, name, read)
    response = server.owner.client().get(path.format(goal=server.goal), headers=headers)
    assert (response.status_code, response.json()["code"]) == (401, "unauthorized")


@pytest.mark.parametrize("path", READS)
def test_the_read_sees_one_read_only_snapshot(
    server: Served,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    where, name = READS[path]
    shipped = getattr(where, name)
    seen = []

    def read(*args: Any, **kwargs: Any) -> Any:
        uow = next(a for a in args if hasattr(a, "connection"))
        seen.append((uow.execute("SHOW transaction_isolation").fetchone(), uow.execute("SHOW transaction_read_only")))
        assert seen[-1][0] == ("repeatable read",) and seen[-1][1].fetchone() == ("on",)
        return shipped(*args, **kwargs)

    monkeypatch.setattr(where, name, read)
    headers = _session(server.owner, "activity").headers()
    assert server.owner.client().get(path.format(goal=server.goal), headers=headers).status_code == 200
    assert len(seen) == 1


@pytest.mark.parametrize("path", READS)
def test_without_a_database_the_reason_depends_on_who_asks(
    server: Served,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    session = _session(server.owner, "activity").headers()

    def gone(_: str) -> Any:
        raise DatabaseUnavailable

    for module in (auth, event_stream, __import__("panestria.api.sessions", fromlist=["x"])):
        monkeypatch.setattr(module, "open_database", gone)

    def code(headers: dict[str, str]) -> tuple[int, str]:
        response = server.owner.client().get(path.format(goal=server.goal), headers=headers)
        return response.status_code, response.json()["code"]

    assert code({}) == (401, "unauthorized")
    for name, value in (
        ("Origin", "https://elsewhere.invalid"),
        ("Sec-Fetch-Site", "cross-site"),
        ("Referer", "https://elsewhere.invalid/page"),
        ("Referer", "http://[unreadable"),
    ):  # Refused before a connection is opened.
        assert code({**session, name: value}) == (403, "origin_denied")
    assert code(session) == (503, "database_unavailable")
    assert code(server.bearer)[0] == 503


@pytest.mark.parametrize("odd", ["é", "\N{EURO SIGN}", "\N{GRINNING FACE}"])
@pytest.mark.parametrize("path", [*READS, "/v1/session/activity/code"])
def test_a_token_with_any_characters_is_only_a_wrong_one(server: Served, path: str, odd: str) -> None:  # noqa: F811
    """The server reads each byte of a header as one character. This one has as many as the token."""
    size = len(server.bearer["Authorization"].removeprefix("Bearer "))
    supplied = odd + "x" * (size - len(odd.encode()))
    url, headers = path.format(goal=server.goal), {"Authorization": f"Bearer {supplied}".encode()}
    client = server.owner.client()
    reply = client.post(url, json={}, headers=headers) if path.endswith("/code") else client.get(url, headers=headers)
    assert (reply.status_code, reply.json()["code"]) == (401, "unauthorized")


def test_no_request_uses_the_database_on_the_request_listener(
    server: Served,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """There, one slow answer of the database would hold up every other request and stream."""
    sessions = {scope: _session(server.owner, scope) for scope in SESSION_SCOPES}
    on_listener: list[str] = []
    uses = 0
    shipped = psycopg.Connection.__init__

    def watched(self: Any, *args: Any, **kwargs: Any) -> None:
        nonlocal uses
        uses += 1
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            on_listener.append(current)
        shipped(self, *args, **kwargs)

    monkeypatch.setattr(psycopg.Connection, "__init__", watched)
    monkeypatch.setattr(security.RequestLimits, "admit", lambda *_: True)  # Every request reaches its handler.
    client, body = server.owner.client(), {"request_id": str(uuid4()), "question": "?"}
    tried = [
        (method.upper(), re.sub(r"{\w+}", server.goal, path))
        for path, methods in server.owner.app.openapi()["paths"].items()
        for method in methods
        if path.startswith(("/v1/", "/v2/")) and not path.endswith("/logout")
    ]
    for method, path in tried:
        for session in (*sessions.values(), None):
            headers = server.bearer
            if session is not None:
                headers = session.headers(csrf=session.csrf, origin=server.owner.origin)
            current = f"{method} {path}"
            reply = client.request(method, path, headers=headers, json=None if method == "GET" else body)
            assert reply.status_code != 429
    assert not on_listener, sorted(set(on_listener))
    assert len(tried) > 20 and uses > len(tried), "too few requests reached the database"


def test_an_open_stream_ends_when_its_session_does(server: Served, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    headers = {**_session(server.owner, "activity").headers(), "Accept": "text/event-stream"}
    checks: list[Callable[[], None]] = []
    shipped = SessionService.authenticate

    def authenticate(self: SessionService, *args: Any, **kwargs: Any) -> str:
        checks.append(lambda: None)
        if len(checks) == 6:  # The first events are delivered; now the stream only waits.
            with server.database.connect() as c:
                c.execute(WITHDRAWALS["revoked"])
        return shipped(self, *args, **kwargs)

    monkeypatch.setattr(SessionService, "authenticate", authenticate)
    response = server.owner.client().get(f"/v1/activity/goals/{server.goal}/events", headers=headers)
    assert response.status_code == 200
    last = response.text.strip().split("\n\n")[-1]
    assert last.startswith("event: error") and "unauthorized" in last
    assert len(checks) == 6  # The very check that finds it withdrawn is the last one.
    assert response.elapsed < timedelta(seconds=5)


@pytest.mark.parametrize("database_answers", [True, False], ids=["refused", "not checked"])
def test_a_cookie_that_the_database_did_not_accept_buys_no_requests(
    server: Served,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    database_answers: bool,
) -> None:
    session = _session(server.owner, "activity")
    if not database_answers:
        monkeypatch.setattr(SessionService, "authenticate", Mock(side_effect=DatabaseUnavailable))
    assert _strangers(server, session.cookie_name) == [401 if database_answers else 503] * 60 + [429]


def test_a_session_has_its_own_requests_from_pairing_until_it_is_refused(server: Served) -> None:  # noqa: F811
    client = server.owner.client()

    def status(path: str, *sessions: Session) -> int:
        cookies = "; ".join(session.headers()["Cookie"] for session in sessions)
        return client.get(path, headers={"Cookie": cookies}).status_code

    activity, build = "/v1/activity", f"/v1/mission/build/plans/{uuid4()}"
    _strangers(server, "panestria_owner_activity_x")
    first, second = _session(server.owner, "activity"), _session(server.owner, "build")
    assert (status(activity, first), status(build, second)) == (200, 404)
    with server.database.connect() as c:
        newest = " WHERE created_at=(SELECT max(created_at) FROM panestria.browser_session)"
        assert c.execute(WITHDRAWALS["revoked"] + newest).rowcount == 1
    # The first cookie pays, and the second one is refused. That ends only the second one's budget.
    assert status(build, first, second) == 401
    assert (status(activity, first), status(build, second)) == (200, 429)


def test_a_session_is_known_again_after_its_first_request_to_a_new_server(server: Served) -> None:  # noqa: F811
    client, session = server.owner.client(), _session(server.owner, "activity")
    layer = server.owner.app.middleware_stack
    while not isinstance(layer, security.BrowserSecurity):
        layer = layer.app
    layer._sessions.clear()
    assert client.get("/v1/activity", headers=session.headers()).status_code == 200
    _strangers(server, session.cookie_name)
    assert client.get("/v1/activity", headers=session.headers()).status_code == 200


def _strangers(server: Served, name: str) -> list[int]:  # noqa: F811
    """The answers to as many requests with a made-up cookie as one address has, and one more."""
    client, made_up = server.owner.client(), {"Cookie": f"{name}={'x' * 43}"}
    return [client.get("/v1/activity", headers=made_up).status_code for _ in range(61)]


def test_a_wrong_token_does_not_use_up_the_requests_of_the_owner(server: Served) -> None:  # noqa: F811
    client, session = server.owner.client(), _session(server.owner, "activity").headers()
    wrong = {"Authorization": "Bearer " + "x" * 43}
    answers = [client.get("/v1/activity", headers=wrong) for _ in range(security.STRANGER_REQUESTS + 1)]
    assert {a.status_code for a in answers[:20]} == {401} and answers[-1].status_code == 429
    assert answers[-1].json()["code"] == "rate_limited" and 1 <= int(answers[-1].headers["retry-after"]) <= 60
    # More than the dashboard of a running Build reads in a minute.
    for headers in (session, server.bearer):
        seen = {client.get("/v1/mission/capabilities", headers=headers).status_code for _ in range(300)}
        assert seen == {200}, headers.keys()
    assert client.get("/healthz").status_code == 200
