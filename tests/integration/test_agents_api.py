"""The home screen's API on real PostgreSQL, with a stand-in program. Only the owner's agents session acts here."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_agent_threads import ME, Threads, fleet, said, wish  # noqa: F401
from test_codex_threads import TURN_STARTS, command, ended, item
from test_fleet import Stage, soon

from panestria.api.app import Activity, Agents, AppProfile, ScopedBrowser, build_app
from panestria.api.auth import GoalApi
from panestria.api.routes import agents
from panestria.api.sessions import SESSION_SCOPES, BrowserScopes
from panestria.config import Settings
from panestria.contracts.threads import ThreadEvent
from panestria.execution.fleet import Fleet

TOKEN, ORIGIN = "synthetic-loopback-token", "http://127.0.0.1:8765"


class Home:
    def __init__(self, stored: Threads, folder: Any) -> None:
        self.stored, self.stage = stored, Stage(folder)
        dsn = stored.db.dsn
        self.app: FastAPI = build_app(
            AppProfile(
                Settings(database_url=dsn).validate_profile(),
                GoalApi(TOKEN, ME.owner_id, ME.project_id, dsn),
                (
                    Activity(scope=SESSION_SCOPES),
                    Agents(Fleet(dsn, ME, self.stage), scope=("agents",)),
                    ScopedBrowser(BrowserScopes(ORIGIN, TOKEN, dsn)),
                ),
            )
        )
        self.client = TestClient(self.app, base_url=ORIGIN)

    def pair(self, scope: str = "agents") -> dict[str, str]:
        bearer = {"Authorization": f"Bearer {TOKEN}"}
        code = self.client.post(f"/v1/session/{scope}/code", headers=bearer, json={}).json()["code"]
        paired = self.client.post(f"/v1/session/{scope}/pair", headers={"Origin": ORIGIN}, json={"code": code})
        (cookie,) = paired.cookies.items()
        self.client.cookies.clear()
        return {"Cookie": "=".join(cookie), "X-Panestria-CSRF": paired.json()["csrf_token"], "Origin": ORIGIN}

    def get(self, path: str = "", expect: int = 200) -> Any:
        return self._done(self.client.get("/v1/agents" + path, headers=self.session), expect)

    def post(self, path: str, body: object = None, expect: int = 200) -> Any:
        return self._done(self.client.post("/v1/agents" + path, headers=self.session, json=body or {}), expect)

    def _done(self, response: Any, expect: int) -> Any:
        assert response.status_code == expect, response.text
        return response.json() if expect == 200 else response.json()["code"]

    def say(self, thread_id: str, kind: str = "MESSAGE", text: str = "Go", **kwargs: Any) -> Any:
        return self.post(
            f"/threads/{thread_id}/orders", {"order_id": str(uuid4()), "kind": kind, "text": text}, **kwargs
        )


@pytest.fixture
def home(fleet: Threads, tmp_path: Any) -> Iterator[Home]:  # noqa: F811
    found = Home(fleet, tmp_path)
    with found.client:
        found.session = found.pair()
        yield found


def test_the_owner_works_with_an_agent_from_the_home_screen(home: Home) -> None:
    done = item("completed", type="agentMessage", text="Done.")
    home.stage.script(*TURN_STARTS, command(), ["expect", None], done, ended())
    thread_id = home.post("/threads", {"agent": "codex", "title": "Fix the login"})["id"]
    first = home.get()
    assert (first["running"], first["running_limit"], first["more_threads"]) == (0, 6, False)
    assert {agent["agent"]: agent["reason"] for agent in first["agents"]}["codex"] == ""
    assert [(t["id"], t["state"], t["started"], t["can_start"]) for t in first["threads"]] == [
        (thread_id, "CLOSED", False, True)
    ]
    soon(lambda: home.app.state.fleet._ready.is_set())
    assert not home.post(f"/threads/{thread_id}/run")["can_start"]
    home.say(thread_id, text="Please fix it")
    (waiting,) = soon(lambda: home.get()["waiting"])
    asked = home.get(f"/requests/{waiting['id']}")
    assert (asked["thread_id"], asked["request"]["command"]) == (thread_id, "make test")
    assert asked["request"]["can_leave_agent_sandbox"] is True
    answered = home.post(f"/requests/{waiting['id']}/decision", {"sha256": asked["sha256"], "allow": True})
    assert answered["state"] == "ALLOWED"
    soon(lambda: home.get(f"/threads/{thread_id}")["thread"]["state"] == "IDLE")
    page = home.get(f"/threads/{thread_id}")
    assert [e["order"] or e["event"]["kind"] for e in page["entries"]] == [
        "MESSAGE",
        "TURN_STARTED",
        "REQUEST",
        "REQUEST_CLOSED",
        "MESSAGE",
        "TURN_ENDED",
    ]
    assert page["entries"][2]["request_id"] == waiting["id"] and page["entries"][2]["request_state"] == "ALLOWED"
    assert home.stage.sent()[4]["result"] == {"decision": "accept"} and home.get()["waiting"] == []
    home.say(thread_id, "CLOSE", "")
    soon(lambda: home.get()["threads"][0]["can_start"] and home.get()["running"] == 0)


def _doors(home: Home) -> list[tuple[str, str, Any]]:
    """Every address of the home screen, with a request that would do something."""
    run = home.stored.started()
    asked = home.stored.asked(run)
    idle = home.stored.create(agent="codex", title="Idle")
    order = {"order_id": str(uuid4()), "kind": "MESSAGE", "text": "Go"}
    doors = [
        ("GET", "/v1/agents", None),
        ("GET", f"/v1/agents/threads/{run.thread_id}", None),
        ("GET", f"/v1/agents/requests/{asked.id}", None),
        ("POST", "/v1/agents/threads", {"agent": "codex", "title": "x"}),
        ("POST", f"/v1/agents/threads/{idle}/run", {}),
        ("POST", f"/v1/agents/threads/{run.thread_id}/orders", order),
        ("POST", f"/v1/agents/requests/{asked.id}/decision", {"sha256": asked.sha256, "allow": True}),
    ]
    written = {
        (method, route.path)
        for route in agents.router.routes
        for method in getattr(route, "methods", ())  # So that a new address cannot be forgotten here.
    }
    assert len(doors) == len(written)
    return doors


def _everything(home: Home) -> list[Any]:
    return [
        home.stored.sql(f"SELECT * FROM panestria.{table} ORDER BY 1,2")
        for table in ("agent_thread", "agent_thread_run", "agent_thread_order")
    ] + home.stored.sql("SELECT id,state,decided_by FROM panestria.agent_thread_request")


def test_only_the_owners_agents_session_gets_in(home: Home) -> None:
    doors = _doors(home)
    before = _everything(home)
    others = {scope: home.pair(scope) for scope in SESSION_SCOPES if scope != "agents"}
    ended = home.pair()
    assert home.client.post("/v1/session/agents/logout", headers=ended, json={}).status_code == 200
    mine = home.session
    refused = {
        "nobody": {"Origin": ORIGIN},
        "wrong token": {"Authorization": "Bearer " + "x" * len(TOKEN)},
        "token from a page": {"Authorization": f"Bearer {TOKEN}", "Origin": ORIGIN},
        "logged out": ended,
        **others,
        "another page": mine | {"Origin": "http://127.0.0.1:9999"},
    }
    writes = {
        "no csrf": {k: v for k, v in mine.items() if k != "X-Panestria-CSRF"},
        "csrf of another session": mine | {"X-Panestria-CSRF": others["ask"]["X-Panestria-CSRF"]},
        "no origin": {k: v for k, v in mine.items() if k != "Origin"},
    }
    for method, path, body in doors:
        for name, headers in (refused | (writes if method == "POST" else {})).items():
            response = home.client.request(method, path, headers=headers, json=body)
            assert response.status_code in (401, 403), (name, method, path, response.text)
            assert "make test" not in response.text
    assert _everything(home) == before
    for method, path, _ in doors:
        if method == "GET":
            assert home.client.get(path, headers=mine).status_code == 200


@pytest.mark.parametrize("door", [5, 6])
def test_a_logout_while_the_change_is_written_wins(home: Home, monkeypatch: pytest.MonkeyPatch, door: int) -> None:
    _, path, body = _doors(home)[door]
    before = _everything(home)
    works = agents.open_database

    def logged_out(url: str) -> Any:
        with psycopg.connect(url) as db:
            db.execute("UPDATE panestria.browser_session SET revoked_at=clock_timestamp()")
        return works(url)

    monkeypatch.setattr(agents, "open_database", logged_out)
    assert home.client.post(path, headers=home.session, json=body).status_code in (401, 403)
    assert _everything(home) == before


def test_what_does_not_exist_is_not_found(home: Home) -> None:
    for path in (f"/threads/{uuid4()}", "/threads/x", f"/requests/{uuid4()}"):
        assert home.get(path, expect=404) == "not_found"
    assert home.say(str(uuid4()), expect=404) == "not_found"
    assert home.post(f"/threads/{uuid4()}/run", expect=404) == "not_found"


def test_refusals_say_why(home: Home) -> None:
    thread_id = home.post("/threads", {"agent": "codex", "title": "One"})["id"]
    soon(lambda: home.app.state.fleet._ready.is_set())
    assert home.say(thread_id, expect=409) == "thread_not_running"
    home.stage.known = None
    assert {agent["reason"] for agent in home.get()["agents"]} == {"agent_unavailable"}
    assert home.post(f"/threads/{thread_id}/run", expect=409) == "agent_unavailable"
    run = home.stored.started()
    asked = home.stored.asked(run)
    path = f"/requests/{asked.id}/decision"
    assert home.post(path, {"sha256": "0" * 64, "allow": True}, expect=409) == "effect_digest_mismatch"
    home.post(path, {"sha256": asked.sha256, "allow": False})
    assert home.post(path, {"sha256": asked.sha256, "allow": True}, expect=409) == "request_not_waiting"
    assert home.say(run.thread_id, "CLOSE", "not allowed here", expect=422) == "invalid_thread_order"
    for bad in ({}, {"agent": "other", "title": "x"}, {"agent": "codex", "title": ""}, {"agent": "codex"}):
        assert home.post("/threads", bad, expect=422) == "invalid_request"
    assert home.post("/threads", {"agent": "codex", "title": "  "}, expect=422) == "invalid_thread_text"
    assert home.post(path, {"sha256": asked.sha256, "allow": "yes"}, expect=422) == "invalid_request"
    assert home.post(f"/threads/{thread_id}/run", {"force": True}, expect=422) == "invalid_request"


def test_the_home_screen_says_what_it_leaves_out_and_what_may_still_run(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    def counts() -> tuple[Any, ...]:
        seen = home.get()
        return (
            *(seen[name] for name in ("running", "may_run", "more_threads", "more_waiting")),
            len(seen["threads"]),
            len(seen["waiting"]),
        )

    soon(lambda: home.app.state.fleet._ready.is_set())
    home.stage.not_gone = {1}  # Nobody can confirm that a program is gone.
    runs = [home.stored.started() for _ in range(3)]
    for run in runs[:2]:
        home.stored.asked(run)
    assert counts() == (3, 0, False, False, 3, 2)
    monkeypatch.setattr(agents, "THREADS", 2)
    monkeypatch.setattr(agents, "WAITING", 1)
    assert counts() == (3, 0, True, True, 2, 1)
    home.stored.end_run(runs[2], "UNKNOWN", "lost")
    assert counts() == (2, 1, True, True, 2, 1)
    home.stored.confirm_gone(runs[2])
    assert counts() == (2, 0, True, True, 2, 1)


def test_a_repeated_message_is_one_message(home: Home) -> None:
    run = home.stored.started()
    order = {"order_id": str(uuid4()), "kind": "MESSAGE", "text": "Go"}
    for _ in range(2):
        home.post(f"/threads/{run.thread_id}/orders", order)
    assert home.stored.sql("SELECT count(*) FROM panestria.agent_thread_order") == [(1,)]


def test_a_message_that_no_program_took_is_not_lost_from_view(home: Home) -> None:
    run = home.stored.started()
    home.say(run.thread_id, text="Are you there?")
    path = f"/threads/{run.thread_id}"
    assert [o["text"] for o in home.get(path)["waiting_orders"]] == ["Are you there?"]
    assert home.get(path)["entries"] == []
    home.stored.end_run(run, "UNKNOWN", "contact_lost")
    page = home.get(path)
    assert page["waiting_orders"] == []
    assert [(e["text"], e["order_state"], e["order_reason"]) for e in page["entries"]] == [
        ("Are you there?", "REFUSED", "run_ended")
    ]


@pytest.mark.parametrize("size", [1, 60_000])
def test_the_history_comes_in_parts_without_a_gap(home: Home, size: int) -> None:
    run = home.stored.started()
    texts = [str(number) + "x" * size for number in range(120)]
    home.stored.record(run, [said(text) for text in texts], "IDLE")
    seen: list[str] = []
    page = home.get(f"/threads/{run.thread_id}")
    parts = 1
    while True:
        assert len(page["entries"]) <= 50
        seen = [entry["event"]["text"] for entry in page["entries"]] + seen
        if page["before"] is None:
            break
        page = home.get(f"/threads/{run.thread_id}?before={page['before']}")
        parts += 1
    assert seen == texts and parts == (3 if size == 1 else 20)
    assert home.get(f"/threads/{run.thread_id}?before=1")["entries"] == []


def test_a_request_of_several_megabytes_does_not_slow_the_home_screen(home: Home) -> None:
    run = home.stored.started()
    big = wish().model_copy(update={"command": "x" * 65_000})
    home.stored.record(run, [ThreadEvent(seq=1, kind="REQUEST", turn_id="t", request=big)], "NEEDS_YOU")
    response = home.client.get("/v1/agents", headers=home.session)
    assert (
        len(response.content) < 2000
        and len(home.get(f"/requests/{response.json()['waiting'][0]['id']}")["request"]["command"]) == 65_000
    )
    assert "xxxx" not in str(home.get(f"/threads/{run.thread_id}"))
