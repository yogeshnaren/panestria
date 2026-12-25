"""Every route of every server mode refuses a malformed request in the shared error envelope: never 500, never silence.

The routes come from the apps themselves, so a new one is covered without a change here
(``tests/request_cases_support.py`` says what it may need).
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from anyio.from_thread import start_blocking_portal
from fastapi import FastAPI
from fastapi.testclient import TestClient

from panestria.api import failure_log
from panestria.api.routes.ask import AskApi
from panestria.contracts.inference import InferenceUnavailable
from panestria.kernel.local_setup import LocalSetupIntent, LocalSetupService
from panestria.kernel.uow import UnitOfWork
from request_cases_support import (
    DOCUMENTS,
    ID,
    SPOILED_BODIES,
    SPOILED_IDS,
    SPOILED_QUERIES,
    WRONG_TYPES,
    address,
    routes,
    spoiled,
)
from server_modes_support import SERVER_MODES, TOKEN, Env, mode_origin, server_modes_env

JSON = "application/json"
ENVELOPE = {"code", "correlation_id", "message", "retryable"}
# Answers of a mode that does not offer what was asked, whatever the request says.
NOT_OFFERED = {"profile_not_configured", "model_not_started"}
# A whole plan is large. ``test_mission_build_intake.py`` spoils one that is valid.
INCOMPLETE = "/v1/mission/build/plans"
# Its answer is a report with a format of its own, also when it is 503.
READINESS = "/readyz"


@pytest.fixture
def env(r1_task: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    # The limit of requests per minute is another test's subject.
    monkeypatch.setattr("panestria.api.security.RequestLimits.admit", lambda *_: True)

    async def no_model(*_: object, **__: object) -> None:
        raise InferenceUnavailable("model_not_started")

    monkeypatch.setattr(AskApi, "require_capacity", no_model)
    scope = {name: r1_task[name] for name in ("dsn", "owner", "project")}
    with psycopg.connect(scope["dsn"]) as db:
        intent = {"intent": "OFFLINE_ASK", "owner_id": scope["owner"], "project_id": scope["project"]}
        LocalSetupService().initialize(UnitOfWork(db), LocalSetupIntent.model_validate(intent))
    return server_modes_env(tmp_path.resolve(), monkeypatch, **scope)


@contextmanager
def started(mode: str, env: Env) -> Iterator[tuple[FastAPI, TestClient]]:
    """The app of ``mode`` without its startup, which would begin to load a model, and a client with its token."""
    app = SERVER_MODES[mode](env)
    peer = ("10.0.0.2" if mode == "phone" else "127.0.0.1", 50_000)
    client = TestClient(app, base_url=mode_origin(mode, env), client=peer, raise_server_exceptions=False)
    client.headers["authorization"] = f"Bearer {TOKEN}"
    client.follow_redirects = False
    try:
        with start_blocking_portal() as client.portal:  # One event loop for all requests; else each has its own.
            yield app, client
    finally:
        app.state.health.shutdown()


def refusal(response: Any, case: str) -> dict[str, Any]:
    """The checked envelope of a refusal."""
    assert response.headers.get("content-type") == JSON, (case, response.status_code, response.text[:200])
    body = response.json()
    # Some of the newer routes put the version of their contract beside it.
    assert set(body) - {"schema_version"} == ENVELOPE and body["message"] == body["code"], (case, body)
    assert 400 <= response.status_code < 500 or body["code"] in NOT_OFFERED, (case, response.status_code, body)
    assert body["retryable"] is False, (case, body)
    return body


def check_route(client: TestClient, method: str, path: str, document: Any) -> None:
    route, good = f"{method} {path}", address(path)
    body = None if document is None else json.dumps(document)

    def send(case: str, url: str, content: Any = body, media: str = JSON, verb: str = method) -> Any:
        headers = {"idempotency-key": str(uuid4()), "content-type": media}
        response = client.request(verb, url, content=content, headers=headers)
        if response.status_code >= 300 and path != READINESS and verb != "HEAD":
            refusal(response, f"{route}: {case}")
        return response

    for identifier in SPOILED_IDS if "{" in path else ():
        send(f"identifier {identifier[:40]}", address(path, identifier))
    if method == "GET":
        for query in SPOILED_QUERIES:
            send(f"query {query[:40]}", f"{good}?{query}")
    else:
        for name, raw in SPOILED_BODIES.items():
            assert send(name, good, raw).status_code >= 400, f"{route} accepts a body that is {name}"
        for media in WRONG_TYPES:
            assert send(f"type {media}", good, media=media).status_code >= 400, f"{route} accepts {media}"
    for other in ("PUT", "DELETE", "PATCH", "OPTIONS", "HEAD", "TRACE", "NONSENSE"):
        assert send(f"method {other}", good, verb=other).status_code in {403, 405}, (route, other)


@pytest.mark.parametrize("mode", SERVER_MODES)
def test_every_route_refuses_what_is_malformed(mode: str, env: Env, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR, logger="panestria.api")
    with started(mode, env) as (app, client):
        for method, path in routes(app):
            document = DOCUMENTS.get(path)
            assert method == "GET" or document, f"{method} {path} needs an entry in request_cases_support.DOCUMENTS"
            check_route(client, method, path, document(env) if document else None)
        for unknown in ("/nothing", "/v1/nothing", "/v1/activity/", "/v1//activity", "/%00", "/%ff"):
            assert refusal(client.get(unknown), unknown)["code"] in {"not_found", "phone_read_only"}
    assert not [line for line in caplog.messages if "internal_error" in line]


def send(client: TestClient, path: str, document: Any, case: str) -> Any:
    # A browser pairs and logs out; a program with the token does everything else.
    origin = {"origin": str(client.base_url).rstrip("/")} if path.endswith(("/pair", "/logout")) else {}
    response = client.post(address(path), json=document, headers={"idempotency-key": str(uuid4()), **origin})
    if response.status_code >= 300:
        refusal(response, f"{path}: {case}")
    return response


def test_every_value_of_every_document_may_be_anything(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR, logger="panestria.api")
    checked: set[str] = set()
    for mode in SERVER_MODES:
        with started(mode, env) as (app, client):
            for path in [path for _, path in routes(app) if path in DOCUMENTS and path not in checked]:
                valid = send(client, path, DOCUMENTS[path](env), "valid")
                assert valid.status_code != 422 or path == INCOMPLETE, (path, valid.text)
                if valid.json().get("code") == "profile_not_configured":
                    continue  # Another mode offers it.
                checked.add(path)
                for case, document in spoiled(DOCUMENTS[path](env)):
                    send(client, path, document, case)
    assert checked == set(DOCUMENTS), "an entry that no route uses would hide that a route was renamed"
    assert not [line for line in caplog.messages if "internal_error" in line]


# Each is a mistake in a value that the contract knows, so only the check before the contract gives this code.
@pytest.mark.parametrize(
    ("what", "old", "new"),
    [
        ("a key twice", '"question": "synthetic"', '"question": "synthetic", "question": "another"'),
        ("a key twice, deeper", '"question": "synthetic"', '"question": {"a": 1, "a": 2}'),
        ("not a number", '"deadline_seconds": 0.5', '"deadline_seconds": NaN'),
        ("no finite number", '"deadline_seconds": 0.5', '"deadline_seconds": -Infinity'),
        ("a number that becomes infinite", '"deadline_seconds": 0.5', '"deadline_seconds": 1e999'),
        ("a number of 5000 digits", '"deadline_seconds": 0.5', '"deadline_seconds": ' + "9" * 5_000),
        ("half a character", '"question": "synthetic"', '"question": "\\ud83d"'),
        ("65 levels", '"question": "synthetic"', '"question": ' + "[" * 64 + "]" * 64),
        ("too many levels to read", '"question": "synthetic"', '"question": ' + "[" * 30_000 + "]" * 30_000),
    ],
)
def test_a_body_with_two_meanings_does_not_reach_the_contract(what: str, old: str, new: str, env: Env) -> None:
    assert ask_with(env, old, new, what) == (422, "invalid_body")


def test_a_body_with_64_levels_reaches_the_contract(env: Env) -> None:
    deepest = '"question": ' + "[" * 63 + "]" * 63
    assert ask_with(env, '"question": "synthetic"', deepest, "64 levels") == (422, "invalid_ask")


def ask_with(env: Env, old: str, new: str, what: str) -> tuple[int, str]:
    document = json.dumps(DOCUMENTS["/v1/ask"](env))
    assert old in document
    questions = "SELECT count(*) FROM panestria.ask_request"
    with started("ask-web", env) as (_, client), psycopg.connect(env.dsn, autocommit=True) as db:
        before = db.execute(questions).fetchone()  # Other tests ask in the same database.
        answer = client.post("/v1/ask", content=document.replace(old, new), headers={"content-type": JSON})
        assert db.execute(questions).fetchone() == before
    return answer.status_code, refusal(answer, what)["code"]


def test_a_database_that_does_not_answer_in_time_gives_a_retryable_503(
    env: Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(failure_log, "_written", {})
    with started("owner", env) as (_, client), psycopg.connect(env.dsn) as other:
        assert client.get("/v1/activity").status_code == 200
        other.execute("LOCK TABLE panestria.goal IN ACCESS EXCLUSIVE MODE")
        began = time.monotonic()
        answers = [client.get("/v1/activity"), client.get(f"/v1/activity/goals/{ID}/events")]
        assert time.monotonic() - began < 10
        assert [(a.status_code, a.json()["retryable"]) for a in answers] == [(503, True)] * 2, [a.text for a in answers]
        other.rollback()
        assert client.get("/v1/activity").status_code == 200
    lines = [json.loads(line) for line in caplog.messages if "database_unavailable" in line]
    assert [line["event"] for line in lines] == ["database_unavailable"], lines
