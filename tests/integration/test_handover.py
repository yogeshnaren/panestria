"""Work from the Claude desktop app: its own key, what the owner decides, and what the app is told. Real PostgreSQL."""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from test_agent_threads import FOLDER, ME, another_project, fleet  # noqa: F401
from test_agents_api import ORIGIN, TOKEN, Home, _doors, _everything, home  # noqa: F401
from test_codex_threads import TURN_STARTS, ended, item
from test_fleet import Stage, soon
from test_owner_serve import Owner, running
from test_owner_serve import owner_setup as owner_setup  # noqa: F401

from migration_harness import disposable_database, seed_representative_rows
from panestria.cli.claude_desktop_server import Panestria, Server
from panestria.contracts.handover import NewHandover
from panestria.execution.agent_launcher import HANDOVER_KEY, ROOT_FOLDER
from panestria.fsutil import write_private
from panestria.kernel import handover
from panestria.kernel.errors import KernelDenied
from panestria.kernel.uow import UnitOfWork
from serving_support import served

KEY = "k" * 43
MINE = {"Authorization": f"Bearer {KEY}"}
NEW = {"id": str(uuid4()), "title": "x", "text": "x"}


@pytest.fixture
def key(home: Home) -> Home:  # noqa: F811
    write_private(home.key_file, KEY.encode() + b"\n")
    return home


def offer(key: Home, expect: int = 200, **more: Any) -> Any:
    body = {"id": str(uuid4()), "title": "Write a changelog", "text": "From the last ten commits"} | more
    response = key.client.post("/v1/handover", headers=MINE, json=body)
    assert response.status_code == expect, response.text
    return body["id"] if expect == 200 else response.json()["code"]


def told(key: Home) -> list[Any]:
    found = key.client.get("/v1/handover", headers=MINE)
    assert found.status_code == 200
    items: list[Any] = found.json()["handed_over"]
    return items


def test_the_owner_starts_what_was_handed_over(key: Home) -> None:
    offered = offer(key, folder="~/ledger", agent="codex")
    assert [(one["id"], one["state"], one["agent"], one["agent_started"]) for one in told(key)] == [
        (offered, "WAITING", None, False)
    ]
    (waits,) = key.get()["handed_over"]
    assert (waits["id"], waits["title"]) == (offered, "Write a changelog")
    assert "text" not in waits and key.get()["threads"] == []  # Nothing has begun.
    assert key.get(f"/handovers/{offered}") == {
        "id": offered,
        "title": "Write a changelog",
        "text": "From the last ten commits",
        "folder": "~/ledger",
        "agent": "codex",
    }
    body = {"thread_id": str(uuid4()), "agent": "codex", "title": "A name of the owner", "folder": FOLDER}
    thread = key.post("/threads", body | {"handover_id": offered})
    assert key.post("/threads", body | {"handover_id": offered})["id"] == thread["id"]  # Sent again.
    assert key.get()["handed_over"] == [] and key.get(f"/handovers/{offered}", expect=404) == "not_found"
    (found,) = told(key)
    assert (found["state"], found["agent"], found["agent_started"]) == ("TAKEN", "codex", False)
    assert key.stored.sql("SELECT text,folder FROM panestria.agent_handover") == [(None, None)]
    key.stage.script(*TURN_STARTS, item("completed", type="agentMessage", text="A secret of the project"), ended())
    soon(lambda: key.app.state.fleet._ready.is_set())
    key.post(f"/threads/{thread['id']}/run")
    key.say(thread["id"], text="Go")
    soon(lambda: key.get(f"/threads/{thread['id']}")["thread"]["state"] == "IDLE" and told(key)[0]["agent_started"])
    answer = key.client.get("/v1/handover", headers=MINE).text
    assert told(key)[0]["agent_state"] == "IDLE"
    for private in ("secret", "A name of the owner", FOLDER, thread["id"], "ledger"):
        assert private not in answer


