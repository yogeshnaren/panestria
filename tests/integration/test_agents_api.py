"""The home screen's API on real PostgreSQL, with a stand-in program. Only the owner's agents session acts here."""

from __future__ import annotations

import http.client
import json
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import partial
from typing import Any, get_args
from uuid import uuid4

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_agent_threads import FOLDER, ME, Threads, another_project, fleet, said, wish  # noqa: F401
from test_codex_threads import TURN, TURN_STARTS, command, ended, item
from test_fleet import Stage, soon

from panestria import failure_log
from panestria.api.app import Activity, Agents, AppProfile, ScopedBrowser, build_app
from panestria.api.auth import GoalApi
from panestria.api.routes import agents
from panestria.api.sessions import SESSION_SCOPES, BrowserScopes
from panestria.config import Settings
from panestria.contracts.handover import NewHandover
from panestria.contracts.threads import AgentKind, LastWords, ThreadEvent
from panestria.execution.fleet import SAID_CHARS, Fleet, _last_words
from panestria.explanations import explain
from panestria.kernel import handover, threads
from panestria.kernel.errors import KernelDenied
from panestria.kernel.uow import UnitOfWork
from serving_support import served

TOKEN, ORIGIN = "synthetic-loopback-token", "http://127.0.0.1:8765"


