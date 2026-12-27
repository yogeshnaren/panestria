"""What every route answers when the database or this program fails: 503 that may be repeated, or 500 and one log line.

The database here is a connection that fails at its first use. ``test_malformed_requests.py`` has the real one.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import nullcontext, suppress
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from anyio.from_thread import start_blocking_portal
from fastapi.testclient import TestClient

from panestria import failure_log
from panestria.api.db import reuse_connections
from panestria.api.routes.ask import AskApi
from panestria.api.security import _SECURITY_HEADERS
from panestria.api.serving import TransportLimits
from request_cases_support import DOCUMENTS, ID, address, routes
from server_modes_support import SERVER_MODES, TOKEN, Env, mode_origin, server_modes_env
from serving_support import exchange, served

OWNER = "00000000-0000-4000-8000-0000000000a1"
PROJECT = "00000000-0000-4000-8000-0000000000a2"
DSN = "postgresql://panestria_synthetic:placeholder-not-a-secret@127.0.0.1:1/panestria_synthetic"
SECRET = "SYNTHETIC_PRIVATE_VALUE"
# These need no database: pages, health, and what a mode answers from its configuration or refuses at once.
WITHOUT_DATABASE = {
    *("GET /", "GET /healthz", "GET /readyz", "GET /ui/ask.css", "GET /ui/ask.js"),
    *("GET /ui/mission.css", "GET /ui/mission.js", "GET /v1/activity/storage", "GET /v1/mission/capabilities"),
    *("GET /v1/mission/research/intake", "GET /v2/ask/status"),
    "POST /v1/ask/load",  # It opens a connection, but it asks nothing of the database for a program with the token.
}
# The state of a server mode, whatever the database does.
OF_THE_MODE = {
    "build_evidence_not_configured",
    "build_review_unconfirmed",
    "not_found",
    "origin_required",
    "phone_read_only",
    "profile_not_configured",
}


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    monkeypatch.setattr("panestria.api.security.RequestLimits.admit", lambda *_: True)
    monkeypatch.setattr(failure_log, "_written", {})
    monkeypatch.setattr(AskApi, "load_early", lambda _: False)
    return server_modes_env(tmp_path.resolve(), monkeypatch, dsn=DSN, owner=OWNER, project=PROJECT)


class FailingConnection:
    autocommit = False

    def __init__(self, kind: type[Exception]) -> None:
        self.kind = kind

    def execute(self, *_: object, **__: object) -> None:
        raise self.kind(SECRET)

    transaction = execute

    def __enter__(self) -> FailingConnection:
        return self

    def __exit__(self, *_: object) -> None:
        pass

    def commit(self) -> None:
        pass

    rollback = close = commit


def answers(mode: str, env: Env) -> Iterator[tuple[str, Any]]:
    """The answer of every route of ``mode`` to a valid request."""
    app = SERVER_MODES[mode](env)
    peer = ("10.0.0.2" if mode.startswith("phone") else "127.0.0.1", 50_000)
    client = TestClient(app, base_url=mode_origin(mode, env), client=peer, raise_server_exceptions=False)
    client.headers.update({"authorization": f"Bearer {TOKEN}", "idempotency-key": str(uuid4())})
    try:
        with reuse_connections(DSN), start_blocking_portal() as client.portal:  # As in a running server.
            for method, path in routes(app):
                document = DOCUMENTS[path](env) if path in DOCUMENTS else None
                url = address(path) + ("?q=synthetic" if path.endswith("/search") else "")
                headers = {"origin": mode_origin(mode, env)} if path.endswith("/pair") else {}
                yield f"{method} {path}", client.request(method, url, json=document, headers=headers)
    finally:
        app.state.health.shutdown()


def envelope(response: Any, route: str) -> dict[str, Any]:
    assert response.headers.get("content-type") == "application/json", (route, response.status_code, response.text)
    body = response.json()
    assert set(body) - {"schema_version"} == {"code", "correlation_id", "message", "retryable"}, (route, body)
    return body


def fail_with(kind: type[Exception], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("panestria.api.db.psycopg.connect", lambda *_, **__: FailingConnection(kind))
    monkeypatch.setattr("panestria.connection_pool.Answering.connect", lambda *_, **__: FailingConnection(kind))


# The database is down (nothing listens at DSN), full, too slow, out of connections, or stopping.
OUTAGES = (None, "DiskFull", "QueryCanceled", "TooManyConnections", "AdminShutdown", "LockNotAvailable")


@pytest.mark.parametrize("mode", [mode for mode in SERVER_MODES if not mode.startswith("phone")])
def test_a_failing_database_gives_a_retryable_503(mode, env, monkeypatch, caplog):
    for outage in OUTAGES:
        if outage is not None:
            fail_with(getattr(psycopg.errors, outage), monkeypatch)
        failed = 0
        for route, response in answers(mode, env):
            if route in WITHOUT_DATABASE:
                continue
            body = envelope(response, route)
            if body["code"] in OF_THE_MODE:
                continue
            assert response.status_code == 503 and body["retryable"] is True, (outage, route, response.text)
            failed += 1
        assert failed >= 3, mode
    # The log says why, but not once for every request.
    lines = [json.loads(line) for line in caplog.messages]
    assert len({line["sqlstate"] for line in lines if "sqlstate" in line}) == len(OUTAGES) - 1
    assert len(lines) == len(OUTAGES) and SECRET not in caplog.text and DSN not in caplog.text


@pytest.mark.parametrize("mode", [mode for mode in SERVER_MODES if not mode.startswith("phone")])
@pytest.mark.parametrize("kind", [RuntimeError, psycopg.errors.InsufficientPrivilege])
def test_an_unexpected_failure_gives_a_500_and_one_line_in_the_log(mode, kind, env, monkeypatch, caplog):
    fail_with(kind, monkeypatch)
    failed = 0
    for route, response in answers(mode, env):
        lines = [json.loads(line) for line in caplog.messages]
        caplog.clear()
        if response.status_code != 500:
            assert route in WITHOUT_DATABASE or envelope(response, route)["code"] in OF_THE_MODE, (route, response.text)
            assert not lines
            continue
        body = envelope(response, route)
        assert body["code"] == "internal_error" and body["retryable"] is False
        assert response.headers.items() >= _SECURITY_HEADERS.items()
        assert len(lines) == 1, (route, lines)
        line = lines[0]
        assert line["correlation_id"] == body["correlation_id"] and f"{line['method']} {line['route']}" == route
        assert line["error"].endswith(kind.__name__) and any("panestria/api/" in at for at in line["at"])
        for private in (SECRET, TOKEN, DSN, ID, str(env.review_root), "Bearer"):
            assert private not in response.text and private not in json.dumps(line), (route, private)
        failed += 1
    assert failed >= 3, mode


def test_a_value_that_only_the_database_refuses_is_the_clients_mistake(env, monkeypatch):
    fail_with(psycopg.errors.NumericValueOutOfRange, monkeypatch)
    refused = [r for route, r in answers("goal-api", env) if route.startswith("GET /v1/goals")]
    assert refused and {(r.status_code, r.json()["code"]) for r in refused} == {(422, "invalid_request")}


PLANS = "/v1/mission/build/plans"
PLAN_MODES = {"mission-build-intake", "mission-plan-review", "mission-build-run", "owner"}


@pytest.mark.parametrize("mode", SERVER_MODES)
def test_a_plan_that_is_refused_before_the_database_is_known_not_to_be_written(mode, env):
    app = SERVER_MODES[mode](env)
    client = TestClient(app, base_url=mode_origin(mode, env), raise_server_exceptions=False)
    token, media = {"authorization": f"Bearer {TOKEN}"}, {"content-type": "application/json"}
    paths = [path for method, path in routes(app) if path in (PLANS, PLANS + "/{plan_id}/accept") and method == "POST"]
    assert bool(paths) is (mode in PLAN_MODES)
    try:
        for path in paths:
            text = json.dumps(DOCUMENTS[path](env))
            for code, body, headers in (
                ("invalid_body", text.replace("true", '"\\ud83d"'), {**token, **media}),
                ("invalid_body", text.replace("true", "[" * 70 + "]" * 70), {**token, **media}),
                ("invalid_body", text[:-1] + ", " + text[1:], {**token, **media}),
                ("invalid_body", text.encode() + b"\xff", {**token, **media}),
                ("body_too_large", text + " " * 70_000, {**token, **media}),
                ("unsupported_media_type", text, {**token, "content-type": "text/plain"}),
                ("unauthorized", text, media),
                ("origin_denied", text, {**token, **media, "origin": "https://evil.invalid"}),
            ):
                refused = client.post(address(path), content=body, headers=headers)
                # Without acceptance the address says so first, unless something before the route refuses.
                assert envelope(refused, path)["code"] in {code, "not_found"}, (path, refused.text)
                assert refused.headers["x-panestria-mutation"] == "NOT_COMMITTED", (path, code)
            # What the database did is never known after a failure, not even here, where nothing listens.
            sessions = getattr(app.state, "browser_scopes", None) or [app.state.browser_access]
            cookie = {"cookie": "; ".join(f"{access.cookie_name}=synthetic" for access in sessions)}
            for who in (token, {**cookie, "origin": mode_origin(mode, env), "x-panestria-csrf": "synthetic"}):
                failed = client.post(address(path), content=text, headers={**who, **media})
                marked = "x-panestria-mutation" in failed.headers
                assert (failed.status_code, marked) in {(503, False), (404, True)}, failed.text
    finally:
        app.state.health.shutdown()


def test_a_request_over_the_connection_limit_is_told_to_come_back(env):
    app = SERVER_MODES["goal-api"](env)
    request = b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
    with served(app) as port:
        idle = [socket.create_connection(("127.0.0.1", port), timeout=5) for _ in range(15)]
        try:
            head, _, body = exchange(port, request).partition(b"\r\n\r\n")
            assert head.startswith(b"HTTP/1.1 503 ") and b"retry-after: 1" in head.lower()
            busy = json.loads(body)
            assert busy["code"] == "server_busy" and busy["retryable"] is True
            head = exchange(port, request.replace(b"GET", b"POST")).lower()
            assert head.startswith(b"http/1.1 503 ") and b"x-panestria-mutation: not_committed" in head
            idle.pop().close()
            until = time.monotonic() + 5
            while not exchange(port, request).startswith(b"HTTP/1.1 200 "):
                assert time.monotonic() < until
        finally:
            for connection in idle:
                connection.close()


def test_work_whose_client_has_gone_still_counts_for_the_limit(env):
    app = SERVER_MODES["goal-api"](env)
    begun, end = threading.Semaphore(0), threading.Event()

    @app.get("/slow")
    def slow() -> None:
        begun.release()
        end.wait(20)

    request = b"GET /%s HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
    with served(app) as port:
        try:
            for _ in range(16):
                with socket.create_connection(("127.0.0.1", port), timeout=5) as connection:
                    connection.sendall(request % b"slow")
                    assert begun.acquire(timeout=5)
            # No connection is open now, but all of the work goes on.
            assert b'"server_busy"' in exchange(port, request % b"healthz")
        finally:
            end.set()
        until = time.monotonic() + 5
        while not exchange(port, request % b"healthz").startswith(b"HTTP/1.1 200 "):
            assert time.monotonic() < until


def test_a_body_that_never_ends_does_not_hold_its_connection(env, monkeypatch):
    app = SERVER_MODES["connection-reviews"](env)
    monkeypatch.setitem(app.user_middleware[0].kwargs, "deadline_seconds", 0.2)
    assert app.user_middleware[0].cls is TransportLimits
    assert_stalled_body_is_answered(app, "/v2/connections/reviews", "127.0.0.1:8769")


def test_a_body_that_only_drips_does_not_hold_its_connection(env, monkeypatch):
    # Each piece comes in time, but the whole body does not.
    monkeypatch.setattr("panestria.api.security._BODY_SECONDS", 0.5)
    assert_stalled_body_is_answered(SERVER_MODES["ask-web"](env), "/v1/ask", "127.0.0.1:8766", drip=True)


def assert_stalled_body_is_answered(app: Any, path: str, host: str, *, drip: bool = False) -> None:
    head = (
        f"POST {path} HTTP/1.1\r\nHost: {host}\r\nAuthorization: Bearer {TOKEN}\r\n"
        "Content-Type: application/json\r\nContent-Length: 1000\r\n\r\n{"
    )
    # Without its startup, which would begin to load a model for Ask.
    app.router.lifespan_context = lambda _: nullcontext()
    with served(app) as port, socket.create_connection(("127.0.0.1", port), timeout=5) as connection:
        connection.sendall(head.encode())
        stop = threading.Event()

        def send_slowly() -> None:
            while drip and not stop.wait(0.05):
                try:
                    connection.sendall(b" ")
                except OSError:
                    return

        sender = threading.Thread(target=send_slowly)
        sender.start()
        try:
            answer = b""
            with suppress(ConnectionResetError):  # A piece of the body crossed the end of the connection.
                while piece := connection.recv(65536):
                    answer += piece
        finally:
            stop.set()
            sender.join(5)
            app.state.health.shutdown()
    assert answer.startswith(b"HTTP/1.1 408 ") and b'"request_deadline_exceeded"' in answer
    # Otherwise the rest of the body keeps the connection for 5 more seconds, until the next request is due.
    assert b"\r\nconnection: close\r\n" in answer.lower()