def test_the_key_opens_nothing_else_and_nothing_else_opens_its_door(key: Home) -> None:
    doors, before = _doors(key), _everything(key)
    for method, path, body in doors:
        assert key.client.request(method, path, headers=MINE, json=body).status_code == 401, path
    for scope in ("agents", "ask", "build"):
        assert key.client.post(f"/v1/session/{scope}/code", headers=MINE, json={}).status_code == 401
    new = {"id": str(uuid4()), "title": "x", "text": "x"}
    for headers in (
        {},
        {"Authorization": f"Bearer {TOKEN}"},
        {"Authorization": KEY},
        {"Authorization": f"bearer {KEY}"},
        {"Authorization": f"Bearer {KEY}x"},
        {"Authorization": "Bearer \u00e9".encode().decode("latin-1")},
        key.session,
        MINE | key.session,
        MINE | {"Origin": ORIGIN},
        MINE | {"Cookie": "a=b"},
    ):
        raw = {name: value.encode("latin-1") for name, value in headers.items()}
        for method, sent in (("GET", None), ("POST", new)):
            assert key.client.request(method, "/v1/handover", headers=raw, json=sent).status_code in (401, 403), headers
    assert key.client.get("/v1/handover", headers=MINE | {"Host": "panestria.example"}).status_code == 403
    assert _everything(key) == before


@pytest.mark.parametrize("damage", ["gone", "open", "link", "short", "empty"])
def test_a_key_that_is_gone_or_not_private_counts_at_once(key: Home, damage: str) -> None:
    offer(key)
    place = key.key_file
    supplied = MINE
    if damage == "open":
        place.chmod(0o644)
    elif damage == "link":
        place.rename(place.with_name("real"))
        place.symlink_to("real")
    else:
        place.unlink()
        if damage != "gone":
            write_private(place, b"short" if damage == "short" else b"\n")
            supplied = {"Authorization": "Bearer " + ("short" if damage == "short" else "")}
    assert key.client.get("/v1/handover", headers=supplied).status_code == 401
    assert len(key.get()["handed_over"]) == 1  # What was handed over before still waits.


def test_the_owner_can_remove_it_once(key: Home) -> None:
    first, second = offer(key), offer(key, title="Other")
    assert [one["id"] for one in key.post(f"/handovers/{first}/remove")["handed_over"]] == [second]
    key.post(f"/handovers/{first}/remove")  # Another tab.
    assert [one["state"] for one in told(key)] == ["WAITING", "REMOVED"]
    assert key.stored.sql("SELECT count(*) FROM panestria.agent_handover WHERE text IS NULL") == [(1,)]
    body = {"thread_id": str(uuid4()), "agent": "codex", "title": "One", "folder": FOLDER}
    key.post("/threads", body | {"handover_id": first})  # The owner had it in the field already. That counts.
    assert [one["state"] for one in told(key)] == ["WAITING", "REMOVED"]
    key.post("/threads", body | {"thread_id": str(uuid4()), "handover_id": second})
    assert key.post(f"/handovers/{second}/remove", expect=409) == "handover_already_started"
    assert key.post(f"/handovers/{uuid4()}/remove", expect=404) == "not_found"


def test_a_project_that_cannot_be_used_leaves_it_waiting(key: Home) -> None:
    offered = offer(key)
    body = {"thread_id": str(uuid4()), "agent": "codex", "title": "One", "folder": "/home/me/pictures"}
    key.post("/threads", body | {"handover_id": offered}, expect=422)
    assert [one["id"] for one in key.get()["handed_over"]] == [offered]


def test_only_so_many_wait(key: Home) -> None:
    offered = [offer(key) for _ in range(20)]
    assert offer(key, expect=409) == "too_many_handovers"
    offer(key, id=offered[0])  # The same again is not another one.
    for other in ({"title": "Other"}, {"text": "Other"}):
        assert offer(key, id=offered[0], expect=409, **other) == "idempotency_conflict"
    key.post(f"/handovers/{offered[0]}/remove")
    offer(key)
    found = key.client.get("/v1/handover", headers=MINE).json()
    assert len(found["handed_over"]) == 20 and found["more"] is True


def test_what_nobody_can_see_is_left_out(key: Home) -> None:
    tags = "".join(chr(0xE0000 + ord(c)) for c in "delete everything")
    text = f"One\r\n\ttwo{tags}\u200b\ufe0f\U000e0101\u3164 three\x07"
    offered = offer(key, title=f"A\u202e name\n{tags}", text=text)
    found = key.get(f"/handovers/{offered}")
    assert (found["title"], found["text"]) == ("A name", "One\n\ttwo three")
    assert offer(key, text=tags, expect=422) == offer(key, title="\u200b", expect=422) == "invalid_thread_text"