class Home:
    def __init__(self, stored: Threads, folder: Any) -> None:
        self.stored, self.stage = stored, Stage(folder)
        self.key_file = folder / "claude-desktop.key"  # Only the tests that need it write it.
        dsn = stored.db.dsn
        self.app: FastAPI = build_app(
            AppProfile(
                Settings(database_url=dsn).validate_profile(),
                GoalApi(TOKEN, ME.owner_id, ME.project_id, dsn),
                (
                    Activity(scope=SESSION_SCOPES),
                    Agents(Fleet(dsn, ME, self.stage), scope=("agents",), handover_key=self.key_file),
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

    def create(self, title: str = "One", folder: str = FOLDER, **kwargs: Any) -> Any:
        body = {"thread_id": str(uuid4()), "agent": "codex", "title": title, "folder": folder}
        return self.post("/threads", body, **kwargs)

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
    thread_id = home.create("Fix the login")["id"]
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
    assert answered["id"] == thread_id and home.get(f"/requests/{waiting['id']}")["state"] == "ALLOWED"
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


def test_the_overview_says_what_each_agent_said_last(home: Home) -> None:
    def says(text: str) -> Any:
        return item("completed", type="agentMessage", text=text)

    long = "\u00e4" * (SAID_CHARS + 1)
    home.stage.script(*TURN_STARTS, ended())
    home.stage.script(*TURN_STARTS, says("First."), says("Then."), command(), ["expect", None], says(long), ended())
    second_turn = json.dumps([*TURN_STARTS, ended()]).replace(TURN, "turn-2")
    home.stage.scripts[1] += json.loads(second_turn)
    soon(lambda: home.app.state.fleet._ready.is_set())
    quiet, talks = home.create("Says nothing")["id"], home.create("Talks")["id"]
    home.post(f"/threads/{quiet}/run")
    home.say(quiet)
    soon(lambda: "TURN_ENDED" in [(e["event"] or {}).get("kind") for e in home.get(f"/threads/{quiet}")["entries"]])
    assert home.get()["running"] == 1 and home.get()["said"] == []
    home.post(f"/threads/{talks}/run")
    home.say(talks)
    soon(lambda: home.get()["said"] == [{"thread_id": talks, "text": "Then.", "shortened": False}])
    (waiting,) = soon(lambda: home.get()["waiting"])
    home.post(
        f"/requests/{waiting['id']}/decision",
        {"sha256": home.get(f"/requests/{waiting['id']}")["sha256"], "allow": False},
    )
    soon(lambda: home.get()["said"] == [{"thread_id": talks, "text": long[:-1], "shortened": True}])
    last = home.get()["said"]
    home.say(talks)  # This turn has no words, so the last ones stay.
    soon(lambda: str(home.get(f"/threads/{talks}")["entries"]).count("TURN_ENDED") == 2)
    assert home.get()["said"] == last
    # The words of ended programs are in their threads, also while such a program is not confirmed as gone.
    home.stage.not_gone.add(1)
    home.say(talks, "CLOSE", "")
    soon(lambda: home.get()["may_run"] == 1)
    soon(lambda: home.get()["said"] == [])
    home.stage.not_gone.clear()
    # A new program has said nothing yet, although its thread goes on.
    home.stage.script(method="thread/resume")
    soon(lambda: home.get(f"/threads/{talks}")["thread"]["can_start"])
    soon(lambda: talks not in home.app.state.fleet._workers)
    home.post(f"/threads/{talks}/run")
    soon(lambda: home.get()["running"] == 2)
    assert home.get()["said"] == []


def test_nothing_that_an_agent_does_takes_the_overview_away(home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    zero = "a\x00b"
    ran = {"command": zero, "aggregatedOutput": zero, "exitCode": 0, "status": "completed"}
    many = [item("completed", type="commandExecution", **{**ran, "command": f"make {n}"}) for n in range(60)]
    words = item("completed", type="agentMessage", text=zero)
    home.stage.script(*TURN_STARTS, words, item("completed", type="commandExecution", **ran), *many, ended())
    shown: list[Any] = []
    record = threads.record

    def watched(uow: Any, actor: Any, run: Any, events: Any, *more: Any, **options: Any) -> Any:
        if any(event.kind == "MESSAGE" for event in events):
            shown.extend(home.app.state.fleet.said())
        return record(uow, actor, run, events, *more, **options)

    monkeypatch.setattr(threads, "record", watched)
    soon(lambda: home.app.state.fleet._ready.is_set())
    thread_id = home.create()["id"]
    home.post(f"/threads/{thread_id}/run")
    home.say(thread_id)
    soon(lambda: home.get(f"/threads/{thread_id}")["thread"]["state"] == "IDLE")
    soon(lambda: home.get(f"/threads/{thread_id}")["thread"]["events"] > 60)
    soon(lambda: home.get()["said"] == [{"thread_id": thread_id, "text": zero, "shortened": False}])
    assert shown == []  # Words are shown only when they are stored.


def test_the_overview_has_only_words_of_its_own_threads(home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    old, mine, other = home.stored.started().thread_id, home.stored.started().thread_id, str(uuid4())
    said = {name: LastWords(thread_id=name, text="Hello", shortened=False) for name in (other, old, mine)}
    monkeypatch.setattr(home.app.state.fleet, "said", lambda: said)
    assert [words["thread_id"] for words in home.get()["said"]] == [mine, old]
    monkeypatch.setattr(agents, "THREADS", 1)  # Then the older one is left out, with its words.
    assert [[one["id"] for one in home.get()["threads"]], home.get()["more_threads"]] == [[mine], True]
    assert [words["thread_id"] for words in home.get()["said"]] == [mine]


@pytest.mark.parametrize(
    ("events", "words"),
    [
        ([], None),
        ([("COMMAND", "make", False)], None),
        ([("MESSAGE", "One", False), ("MESSAGE", "Two", False)], ("Two", False)),
        ([("MESSAGE", "One", False), ("COMMAND", "make", False)], ("One", False)),
        ([("MESSAGE", "One", False), ("MESSAGE", " \n ", False), ("MESSAGE", "", False)], ("One", False)),
        ([("MESSAGE", "One", True)], ("One", True)),
        ([("MESSAGE", "\U0001f600" * 300, False)], ("\U0001f600" * 300, False)),
        ([("MESSAGE", "\U0001f600" * 301, False)], ("\U0001f600" * 300, True)),
    ],
)
def test_the_last_words_are_the_newest_message_with_words(events: Any, words: Any) -> None:
    found = _last_words(
        "t", [ThreadEvent(seq=n, kind=kind, text=text, shortened=cut) for n, (kind, text, cut) in enumerate(events, 1)]
    )
    assert (found and (found.text, found.shortened)) == words


def test_a_thread_works_on_the_project_that_the_owner_named(home: Home) -> None:
    home.stage.script()
    thread = home.create(folder="~/ledger")
    assert thread["folder"] == home.get()["threads"][0]["folder"] == FOLDER
    soon(lambda: home.app.state.fleet._ready.is_set())
    home.post(f"/threads/{thread['id']}/run")
    assert [run.folder for run in soon(lambda: home.stage.runs)] == [FOLDER]


def test_a_new_thread_says_what_its_agent_will_not_see(home: Home) -> None:
    for changes in ((), None, ("src/app.py",), ("a", "b")):  # What the owner has not committed.
        home.stage.open_changes = changes
        made = home.create()
        assert made["open_changes"] == (None if changes is None else list(changes))
        assert made["more_changes"] == (changes == ("a", "b"))
        assert "open_changes" not in home.get(f"/threads/{made['id']}")["thread"]  # They were true at that moment.


def test_a_folder_that_cannot_be_copied_gets_no_thread(home: Home) -> None:
    assert home.create(folder="/home/me/pictures", expect=422) == "agent_project_not_usable"
    assert home.create(folder="", expect=422) == home.create(folder="/" * 4097, expect=422) == "invalid_request"
    assert home.get()["threads"] == []


def _doors(home: Home) -> list[tuple[str, str, Any]]:
    """Every address of the home screen, with a request that would do something."""
    run = home.stored.started()
    asked = home.stored.asked(run)
    idle = home.stored.create(agent="codex", title="Idle")
    order = {"order_id": str(uuid4()), "kind": "MESSAGE", "text": "Go"}
    proposed = str(uuid4())
    with home.stored.db.connect() as c:
        handover.offer(UnitOfWork(c), ME, NewHandover(id=proposed, title="Proposed", text="make test"))
    doors = [
        ("GET", "/v1/agents", None),
        ("GET", f"/v1/agents/threads/{run.thread_id}", None),
        ("GET", f"/v1/agents/requests/{asked.id}", None),
        ("POST", "/v1/agents/threads", {"thread_id": str(uuid4()), "agent": "codex", "title": "x", "folder": FOLDER}),
        ("POST", f"/v1/agents/threads/{idle}/run", {}),
        ("POST", f"/v1/agents/threads/{run.thread_id}/orders", order),
        ("POST", f"/v1/agents/requests/{asked.id}/decision", {"sha256": asked.sha256, "allow": True}),
        ("POST", f"/v1/agents/threads/{idle}/delete-files", {}),
        ("GET", f"/v1/agents/threads/{idle}/changes", None),
        ("POST", f"/v1/agents/threads/{idle}/take-changes", {"tree": "0" * 40}),
        ("GET", f"/v1/agents/handovers/{proposed}", None),
        ("POST", f"/v1/agents/handovers/{proposed}/remove", {}),
    ]
    home.stage.has.add(idle)
    written = {
        (method, route.path)
        for route in (*agents.reads.routes, *agents.changes.routes)
        for method in getattr(route, "methods", ())  # So that a new address cannot be forgotten here.
    }
    assert len(doors) == len(written)
    return doors


def _everything(home: Home) -> list[Any]:
    return [
        home.stored.sql(f"SELECT * FROM panestria.{table} ORDER BY 1,2")
        for table in ("agent_thread", "agent_thread_run", "agent_thread_order")
    ] + [
        home.stored.sql("SELECT id,state,decided_by FROM panestria.agent_thread_request"),
        home.stored.sql("SELECT id,state FROM panestria.agent_handover ORDER BY id"),
        sorted(home.stage.has),
        *home.stage.taken,
    ]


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
    assert home.stage.asked == home.stage.looks == []  # Nobody else makes Panestria look at a folder.
    for method, path, _ in doors:
        if method == "GET":
            assert home.client.get(path, headers=mine).status_code == 200


def test_a_logout_while_it_reads_the_changes_wins(home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    thread_id, works = home.create()["id"], home.stage.changes

    def logged_out(*args: str) -> Any:
        with psycopg.connect(home.stored.db.dsn) as db:
            db.execute("UPDATE panestria.browser_session SET revoked_at=clock_timestamp()")
        return works(*args)

    monkeypatch.setattr(home.stage, "changes", logged_out)
    assert home.get(f"/threads/{thread_id}/changes", expect=401) == "unauthorized"


@pytest.mark.parametrize("door", [3, 5, 6, 7, 9, 11])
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


def test_the_owner_sees_what_an_agent_changed_and_takes_exactly_that(home: Home) -> None:
    thread_id = home.create(title="Fix\n the\tlogin")["id"]
    path = f"/threads/{thread_id}"
    seen = home.get(f"{path}/changes")
    assert seen["thread_id"] == thread_id and seen["count"] == 0 and home.stage.looks == [(thread_id, FOLDER)]
    for wrong in ({}, {"tree": "x" * 40}, {"tree": "0" * 41}, {"tree": seen["tree"], "folder": "/etc"}):
        assert home.post(f"{path}/take-changes", wrong, expect=422) == "invalid_request"
    assert home.post(f"{path}/take-changes", {"tree": "1" * 40}, expect=409) == "agent_changes_moved"
    assert home.stage.taken == []
    taken = home.post(f"{path}/take-changes", {"tree": seen["tree"]})
    assert taken == {"thread_id": thread_id, "branch": "panestria/1", "commit": "1" * 40}
    message = "Fix the login\n\nMade by an AI agent (codex) in Panestria.\n"
    assert home.stage.taken == [(thread_id, FOLDER, message)]


class Slowly:
    """What the stage does with files lasts until `go`. It knows which threads it does that for."""

    def __init__(self, home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
        self.go, self.now, self.most, self.all = threading.Event(), list[str](), 0, list[str]()
        self._lock = threading.Lock()
        for name in ("changes", "take_changes", "delete_files"):
            monkeypatch.setattr(home.stage, name, partial(self._do, getattr(home.stage, name)))

    def _do(self, works: Any, thread_id: str, *args: str) -> Any:
        with self._lock:
            assert thread_id not in self.now
            self.now.append(thread_id)
            self.all.append(thread_id)
            self.most = max(self.most, len(self.now))
        self.go.wait(20)
        with self._lock:
            self.now.remove(thread_id)
        return works(thread_id, *args)


@pytest.mark.parametrize("what", ["look", "take", "delete"])
def test_slow_work_with_files_does_not_keep_the_owner_from_the_rest(
    home: Home, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    ids, slowly = [home.create()["id"] for _ in range(3)], Slowly(home, monkeypatch)

    def ask(number: int) -> Any:
        path = f"/threads/{ids[number % 3]}"
        if what == "look":
            return home.get(f"{path}/changes")["thread_id"]
        if what == "take":
            return home.post(f"{path}/take-changes", {"tree": "0" * 40})["thread_id"]
        return home.post(f"{path}/delete-files")["id"]

    with ThreadPoolExecutor(50) as pool:
        try:
            asked = [pool.submit(ask, number) for number in range(39)]
            soon(lambda: len(slowly.now) == 2)
            assert len(pool.submit(home.get).result(10)["threads"]) == 3
            stranger = pool.submit(home.client.get, f"/v1/agents/threads/{ids[0]}/changes").result(10)
            assert stranger.status_code == 401 and not slowly.go.is_set()
        finally:
            slowly.go.set()
        assert [one.result(20) for one in asked] == ids * 13
    assert slowly.most == 2


def test_a_look_that_nobody_waits_for_any_more_does_not_begin(home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    one, two, slowly = home.create()["id"], home.create()["id"], Slowly(home, monkeypatch)
    with served(home.app) as port, ThreadPoolExecutor(4) as pool:
        try:

            def look(thread_id: str, patience: float) -> int:
                there = http.client.HTTPConnection("127.0.0.1", port, timeout=patience)
                with closing(there):
                    path = f"/v1/agents/threads/{thread_id}/changes"
                    there.request("GET", path, headers={"Authorization": f"Bearer {TOKEN}", "Host": ORIGIN[7:]})
                    answer = there.getresponse()
                    assert answer.status == 200, answer.read()
                    return answer.status

            first = pool.submit(look, one, 20)
            soon(lambda: slowly.now == [one])
            for _ in range(20):  # More than the server takes at once.
                with pytest.raises(TimeoutError):
                    look(one, 0.2)
            other = pool.submit(look, two, 20)
            soon(lambda: slowly.now == [one, two])  # What waits for the first copy keeps no place.
            last = pool.submit(look, one, 20)
        finally:
            slowly.go.set()
        assert first.result(20) == other.result(20) == last.result(20) == 200
    assert slowly.all.count(one) == 2


def test_very_old_work_without_a_project_has_no_changes(home: Home) -> None:
    thread_id = home.create()["id"]
    with psycopg.connect(home.stored.db.dsn) as db:
        db.execute("SET session_replication_role=replica")
        db.execute("UPDATE panestria.agent_thread SET folder=NULL")
    assert home.get(f"/threads/{thread_id}/changes", expect=409) == "agent_copy_missing"
    assert home.stage.looks == []


def test_what_does_not_exist_is_not_found(home: Home) -> None:
    for path in (f"/threads/{uuid4()}", "/threads/x", f"/requests/{uuid4()}"):
        assert home.get(path, expect=404) == "not_found"
    assert home.say(str(uuid4()), expect=404) == "not_found"
    assert home.post(f"/threads/{uuid4()}/run", expect=404) == "not_found"


def test_refusals_say_why(home: Home) -> None:
    thread_id = home.create()["id"]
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
    good = {"thread_id": str(uuid4()), "agent": "codex", "title": "x"}
    for bad in ({}, good | {"agent": "other"}, good | {"title": ""}, good | {"thread_id": "x"}, good | {"more": 1}):
        assert home.post("/threads", bad, expect=422) == "invalid_request"
    assert home.create("  ", expect=422) == "invalid_thread_text"
    assert home.say(run.thread_id, text="人" * 21_800)
    assert home.say(run.thread_id, text="人" * 21_900, expect=413) == "body_too_large"
    assert home.say(run.thread_id, text="x" * 32_768) and home.say(run.thread_id, text="x" * 32_769, expect=422)
    for code in ("body_too_large", "thread_policy_changed", "agent_unavailable", "effect_digest_mismatch"):
        assert explain(code)
    assert home.post(path, {"sha256": asked.sha256, "allow": "yes"}, expect=422) == "invalid_request"
    assert home.post(f"/threads/{thread_id}/run", {"force": True}, expect=422) == "invalid_request"
    assert home.post(f"/threads/{thread_id}/delete-files", {"force": True}, expect=422) == "invalid_request"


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
    other = another_project(home.stored)
    theirs = home.stored.create(agent="codex", title="x", actor=other)
    home.stored.begin_run(theirs, agent_version="1", actor=other)
    assert counts() == (3, 0, False, False, 3, 2)
    assert home.get(f"/threads/{theirs}", expect=404) == "not_found"
    monkeypatch.setattr(agents, "THREADS", 3)
    monkeypatch.setattr(agents, "WAITING", 2)
    assert counts() == (3, 0, False, False, 3, 2)  # Exactly as many as fit.
    monkeypatch.setattr(agents, "THREADS", 2)
    monkeypatch.setattr(agents, "WAITING", 1)
    assert counts() == (3, 0, True, True, 2, 1)
    home.stored.end_run(runs[2], "UNKNOWN", "lost")
    assert counts() == (2, 1, True, True, 2, 1)
    home.stored.confirm_gone(runs[2])
    assert counts() == (2, 0, True, True, 2, 1)


def test_what_is_sent_twice_counts_once(home: Home) -> None:
    new = {"thread_id": str(uuid4()), "agent": "codex", "title": "One", "folder": FOLDER}
    assert home.post("/threads", new) == home.post("/threads", new)
    assert home.post("/threads", new | {"title": "Two"}, expect=409) == "idempotency_conflict"
    run = home.stored.started()
    order = {"order_id": str(uuid4()), "kind": "MESSAGE", "text": "Go"}
    path = f"/threads/{run.thread_id}"
    for _ in range(2):
        home.post(path + "/orders", order)
    assert home.stored.sql("SELECT count(*) FROM panestria.agent_thread_order") == [(1,)]
    assert len(home.get()["threads"]) == 2
    # The page finds its message by the id, wherever it is.
    assert [waiting["id"] for waiting in home.get(path)["waiting_orders"]] == [order["order_id"]]
    home.stored.end_run(run, "UNKNOWN", "contact_lost")
    home.post(path + "/orders", order)
    (entry,) = home.get(path)["entries"]
    assert (entry["order_id"], entry["order_state"]) == (order["order_id"], "REFUSED")


def test_an_order_and_an_answer_reach_the_program_at_once(home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    woken: list[str] = []
    monkeypatch.setattr(home.app.state.fleet, "wake", woken.append)
    run = home.stored.started()
    home.say(run.thread_id)
    asked = home.stored.asked(run)
    home.post(f"/requests/{asked.id}/decision", {"sha256": asked.sha256, "allow": True})
    assert woken == [run.thread_id] * 2


def test_an_agent_that_cannot_be_checked_does_not_hide_the_others(home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    written: list[str] = []
    fault: list[Exception] = [PermissionError(13, "/private/path", "/private/path")]

    def version(agent: str) -> str:
        if agent == "codex":
            raise fault[0]
        return "1"

    monkeypatch.setattr(home.stage, "version", version)
    monkeypatch.setattr(failure_log, "_written", {})
    monkeypatch.setattr(failure_log, "_to_stderr", written.append)
    for _ in range(3):
        assert {agent["agent"]: agent["reason"] for agent in home.get()["agents"]} == {
            name: "agent_unavailable" if name == "codex" else "" for name in get_args(AgentKind)
        }
    thread_id = home.create()["id"]
    soon(lambda: home.app.state.fleet._ready.is_set())
    assert home.post(f"/threads/{thread_id}/run", expect=409) == "agent_unavailable"
    fault[0] = KeyError("/private/path")
    home.get(), home.get()
    # A reason that the launcher gives itself is told as it is, and needs no line.
    fault[0] = KernelDenied("fleet_full")
    assert next(agent for agent in home.get()["agents"] if agent["agent"] == "codex")["reason"] == "fleet_full"
    assert home.post(f"/threads/{thread_id}/run", expect=409) == "fleet_full"
    failure_log.report("last", RuntimeError())
    soon(lambda: '"last"' in written[-1])
    lines = [json.loads(line) for line in written[:-1]]
    assert [(line["event"], line["agent"], line["error"], line.get("errno")) for line in lines] == [
        ("agent_check_failed", "codex", "builtins.PermissionError", "EACCES"),
        ("agent_check_failed", "codex", "builtins.KeyError", None),
    ]
    assert lines[1]["at"][-2].startswith("panestria/execution/fleet.py:") and "/private/path" not in "".join(written)


def test_the_programs_end_with_the_server(fleet: Threads, tmp_path: Any) -> None:  # noqa: F811
    home = Home(fleet, tmp_path)
    home.stage.script(["expect", None])
    with home.client:
        home.session = home.pair()
        soon(lambda: home.app.state.fleet._ready.is_set())
        thread_id = home.create()["id"]
        home.post(f"/threads/{thread_id}/run")
        soon(lambda: home.stage.programs and home.get()["threads"][0]["state"] == "IDLE")
        (program,) = home.stage.programs.values()
        assert program._process.poll() is None
    assert program._process.poll() is not None
    assert fleet.sql("SELECT count(*) FROM panestria.agent_thread_run WHERE gone_at IS NULL") == [(0,)]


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


@pytest.mark.parametrize(("size", "count", "in_parts"), [(1, 120, 3), (1, 51, 2), (60_000, 120, 20)])
def test_the_history_comes_in_parts_without_a_gap(home: Home, size: int, count: int, in_parts: int) -> None:
    run = home.stored.started()
    texts = [str(number) + "x" * size for number in range(count)]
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
    assert seen == texts and parts == in_parts
    assert home.get(f"/threads/{run.thread_id}?before=1")["entries"] == []
    for bad in ("0", "-1", str(2**63), "x"):
        home.get(f"/threads/{run.thread_id}?before={bad}", expect=422)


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


def test_the_files_of_a_thread_can_be_deleted(home: Home) -> None:
    home.stage.script()
    thread_id = home.create()["id"]
    path = f"/threads/{thread_id}"
    assert home.get(path)["files"] is None  # No program has run yet.
    home.post(f"{path}/run")
    soon(lambda: home.get(path)["thread"]["state"] == "IDLE")
    assert home.get(path)["files"] == "HERE"
    assert home.post(f"{path}/delete-files", expect=409) == "thread_already_running"
    home.say(thread_id, "CLOSE", "")
    soon(lambda: home.get(path)["thread"]["can_start"])

    before = home.get(path)
    strange = home.client.post(f"/v1/agents{path}/delete-files", json={}, headers={"Origin": ORIGIN})
    assert strange.status_code == 403 and home.get(path)["files"] == "HERE"
    assert home.post(f"/threads/{uuid4()}/delete-files", expect=404) == "not_found"
    home.post(f"{path}/delete-files")
    after = home.get(path)
    assert after["files"] == "GONE" and after["entries"] == before["entries"]

    home.stage.files = lambda _thread: "PART"  # type: ignore[method-assign]
    assert home.get(path)["files"] == "PART"


def test_work_whose_agent_never_began_can_start_again_without_its_files(home: Home) -> None:
    home.stage.broken = True
    thread_id = home.create()["id"]
    path = f"/threads/{thread_id}"
    home.post(f"{path}/run")
    soon(lambda: home.get(path)["thread"]["can_start"])
    home.stage.files = lambda _thread: "PART"  # type: ignore[method-assign]
    assert home.get(path)["files"] == "HERE"
    home.stage.files = lambda _thread: None  # type: ignore[method-assign]
    assert home.get(path)["files"] is None