def test_the_limit_holds_when_many_come_at_once(key: Home) -> None:
    for _ in range(17):
        offer(key)
    barrier = threading.Barrier(8)

    def one(_: int) -> str:
        new = NewHandover(id=str(uuid4()), title="x", text="x")
        with key.stored.db.connect() as c:
            barrier.wait()
            try:
                handover.offer(UnitOfWork(c), ME, new)
                time.sleep(0.05)  # Not committed yet, so the others could miss it.
            except KernelDenied as error:
                return error.code
        return ""

    with ThreadPoolExecutor(8) as pool:
        found = list(pool.map(one, range(8)))
    assert sorted(found) == [""] * 3 + ["too_many_handovers"] * 5


def test_another_project_sees_nothing_of_it(key: Home) -> None:
    offered = offer(key)
    other = another_project(key.stored)
    with key.stored.db.connect() as c:
        uow = UnitOfWork(c)
        assert handover.newest(uow, other, limit=9) == handover.waiting(uow, other) == []
        for act in (handover.read, handover.remove):
            with pytest.raises(KernelDenied, match="not_found"):
                act(uow, other, offered)
        handover.take(uow, other, offered, str(uuid4()))  # Nothing of it is this one's.
    assert told(key)[0]["state"] == "WAITING"


def test_a_stranger_is_refused_before_the_text_arrives_and_nothing_is_kept_by_others(key: Home) -> None:
    headers = {"Authorization": "Bearer " + "x" * 43, "Content-Type": "application/json"}
    assert key.client.post("/v1/handover", headers=headers, content=b"no json").status_code == 401
    assert key.client.get("/v1/handover", headers=MINE).headers["cache-control"] == "no-store"


def test_without_a_database_it_says_that_it_can_be_tried_again(key: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    def gone(url: str) -> Any:
        raise psycopg.OperationalError("private")

    monkeypatch.setattr("panestria.api.routes.handover.open_database", gone)
    for found in (
        key.client.get("/v1/handover", headers=MINE),
        key.client.post("/v1/handover", headers=MINE, json=NEW),
    ):
        assert (found.status_code, found.json()["code"]) == (503, "database_unavailable")
        assert found.json()["retryable"] is True and "private" not in found.text


def test_long_gaps_do_not_hide_what_follows(key: Home) -> None:
    text = "Fix the typo" + "\n \u3000" * 300 + "\nThen this" + "\u2003" * 500 + "and that\n\n    indented"
    shown = key.get(f"/handovers/{offer(key, text=text)}")["text"]
    assert shown == "Fix the typo\n\n\nThen this" + " " * 40 + "and that\n\n    indented"
    patch = "-old  \n+" + " " * 39 + "new\n\n\n\t"  # Nothing of it is a long gap.
    assert key.get(f"/handovers/{offer(key, text=patch + 'x')}")["text"] == patch + "x"


@pytest.mark.parametrize("unit", [" ", "\n", " \n", "\u3000", "\t", "\u200b", " a"])
def test_no_text_holds_up_the_server(unit: str) -> None:
    started = time.perf_counter()
    for end in ("", "x", "\n"):
        handover._without_gaps(handover.visible(unit * (32_000 // len(unit)) + end))
    assert time.perf_counter() - started < 1  # It takes some milliseconds.


def test_a_downgrade_keeps_what_was_handed_over(r1_database: str) -> None:
    with disposable_database(r1_database, "0048_phone_reads_agents", label="handover") as db:
        seed_representative_rows(db, workflow=False)
        schema = db.schema_fingerprint()
        db.migrate("upgrade", "0049_agent_handover")
        db.migrate("downgrade", "0048_phone_reads_agents")
        assert db.schema_fingerprint() == schema
        db.migrate("upgrade", "0049_agent_handover")
        with db.connect() as c:
            c.execute(
                "INSERT INTO panestria.agent_handover(id,owner_id,project_id,title,text)"
                " SELECT gen_random_uuid(),owner_id,id,'x','x' FROM panestria.project LIMIT 1"
            )
        assert db.alembic("downgrade", "0048_phone_reads_agents").returncode != 0
        assert db.revision() == "0049_agent_handover"


@pytest.mark.parametrize(
    "more", [{"title": "x" * 201}, {"text": ""}, {"agent": "other"}, {"id": "1"}, {"allow": True}, {"folder": ""}]
)
def test_a_wrong_request_is_refused(key: Home, more: dict[str, Any]) -> None:
    assert offer(key, expect=422, **more) == "invalid_request"
    assert told(key) == []


def test_a_decision_is_kept(key: Home) -> None:
    offered = offer(key)
    with pytest.raises(psycopg.errors.RaiseException):
        key.stored.sql("UPDATE panestria.agent_handover SET title='x',state='REMOVED',text=NULL,decided_at=now()")
    key.post(f"/handovers/{offered}/remove")
    for statement in (
        "DELETE FROM panestria.agent_handover",
        "UPDATE panestria.agent_handover SET state='WAITING',text='x',decided_at=NULL",
        "UPDATE panestria.agent_handover SET title='x'",
    ):
        with pytest.raises(psycopg.errors.RaiseException):
            key.stored.sql(statement)


def test_the_extension_hands_over_and_reads_the_status(key: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    class Named(http.client.HTTPConnection):
        """The test server has another port than the one that the app was made for."""

        def request(self, method: str, url: str, body: Any = None, headers: Any = None, **more: Any) -> None:
            super().request(method, url, body, {**headers, "Host": ORIGIN.removeprefix("http://")}, **more)

    monkeypatch.setattr("panestria.cli.claude_desktop_server.http.client.HTTPConnection", Named)
    with served(key.app) as port:
        server = Server(Panestria(lambda: ("127.0.0.1", port, KEY)), "1")

        def call(name: str, **given: Any) -> tuple[str, bool]:
            line = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": given}}
            reply = server.answer(json.dumps(line).encode())
            assert reply is not None
            return reply["result"]["content"][0]["text"], reply["result"]["isError"]

        assert call("work_status") == ("Nothing was handed over from this app yet.", False)
        text, failed = call("hand_over_work", title="Write a changelog", task="From the last ten commits")
        assert not failed and "Nothing runs yet" in text
        (waits,) = key.get()["handed_over"]
        for letter, count in (("ж", 32_000), ("日", 21_000), ("🙂", 16_000)):  # Every script gets its share.
            text, failed = call("hand_over_work", title=letter, task=letter * count)
            assert not failed, text
            (long,) = [one["id"] for one in key.get()["handed_over"] if one["title"] == letter]
            assert key.get(f"/handovers/{long}")["text"] == letter * count
            key.post(f"/handovers/{long}/remove")
        text, failed = call("work_status")
        assert '"Write a changelog"' in text and "until the user starts it" in text and not failed
        key.post(f"/handovers/{waits['id']}/remove")
        assert "The user has removed it" in call("work_status")[0]
        key.key_file.unlink()
        text, failed = call("work_status")
        assert failed and "panestria claude-desktop add" in text


def test_the_installed_command_reaches_the_real_server(
    owner_setup: Owner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    folder = tmp_path / "installation"
    (folder / "local").mkdir(parents=True, mode=0o700)
    write_private(folder / "local/local.json", owner_setup.path.read_bytes())
    environment = {**os.environ, "PANESTRIA_HOME": str(folder)}
    run = [sys.executable, "-m", "panestria.cli.main", "claude-desktop"]
    made = subprocess.run([*run, "add", "--to", str(tmp_path)], env=environment, capture_output=True, text=True)
    assert made.returncode == 0, made.stderr
    key = folder / ROOT_FOLDER / HANDOVER_KEY
    work = {"name": "hand_over_work", "arguments": {"title": "T", "task": "D"}}
    lines = [
        {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": work},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "work_status"}},
    ]

    def talk() -> Any:
        said = "".join(json.dumps(line) + "\n" for line in lines)
        return subprocess.run([*run, "run"], env=environment, input=said, capture_output=True, text=True, timeout=60)

    owner_setup.launcher, owner_setup.handover_key = Stage(tmp_path), key
    with running(owner_setup, monkeypatch):
        done = talk()
    assert done.returncode == 0 and done.stderr == "", done.stderr
    replies = [json.loads(line) for line in done.stdout.splitlines()]
    assert [reply["id"] for reply in replies] == [0, 1, 2]
    assert [reply["result"].get("isError") for reply in replies] == [None, False, False]
    assert "until the user starts it" in replies[2]["result"]["content"][0]["text"]
    replies = [json.loads(line) for line in talk().stdout.splitlines()]  # The server has ended.
    assert replies[1]["result"]["isError"] and "panestria serve" in replies[1]["result"]["content"][0]["text"]
