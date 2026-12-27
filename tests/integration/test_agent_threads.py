"""Agent threads in PostgreSQL: nothing is sent twice, an old program cannot write, and only the owner answers."""

from __future__ import annotations

import threading
import time
from typing import Any
from uuid import uuid4

import psycopg
import pytest

from migration_harness import (
    OWNER,
    PROJECT,
    MigrationDatabase,
    disposable_database,
    migrated_copy,
    seed_representative_rows,
    upgrade_from_previous_head,
)
from panestria.contracts.policy import AutonomyAxis, PolicyContext, PrivacyAxis, TrustAxis
from panestria.contracts.threads import MESSAGE_CHARS, FileChange, ThreadEvent, ThreadRequest
from panestria.kernel import threads
from panestria.kernel.errors import KernelDenied
from panestria.kernel.goals import Actor
from panestria.kernel.repositories.policy import insert_revision, lock_project
from panestria.kernel.uow import UnitOfWork

ME = Actor(OWNER, PROJECT)
BEFORE, REVISION = "0045_memory_purge", "0046_agent_threads"
WITH_FOLDER, FOLDER = "0047_agent_thread_folder", "/home/me/ledger"
ACTIONS = ["read", "edit", "tool-install", "external-send", "spend", "merge", "delete", "policy-change"]
STRANGER = Actor(str(uuid4()), PROJECT)


class Threads:
    """One transaction for each call, as the program that holds the threads does it."""

    def __init__(self, db: MigrationDatabase) -> None:
        self.db = db

    def __getattr__(self, name: str) -> Any:
        def call(*args: Any, actor: Actor = ME, **kwargs: Any) -> Any:
            with self.db.connect() as c:
                return getattr(threads, name)(UnitOfWork(c), actor, *args, **kwargs)

        return call

    def create(self, *, folder: str = FOLDER, **kwargs: Any) -> str:
        return str(self.__getattr__("create")(folder=folder, **kwargs))

    def waiting(self) -> list[Any]:
        return [self.request(found.id) for found in self.waiting_requests()]

    def started(self, agent: str = "codex") -> threads.ThreadRun:
        return self.begin_run(self.create(agent=agent, title="Fix the login"), agent_version="0.163.0")

    def sql(self, query: str, *params: object) -> list[tuple[Any, ...]]:
        with self.db.connect() as c:
            done = c.execute(query, params)
            return done.fetchall() if done.description else []

    def asked(self, run: threads.ThreadRun, number: str = "1", **kwargs: Any) -> Any:
        self.record(run, [ThreadEvent(seq=1, kind="REQUEST", turn_id="t", request=wish(number))], "NEEDS_YOU", **kwargs)
        return next((r for r in self.waiting() if r.request.request_id == number), None)


def configure_policy(uow: UnitOfWork, actor: Actor, version: int = 1) -> None:
    policy = PolicyContext(
        owner_id=actor.owner_id,
        project_id=actor.project_id,
        version=version,
        trust=TrustAxis(
            version=1, profile="PERSONAL_SANDBOX", allowed_actions=ACTIONS, runtime_certificate_sha256="ab" * 32
        ),
        privacy=PrivacyAxis(version=1, cloud_destinations=[], allow_private_cloud=False),
        autonomy=AutonomyAxis(version=1, actions={action: "approve-first" for action in ACTIONS}),
    )
    insert_revision(uow, policy)


def another_project(fleet: Threads) -> Actor:
    """Of the same owner, and complete: with a policy."""
    other = Actor(OWNER, str(uuid4()))
    with fleet.db.connect() as c:
        c.execute("INSERT INTO panestria.project(id,owner_id) VALUES (%s,%s)", (other.project_id, OWNER))
        configure_policy(UnitOfWork(c), other)
    return other


@pytest.fixture
def fleet(r1_database: str) -> Any:
    with migrated_copy(r1_database, "agent_threads") as db:
        seed_representative_rows(db)
        with db.connect() as c:
            configure_policy(UnitOfWork(c), ME)
        yield Threads(db)


def wish(number: str = "1", command: str = "make test") -> ThreadRequest:
    return ThreadRequest(
        request_id=number,
        thread_id="v",
        turn_id="t",
        item_id="i",
        kind="COMMAND",
        command=command,
        folder="/p",
        can_leave_agent_sandbox=True,
    )


def said(text: str) -> ThreadEvent:
    return ThreadEvent(seq=1, kind="MESSAGE", turn_id="t", text=text)


ENDED = ThreadEvent(seq=2, kind="TURN_ENDED", turn_id="t", result="DONE")


def denied(code: str) -> Any:
    return pytest.raises(KernelDenied, match=f"^{code}$")


def test_a_thread_keeps_its_whole_history_over_two_runs(fleet: Threads) -> None:
    run = fleet.started()
    fleet.opened(run, "vendor-1")
    first, second = str(uuid4()), str(uuid4())
    fleet.order(run.thread_id, order_id=first, kind="MESSAGE", text="Please fix it")
    assert fleet.take_order(run) == threads.Order(first, "MESSAGE", "Please fix it")
    fleet.settle_order(run, first)
    fleet.record(run, [said("Done."), ENDED], "IDLE")
    fleet.end_run(run, "CLOSED", "closed_by_owner")
    fleet.confirm_gone(run)

    again = fleet.begin_run(run.thread_id, agent_version="0.163.0")
    assert (again.number, again.vendor_thread_id) == (2, "vendor-1")
    fleet.opened(again, "vendor-1")
    fleet.order(run.thread_id, order_id=second, kind="MESSAGE", text="And the tests")
    fleet.take_order(again)
    entries = fleet.history(run.thread_id)
    assert [(e.seq, e.run, e.text or e.event.text, e.order_state) for e in entries] == [
        (1, 1, "Please fix it", "DONE"),
        (2, 1, "Done.", None),
        (3, 1, "", None),
        (4, 2, "And the tests", "TAKEN"),
    ]
    assert [e.seq for e in fleet.history(run.thread_id, after=1, limit=2)] == [2, 3]


@pytest.mark.parametrize("text", ["\x00 nul", "\u202e right to left", "🚢" * 20_000, '"}\n\\'])
def test_every_text_of_an_agent_is_stored_as_it_was(fleet: Threads, text: str) -> None:
    run = fleet.started()
    request = wish(command=text)
    fleet.record(run, [said(text), ThreadEvent(seq=2, kind="REQUEST", request=request)], "NEEDS_YOU")
    assert fleet.history(run.thread_id)[0].event == said(text)
    (waiting,) = fleet.waiting()
    assert waiting.request == request and waiting.sha256 == request.sha256()


def test_a_request_to_change_files_is_stored_whole(fleet: Threads) -> None:
    change = FileChange(path="a", change="add", diff="+x", replaces_a_file=True, outside_the_project=True)
    asked = wish().model_copy(update={"kind": "FILES", "command": "", "folder": "", "files": (change,)})
    fleet.record(fleet.started(), [ThreadEvent(seq=1, kind="REQUEST", request=asked)], "NEEDS_YOU")
    assert fleet.waiting()[0].request == asked


def test_what_the_owner_cannot_send(fleet: Threads) -> None:
    run = fleet.started()
    for kind, text in (("MESSAGE", ""), ("STEER", ""), ("INTERRUPT", "x"), ("CLOSE", "x")):
        with denied("invalid_thread_order"):
            fleet.order(run.thread_id, order_id=str(uuid4()), kind=kind, text=text)
    for text in ("a\x00b", "\ud800", " \n ", "x" * (MESSAGE_CHARS + 1)):
        with denied("invalid_thread_text"):
            fleet.order(run.thread_id, order_id=str(uuid4()), kind="MESSAGE", text=text)
    for title in ("", "  ", "x" * 201, "a\x00"):
        with denied("invalid_thread_text"):
            fleet.create(agent="codex", title=title)
    for folder in ("", " ", "/a\x00", "/\udce9", "/" + "x" * 4096):
        with denied("invalid_thread_text"):
            fleet.create(agent="codex", title="One", folder=folder)
    assert fleet.threads(limit=10)[0].id == run.thread_id and len(fleet.threads(limit=10)) == 1


def test_the_same_thread_twice_is_one_thread(fleet: Threads) -> None:
    identity, other = str(uuid4()), another_project(fleet)
    for spelling, title in ((identity, "One"), (identity, "One"), (identity.upper(), " One ")):
        assert fleet.create(agent="codex", title=title, thread_id=spelling) == identity
    # Whoever asks for anything else with this id does not get a thread that is not theirs.
    for change in ({"title": "Two"}, {"agent": "cursor"}, {"actor": other}, {"folder": "/home/me/other"}):
        with denied("idempotency_conflict"):
            fleet.create(**{"agent": "codex", "title": "One", "thread_id": identity} | change)
    assert fleet.sql("SELECT agent,title,project_id::text FROM panestria.agent_thread WHERE id=%s", identity) == [
        ("codex", "One", ME.project_id)
    ]
    with denied("not_found"):
        fleet.thread(identity, actor=other)
    with denied("not_found"):
        fleet.create(agent="codex", title="One", thread_id="no id")


def test_the_same_order_twice_is_one_order(fleet: Threads) -> None:
    run, identity = fleet.started(), str(uuid4())
    for _ in range(2):
        fleet.order(run.thread_id, order_id=identity, kind="MESSAGE", text="Go")
    with denied("idempotency_conflict"):
        fleet.order(run.thread_id, order_id=identity, kind="MESSAGE", text="Stop")
    with denied("idempotency_conflict"):
        fleet.order(fleet.started().thread_id, order_id=identity, kind="MESSAGE", text="Go")
    fleet.order(run.thread_id.upper(), order_id=f"urn:uuid:{identity}", kind="MESSAGE", text="Go")
    assert fleet.take_order(run) is not None and fleet.take_order(run) is None
    fleet.order(run.thread_id, order_id=identity, kind="MESSAGE", text="Go")
    assert fleet.take_order(run) is None


@pytest.mark.parametrize("stop", ["INTERRUPT", "CLOSE"])
def test_a_stop_also_stops_what_waited_before_it(fleet: Threads, stop: str) -> None:
    run = fleet.started()
    allowed, open_one = fleet.asked(run, "1"), fleet.asked(run, "2")
    fleet.decide(allowed.id, sha256=allowed.sha256, allow=True)
    for kind, text in (("MESSAGE", "1"), ("STEER", "2"), (stop, ""), ("MESSAGE", "3"), ("STEER", "4")):
        fleet.order(run.thread_id, order_id=str(uuid4()), kind=kind, text=text)
    assert [order.kind for order in fleet.waiting_orders(run.thread_id)] == [
        *("MESSAGE", "STEER", stop, "MESSAGE", "STEER")
    ]
    taken = fleet.take_order(run)
    assert taken.kind == stop
    assert taken.answers == tuple(threads.Answer(r.request.request_id, r.sha256, False) for r in (allowed, open_one))
    assert fleet.waiting() == [] and fleet.take_answers(run) == []
    for request in (allowed, open_one):
        with denied("request_not_waiting"):
            fleet.decide(request.id, sha256=request.sha256, allow=True)
    assert [fleet.take_order(run).text for _ in range(2)] == ["3", "4"] and fleet.take_order(run) is None
    assert [(e.order, e.text, e.order_state, e.order_reason) for e in fleet.history(run.thread_id, after=2)] == [
        ("MESSAGE", "1", "REFUSED", "stopped"),
        ("STEER", "2", "REFUSED", "stopped"),
        (stop, "", "TAKEN", None),
        ("MESSAGE", "3", "TAKEN", None),
        ("STEER", "4", "TAKEN", None),
    ]


def test_only_stops_can_be_taken_and_the_rest_stays_in_its_place(fleet: Threads) -> None:
    run = fleet.started()
    fleet.order(run.thread_id, order_id=str(uuid4()), kind="INTERRUPT", text="")
    assert fleet.take_order(run, stops_only=True).kind == "INTERRUPT"
    for text in ("1", "2"):
        fleet.order(run.thread_id, order_id=str(uuid4()), kind="MESSAGE", text=text)
    assert fleet.take_order(run, stops_only=True) is None
    assert [fleet.take_order(run).text for _ in range(2)] == ["1", "2"]


def test_a_second_stop_counts_for_what_came_between(fleet: Threads) -> None:
    run = fleet.started()
    for kind, text in (("INTERRUPT", ""), ("MESSAGE", "between"), ("INTERRUPT", ""), ("CLOSE", "")):
        fleet.order(run.thread_id, order_id=str(uuid4()), kind=kind, text=text)
    assert [fleet.take_order(run).kind for _ in range(3)] == ["INTERRUPT", "INTERRUPT", "CLOSE"]
    assert fleet.take_order(run) is None


def test_waiting_messages_have_a_limit_and_never_keep_a_stop_out(
    fleet: Threads, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(threads, "WAITING_ORDERS", 2)
    run = fleet.started()
    for kind in ("MESSAGE", "STEER"):
        fleet.order(run.thread_id, order_id=str(uuid4()), kind=kind, text="Go")
    for kind in ("MESSAGE", "STEER"):
        with denied("too_many_thread_orders"):
            fleet.order(run.thread_id, order_id=str(uuid4()), kind=kind, text="Go")
    for kind in ("INTERRUPT", "CLOSE"):
        for _ in range(2):
            fleet.order(run.thread_id, order_id=str(uuid4()), kind=kind)
        with denied("too_many_thread_orders"):
            fleet.order(run.thread_id, order_id=str(uuid4()), kind=kind)


def test_an_order_is_settled_once(fleet: Threads) -> None:
    run, identity = fleet.started(), str(uuid4())
    fleet.order(run.thread_id, order_id=identity, kind="MESSAGE", text="Go")
    with denied("thread_order_not_taken"):
        fleet.settle_order(run, identity)
    fleet.take_order(run)
    fleet.settle_order(run, identity, refused="turn_running")
    with denied("thread_order_not_taken"):
        fleet.settle_order(run, identity)
    (entry,) = fleet.history(run.thread_id)
    assert (entry.order_state, entry.order_reason) == ("REFUSED", "turn_running")
    ((taken, settled),) = fleet.sql("SELECT taken_at,settled_at FROM panestria.agent_thread_order")
    assert taken < settled


@pytest.mark.parametrize(("told", "kept"), [("", "not_told"), ("a\x00\ud800", "a??"), ("x" * 300, "x" * 200)])
def test_a_strange_reason_does_not_keep_anything_open(fleet: Threads, told: str, kept: str) -> None:
    run, identity = fleet.started(), str(uuid4())
    fleet.order(run.thread_id, order_id=identity, kind="MESSAGE", text="Go")
    fleet.take_order(run)
    fleet.settle_order(run, identity, refused=told)
    fleet.end_run(run, "FAILED", told)
    assert fleet.sql("SELECT state,reason FROM panestria.agent_thread_order") == [("REFUSED", kept)]
    assert fleet.sql("SELECT end_state,end_reason FROM panestria.agent_thread_run") == [("FAILED", kept)]


def test_only_a_state_that_fits_is_stored(fleet: Threads) -> None:
    run = fleet.started()
    for state in ("FAILED", "CLOSED", "UNKNOWN"):
        with pytest.raises(ValueError, match="invalid_thread_record"):
            fleet.record(run, [], state)
    for state in ("IDLE", "WORKING", "NEEDS_YOU", "STILL_RUNNING"):
        with pytest.raises(ValueError, match="invalid_thread_end"):
            fleet.end_run(run, state, "x")
    for seconds in (0, 24 * 3600 + 1):
        with pytest.raises(ValueError, match="invalid_thread_record"):
            fleet.record(run, [], "IDLE", answer_seconds=seconds)
    for limit in (0, 1001):
        with pytest.raises(ValueError, match="invalid_limit"):
            fleet.threads(limit=limit)


def test_the_owner_has_half_an_hour_to_answer(fleet: Threads) -> None:
    fleet.asked(fleet.started())
    ((seconds,),) = fleet.sql(
        "SELECT extract(epoch FROM expires_at-created_at)::float FROM panestria.agent_thread_request"
    )
    assert abs(seconds - 1800) < 1


def test_a_vendor_that_uses_the_id_of_a_request_again(fleet: Threads) -> None:
    run = fleet.started()
    fleet.asked(run)
    with denied("thread_request_repeated"):
        fleet.asked(run)


def test_many_events_at_once_are_one_change_of_the_thread(fleet: Threads) -> None:
    run = fleet.started()
    begun = time.monotonic()
    fleet.record(run, [said(str(number)) for number in range(10_000)], "WORKING")
    assert time.monotonic() - begun < 5
    fleet.record(run, [], "IDLE")
    last = fleet.history(run.thread_id, after=9_998)
    assert [(entry.seq, entry.event.text) for entry in last] == [(9_999, "9998"), (10_000, "9999")]
    assert (fleet.thread(run.thread_id).events, fleet.thread(run.thread_id).state) == (10_000, "IDLE")


def test_after_a_crash_nothing_is_sent_again(fleet: Threads) -> None:
    run = fleet.started()
    taken, waiting = str(uuid4()), str(uuid4())
    for identity in (taken, waiting):
        fleet.order(run.thread_id, order_id=identity, kind="MESSAGE", text="Go")
    fleet.take_order(run)
    request = fleet.asked(run)
    fleet.decide(request.id, sha256=request.sha256, allow=True)
    # The computer restarts here.
    assert [lost.thread_id for lost in fleet.lose_open_runs()] == [run.thread_id]
    assert fleet.lose_open_runs() == []
    assert dict(fleet.sql("SELECT id::text,state FROM panestria.agent_thread_order")) == {
        taken: "UNKNOWN",
        waiting: "REFUSED",
    }
    assert fleet.sql("SELECT state,delivered_at,decided_by::text FROM panestria.agent_thread_request") == [
        ("WITHDRAWN", None, OWNER)
    ]
    assert [(e.order_state, e.order_reason) for e in fleet.history(run.thread_id) if e.order] == [
        ("UNKNOWN", "run_ended"),
        ("REFUSED", "run_ended"),
    ]
    assert fleet.waiting_orders(run.thread_id) == []
    summary = fleet.thread(run.thread_id)
    assert summary.state == "UNKNOWN" and not summary.can_start and summary.waiting_requests == 0


def test_a_new_program_waits_until_the_old_one_is_confirmed_as_gone(fleet: Threads) -> None:
    run = fleet.started()
    with denied("thread_already_running"):
        fleet.begin_run(run.thread_id, agent_version="0.163.0")
    with denied("thread_run_not_ended"):
        fleet.confirm_gone(run)
    fleet.end_run(run, "CLOSED", "closed_by_owner")
    with denied("old_program_not_confirmed_gone"):
        fleet.begin_run(run.thread_id, agent_version="0.163.0")
    assert fleet.runs_not_gone() == [run]
    fleet.confirm_gone(run)
    fleet.confirm_gone(run)
    assert fleet.runs_not_gone() == [] and fleet.thread(run.thread_id).can_start
    assert fleet.begin_run(run.thread_id, agent_version="0.163.0").number == 2


def test_a_program_that_was_given_up_cannot_write(fleet: Threads) -> None:
    old = fleet.started()
    fleet.order(old.thread_id, order_id=str(uuid4()), kind="MESSAGE", text="Go")
    fleet.end_run(old, "UNKNOWN", "contact_lost")
    fleet.confirm_gone(old)
    new = fleet.begin_run(old.thread_id, agent_version="0.163.0")
    for call in (
        lambda: fleet.record(old, [said("late")], "IDLE"),
        lambda: fleet.opened(old, "vendor"),
        lambda: fleet.take_order(old),
        lambda: fleet.take_answers(old),
        lambda: fleet.settle_order(old, str(uuid4())),
        lambda: fleet.settle_order(old, str(uuid4()), refused="x"),
        lambda: fleet.end_run(old, "CLOSED", "late"),
    ):
        with denied("thread_run_ended"):
            call()
    assert fleet.take_order(new) is None  # An order for the old program is not for the new one.
    assert [(e.run, e.order_state) for e in fleet.history(new.thread_id)] == [(1, "REFUSED")]


def test_orders_need_a_running_program(fleet: Threads) -> None:
    thread_id = fleet.create(agent="codex", title="New")
    with denied("thread_not_running"):
        fleet.order(thread_id, order_id=str(uuid4()), kind="MESSAGE", text="Go")
    run = fleet.begin_run(thread_id, agent_version="0.163.0")
    fleet.end_run(run, "CLOSED", "closed_by_owner")
    with denied("thread_not_running"):
        fleet.order(thread_id, order_id=str(uuid4()), kind="MESSAGE", text="Go")


def test_the_history_names_a_request_and_its_answer(fleet: Threads) -> None:
    run = fleet.started()
    asked = fleet.asked(run)
    (entry,) = fleet.history(run.thread_id)
    assert (entry.event.kind, entry.event.request, entry.request_id) == ("REQUEST", None, asked.id)
    assert entry.request_state == "WAITING"
    fleet.decide(asked.id, sha256=asked.sha256, allow=True)
    fleet.take_answers(run)
    assert fleet.history(run.thread_id)[0].request_state == "ALLOWED" == fleet.request(asked.id).state


def test_the_database_itself_allows_one_open_program(fleet: Threads) -> None:
    run = fleet.started()
    with pytest.raises(psycopg.errors.UniqueViolation, match="uq_agent_thread_open_run"):
        fleet.sql(
            "INSERT INTO panestria.agent_thread_run(thread_id,run,owner_id,project_id,agent_version,policy_ref)"
            " SELECT thread_id,run+1,owner_id,project_id,agent_version,policy_ref FROM panestria.agent_thread_run"
            " WHERE thread_id=%s",
            run.thread_id,
        )


def test_a_request_that_changed_in_the_database_is_not_shown(fleet: Threads) -> None:
    asked = fleet.asked(fleet.started())
    fleet.sql("ALTER TABLE panestria.agent_thread_request DISABLE TRIGGER ALL")
    fleet.sql("UPDATE panestria.agent_thread_request SET body=replace(body::text,'make test','make x')::json")
    with denied("thread_request_corrupt"):
        fleet.request(asked.id)


@pytest.mark.parametrize("allow", [True, False])
def test_an_answer_is_handed_over_once(fleet: Threads, allow: bool) -> None:
    run = fleet.started()
    request = fleet.asked(run)
    assert fleet.thread(run.thread_id).waiting_requests == 1 and fleet.take_answers(run) == []
    with denied("effect_digest_mismatch"):
        fleet.decide(request.id, sha256="0" * 64, allow=allow)
    for _ in range(2):  # A second click.
        fleet.decide(request.id, sha256=request.sha256, allow=allow)
    with denied("request_not_waiting"):
        fleet.decide(request.id, sha256=request.sha256, allow=not allow)
    assert fleet.waiting() == [] and fleet.thread(run.thread_id).waiting_requests == 0
    assert fleet.take_answers(run) == [threads.Answer("1", request.sha256, allow)]
    assert fleet.take_answers(run) == []
    fleet.record(run, [ThreadEvent(seq=2, kind="REQUEST_CLOSED", text="1"), ENDED], "IDLE")
    assert fleet.sql("SELECT state FROM panestria.agent_thread_request") == [("ALLOWED" if allow else "REFUSED",)]


def test_no_answer_in_time_is_a_no(fleet: Threads) -> None:
    run = fleet.started()
    early = fleet.asked(run, "1", answer_seconds=1)
    late = fleet.asked(run, "2", answer_seconds=1)
    fleet.decide(late.id, sha256=late.sha256, allow=True)
    fleet.sql("SELECT pg_sleep(1.1)")
    assert fleet.waiting() == []
    with denied("request_not_waiting"):
        fleet.decide(early.id, sha256=early.sha256, allow=True)
    assert [(a.request_id, a.allow) for a in fleet.take_answers(run)] == [("1", False), ("2", False)]
    with denied("request_not_waiting"):
        fleet.decide(late.id, sha256=late.sha256, allow=True)


def test_another_policy_makes_a_yes_a_no(fleet: Threads) -> None:
    run = fleet.started()
    before, after = fleet.asked(run, "1"), fleet.asked(run, "2")
    fleet.decide(before.id, sha256=before.sha256, allow=True)
    with fleet.db.connect() as c:
        configure_policy(UnitOfWork(c), ME, version=2)
    with denied("thread_policy_changed"):
        fleet.decide(after.id, sha256=after.sha256, allow=True)
    fleet.decide(after.id, sha256=after.sha256, allow=False)
    assert [a.allow for a in fleet.take_answers(run)] == [False, False]


def test_another_policy_is_a_no_at_once_also_without_an_answer(fleet: Threads) -> None:
    run = fleet.started()
    fleet.asked(run)
    assert fleet.take_answers(run) == []
    with fleet.db.connect() as c:
        configure_policy(UnitOfWork(c), ME, version=2)
    assert [a.allow for a in fleet.take_answers(run)] == [False]


@pytest.mark.parametrize("closing", ["REQUEST_CLOSED", "TURN_ENDED", "end"])
def test_a_request_that_is_over_cannot_be_answered(fleet: Threads, closing: str) -> None:
    run = fleet.started()
    request = fleet.asked(run)
    if closing == "end":
        fleet.end_run(run, "FAILED", "process_ended")
    else:
        fleet.record(run, [ThreadEvent(seq=2, kind=closing, text="1")], "IDLE")
        assert fleet.take_answers(run) == []
    assert fleet.waiting() == []
    with denied("request_not_waiting"):
        fleet.decide(request.id, sha256=request.sha256, allow=True)


def test_closing_one_request_leaves_the_other(fleet: Threads) -> None:
    run = fleet.started()
    fleet.asked(run, "1"), fleet.asked(run, "2")
    fleet.record(run, [ThreadEvent(seq=3, kind="REQUEST_CLOSED", text="1")], "NEEDS_YOU")
    assert [r.request.request_id for r in fleet.waiting()] == ["2"]


@pytest.mark.parametrize("who", ["another owner", "another project"])
def test_nobody_else_sees_or_changes_a_thread(fleet: Threads, who: str) -> None:
    if who == "another owner":
        other = STRANGER
    else:
        other = another_project(fleet)
        mine = fleet.create(agent="codex", title="x", actor=other)
        assert [t.id for t in fleet.threads(actor=other)] == [mine]
    ended, run = fleet.started(), fleet.started()
    fleet.end_run(ended, "CLOSED", "closed_by_owner")
    request = fleet.asked(run)
    order = str(uuid4())
    fleet.order(run.thread_id, order_id=order, kind="MESSAGE", text="Go")
    assert run.thread_id not in [t.id for t in fleet.threads(actor=other)]
    assert fleet.waiting_requests(actor=other) == [] and fleet.runs_not_gone(actor=other) == []
    assert fleet.history(run.thread_id, actor=other) == [] and fleet.waiting_orders(run.thread_id, actor=other) == []
    for call in (
        lambda: fleet.thread(run.thread_id, actor=other),
        lambda: fleet.begin_run(ended.thread_id, agent_version="1", actor=other),
        lambda: fleet.opened(run, "vendor-1", actor=other),
        lambda: fleet.order(run.thread_id, order_id=str(uuid4()), kind="CLOSE", actor=other),
        lambda: fleet.order(run.thread_id, order_id=order, kind="MESSAGE", text="Go", actor=other),
        lambda: fleet.take_order(run, actor=other),
        lambda: fleet.settle_order(run, order, actor=other),
        lambda: fleet.decide(request.id, sha256=request.sha256, allow=True, actor=other),
        lambda: fleet.request(request.id, actor=other),
        lambda: fleet.take_answers(run, actor=other),
        lambda: fleet.record(run, [], "IDLE", actor=other),
        lambda: fleet.end_run(run, "CLOSED", "x", actor=other),
        lambda: fleet.thread("not-a-uuid"),
    ):
        with denied("not_found"):
            call()
    if who == "another owner":
        for call in (
            lambda: fleet.create(agent="codex", title="x", actor=other),
            lambda: fleet.lose_open_runs(actor=other),
        ):
            with denied("not_found"):
                call()
    else:
        assert fleet.lose_open_runs(actor=other) == []
    with denied("thread_run_not_ended"):
        fleet.confirm_gone(ended, actor=other)
    assert fleet.runs_not_gone() == [ended] and fleet.thread(run.thread_id).state == "NEEDS_YOU"


def test_no_run_without_a_policy(r1_database: str) -> None:
    with migrated_copy(r1_database, "agent_threads_policy") as db:
        seed_representative_rows(db)
        fleet = Threads(db)
        thread_id = fleet.create(agent="codex", title="x")
        with denied("policy_unconfigured"):
            fleet.begin_run(thread_id, agent_version="1")


def test_the_home_screen_shows_first_who_needs_the_owner(fleet: Threads) -> None:
    waits, works, new = fleet.started(), fleet.started("cursor"), fleet.create(agent="copilot", title="New")
    fleet.asked(waits)
    fleet.record(works, [], "WORKING")
    shown = fleet.threads()
    assert [(t.id, t.state, t.started, t.can_start) for t in shown] == [
        (waits.thread_id, "NEEDS_YOU", True, False),
        (works.thread_id, "WORKING", True, False),
        (new, "CLOSED", False, True),
    ]
    assert len(fleet.threads(limit=2)) == 2


def test_a_vendor_thread_belongs_to_one_thread(fleet: Threads) -> None:
    run, other = fleet.started(), fleet.started()
    fleet.opened(run, "vendor-1")
    fleet.opened(run, "vendor-1")
    with denied("other_vendor_thread"):
        fleet.opened(run, "vendor-2")
    with pytest.raises(psycopg.errors.UniqueViolation):
        fleet.opened(other, "vendor-1")


def together(*calls: Any) -> list[Any]:
    """Start all at once. A denial is a result too."""
    barrier, results, failed = threading.Barrier(len(calls)), [None] * len(calls), []

    def work(number: int) -> None:
        barrier.wait()
        try:
            results[number] = calls[number]()
        except KernelDenied as error:
            results[number] = error.code
        except psycopg.Error as error:
            failed.append(error)

    workers = [threading.Thread(target=work, args=(number,)) for number in range(len(calls))]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(30)
    assert failed == []
    return results


def test_asking_for_nothing_waits_for_nobody(fleet: Threads) -> None:
    run = fleet.started()
    with fleet.db.connect() as c:
        c.execute("SELECT 1 FROM panestria.project FOR UPDATE")
        c.execute("SELECT 1 FROM panestria.agent_thread FOR UPDATE")
        with fleet.db.connect(options="-c lock_timeout=200") as other:
            assert threads.take_order(UnitOfWork(other), ME, run) is None
            assert threads.take_answers(UnitOfWork(other), ME, run) == []


def test_an_open_request_makes_nobody_wait(fleet: Threads) -> None:
    run = fleet.started()
    request = fleet.asked(run)
    with fleet.db.connect() as c:
        c.execute("SELECT 1 FROM panestria.project FOR UPDATE")
        with fleet.db.connect(options="-c lock_timeout=200") as other:
            assert threads.take_answers(UnitOfWork(other), ME, run) == []
    fleet.decide(request.id, sha256=request.sha256, allow=True)
    with fleet.db.connect() as c:
        c.execute("SELECT 1 FROM panestria.project FOR UPDATE")
        with fleet.db.connect(options="-c lock_timeout=200") as other, pytest.raises(psycopg.errors.LockNotAvailable):
            threads.take_answers(UnitOfWork(other), ME, run)


@pytest.mark.parametrize("step", ["decide", "take_answers"])
def test_the_policy_cannot_change_while_a_yes_is_on_its_way(fleet: Threads, step: str) -> None:
    run = fleet.started()
    request = fleet.asked(run)
    if step == "take_answers":
        fleet.decide(request.id, sha256=request.sha256, allow=True)
    with fleet.db.connect() as c:
        if step == "decide":
            threads.decide(UnitOfWork(c), ME, request.id, sha256=request.sha256, allow=True)
        else:
            assert threads.take_answers(UnitOfWork(c), ME, run)[0].allow
        with fleet.db.connect(options="-c lock_timeout=200") as other, pytest.raises(psycopg.errors.LockNotAvailable):
            configure_policy(UnitOfWork(other), ME, version=2)


def test_a_yes_and_a_no_at_the_same_moment(fleet: Threads) -> None:
    request = fleet.asked(fleet.started())
    late: list[Any] = []
    with fleet.db.connect() as c:
        threads.decide(UnitOfWork(c), ME, request.id, sha256=request.sha256, allow=False)

        def yes() -> None:
            try:
                late.append(fleet.decide(request.id, sha256=request.sha256, allow=True))
            except Exception as error:
                late.append(getattr(error, "code", error))

        second = threading.Thread(target=yes)
        second.start()
        time.sleep(0.5)
        assert late == []  # It waits for the first one.
    second.join(30)
    assert late == ["request_not_waiting"] and fleet.request(request.id).state == "REFUSED"


def test_a_run_that_ends_during_the_restart_check_keeps_no_other_open(fleet: Threads) -> None:
    first, ending, last = (fleet.started() for _ in range(3))
    lost: list[Any] = []
    with fleet.db.connect() as c:
        threads.end_run(UnitOfWork(c), ME, ending, "CLOSED", "closed_by_owner")
        check = threading.Thread(target=lambda: lost.append(fleet.lose_open_runs()))
        check.start()
        time.sleep(0.5)
        assert lost == []  # It waits for the thread that is ending.
    check.join(30)
    assert lost == [[first, last]]
    assert [fleet.thread(run.thread_id).state for run in (first, ending, last)] == ["UNKNOWN", "CLOSED", "UNKNOWN"]
    fleet.started(), fleet.started()
    assert sum(map(len, together(*[fleet.lose_open_runs] * 4))) == 2


def test_the_same_new_order_for_two_threads_at_once(fleet: Threads) -> None:
    runs = [fleet.started() for _ in range(6)]
    identity = str(uuid4())
    results = together(
        *[
            lambda run=run: fleet.order(run.thread_id, order_id=identity, kind="MESSAGE", text="Go")  # type: ignore[misc]
            for run in runs
        ]
    )
    assert sorted(results, key=str) == [None, *["idempotency_conflict"] * 5]


def test_two_programs_at_once_get_one_run(fleet: Threads) -> None:
    thread_id = fleet.create(agent="codex", title="x")
    results = together(*[lambda: fleet.begin_run(thread_id, agent_version="1")] * 6)
    assert results.count("thread_already_running") == 5


def test_orders_and_answers_go_out_once_with_many_takers(fleet: Threads) -> None:
    run = fleet.started()
    for _ in range(3):
        fleet.order(run.thread_id, order_id=str(uuid4()), kind="MESSAGE", text="Go")
    taken = [order.id for order in together(*[lambda: fleet.take_order(run)] * 8) if order]
    assert len(taken) == len(set(taken)) == 3
    request = fleet.asked(run)
    fleet.decide(request.id, sha256=request.sha256, allow=True)
    assert sum(map(len, together(*[lambda: fleet.take_answers(run)] * 6))) == 1


@pytest.mark.parametrize("_again", range(3))
def test_writing_at_the_same_time_makes_no_gap_and_no_deadlock(fleet: Threads, _again: int) -> None:
    run = fleet.started()
    request = fleet.asked(run)

    def write() -> None:
        for _ in range(10):
            fleet.record(run, [said("a"), said("b")], "NEEDS_YOU")

    def give() -> None:
        for _ in range(10):
            fleet.order(run.thread_id, order_id=str(uuid4()), kind="MESSAGE", text="Go")
            fleet.take_order(run)

    def look() -> None:
        for _ in range(10):
            fleet.take_answers(run)

    def begin() -> None:
        for _ in range(10):  # As every other part of the kernel locks the project.
            with fleet.db.connect() as c:
                lock_project(UnitOfWork(c), ME)
            other = fleet.started()
            fleet.end_run(other, "CLOSED", "closed_by_owner")

    def answer() -> None:
        fleet.decide(request.id, sha256=request.sha256, allow=True)

    together(write, write, give, look, look, begin, begin, answer)
    entries = fleet.history(run.thread_id)
    assert [entry.seq for entry in entries] == list(range(1, 52))


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE panestria.agent_thread SET agent='cursor'",
        "UPDATE panestria.agent_thread SET vendor_thread_id=NULL",
        "UPDATE panestria.agent_thread SET runs=runs-1",
        "UPDATE panestria.agent_thread SET runs=runs+2",
        "UPDATE panestria.agent_thread SET events=events-1",
        "UPDATE panestria.agent_thread_run SET policy_ref='other'",
        "UPDATE panestria.agent_thread_run SET ended_at=NULL,end_state=NULL,end_reason=NULL,gone_at=NULL WHERE run=1",
        "UPDATE panestria.agent_thread_run SET gone_at=NULL WHERE run=1",
        "UPDATE panestria.agent_thread_run SET gone_at=now() WHERE run=2",
        "UPDATE panestria.agent_thread_event SET created_at=now()",
        "UPDATE panestria.agent_thread_order SET text='other'",
        "UPDATE panestria.agent_thread_order SET place=DEFAULT",
        "UPDATE panestria.agent_thread_order SET state='WAITING'",
        "UPDATE panestria.agent_thread_order SET state='TAKEN'",
        "UPDATE panestria.agent_thread_request SET body='{}'",
        "UPDATE panestria.agent_thread_request SET expires_at=now()+interval '9 days'",
        "UPDATE panestria.agent_thread_request SET state='REFUSED'",
        "UPDATE panestria.agent_thread_request SET delivered_at=NULL",
        "INSERT INTO panestria.agent_thread_request SELECT gen_random_uuid(),thread_id,run,owner_id,project_id,'9',"
        "body,sha256,'ALLOWED',expires_at,created_at FROM panestria.agent_thread_request",
        *(f"DELETE FROM panestria.agent_thread{part}" for part in ("", "_run", "_event", "_order", "_request")),
    ],
)
def test_the_database_itself_refuses_to_change_the_past(fleet: Threads, change: str) -> None:
    run = fleet.started()
    fleet.opened(run, "vendor-1")
    fleet.end_run(run, "CLOSED", "closed_by_owner")
    fleet.confirm_gone(run)
    run = fleet.begin_run(run.thread_id, agent_version="0.163.0")
    order = str(uuid4())
    fleet.order(run.thread_id, order_id=order, kind="MESSAGE", text="Go")
    fleet.take_order(run)
    fleet.settle_order(run, order)
    request = fleet.asked(run)
    fleet.decide(request.id, sha256=request.sha256, allow=True)
    fleet.take_answers(run)
    with pytest.raises((psycopg.errors.RaiseException, psycopg.errors.CheckViolation)):
        fleet.sql(change)


@pytest.mark.parametrize("change", ["place=DEFAULT", "text='other'", "kind='STEER'", "state='DONE'"])
def test_an_order_that_waits_keeps_its_place_and_its_words(fleet: Threads, change: str) -> None:
    run = fleet.started()
    fleet.order(run.thread_id, order_id=str(uuid4()), kind="MESSAGE", text="Go")
    with pytest.raises((psycopg.errors.RaiseException, psycopg.errors.CheckViolation)):
        fleet.sql(f"UPDATE panestria.agent_thread_order SET {change}")


@pytest.mark.parametrize(
    ("before", "change"),
    [
        ("yes", "SET decided_at=now()"),
        ("yes", "SET state='REFUSED'"),
        ("yes", "SET state='WAITING'"),
        ("over", "SET state='WAITING'"),
        ("over", "SET state='ALLOWED',decided_by=owner_id,decided_at=now()"),
        ("open", "SET state='ALLOWED'"),
        (
            "open",
            "SET state='ALLOWED',decided_by=(SELECT id FROM panestria.principal WHERE id<>owner_id LIMIT 1),"
            "decided_at=now()",
        ),
    ],
)
def test_the_database_itself_refuses_another_answer(fleet: Threads, before: str, change: str) -> None:
    run = fleet.started()
    request = fleet.asked(run)
    with fleet.db.connect() as c:
        c.execute("INSERT INTO panestria.principal(id,display_name) VALUES (%s,'x')", (STRANGER.owner_id,))
    if before == "yes":
        fleet.decide(request.id, sha256=request.sha256, allow=True)
    elif before == "over":
        fleet.record(run, [ThreadEvent(seq=2, kind="REQUEST_CLOSED", text="1")], "IDLE")
    with pytest.raises((psycopg.errors.RaiseException, psycopg.errors.CheckViolation)):
        fleet.sql(f"UPDATE panestria.agent_thread_request {change}")


def thread_before_projects(db: MigrationDatabase) -> str:
    identity = str(uuid4())
    with db.connect() as c:
        c.execute(
            "INSERT INTO panestria.agent_thread(id,owner_id,project_id,agent,title) VALUES (%s,%s,%s,'codex','x')",
            (identity, ME.owner_id, ME.project_id),
        )
    return identity


def test_an_upgrade_from_0045_changes_no_row(r1_database: str) -> None:
    def check(db: MigrationDatabase) -> None:
        with db.connect() as c:
            assert c.execute("SELECT count(*) FROM panestria.agent_thread").fetchone() == (0,)

    upgrade_from_previous_head(r1_database, seed=lambda db: None, check=check, start=BEFORE)


def test_a_downgrade_restores_0045_unless_a_thread_exists(r1_database: str) -> None:
    with disposable_database(r1_database, BEFORE, label="agent_threads_down") as db:
        seed_representative_rows(db, workflow=False)
        schema, rows = db.schema_fingerprint(), db.data_snapshot()
        db.migrate("upgrade", REVISION)
        db.migrate("downgrade", BEFORE)
        assert db.schema_fingerprint() == schema and db.data_snapshot() == rows
        db.migrate("upgrade", REVISION)
        thread_before_projects(db)
        refused = db.alembic("downgrade", BEFORE)
        assert refused.returncode != 0 and "panestria.agent_thread (1 row) would be dropped" in refused.stderr
        assert db.revision() == REVISION


def test_every_run_of_a_thread_knows_its_project(fleet: Threads) -> None:
    thread_id = fleet.create(agent="codex", title="x", folder="/home/me/a b\n'ü")
    assert fleet.thread(thread_id).folder == fleet.threads(limit=1)[0].folder == "/home/me/a b\n'ü"
    run = fleet.begin_run(thread_id, agent_version="1")
    assert run.folder == "/home/me/a b\n'ü"
    assert fleet.lose_open_runs(thread_id) == [run] == fleet.runs_not_gone()


def test_postgresql_keeps_no_sample_of_what_the_owner_wrote(fleet: Threads) -> None:
    fleet.order(fleet.started().thread_id, order_id=str(uuid4()), kind="MESSAGE", text="Go")
    fleet.sql("ANALYZE panestria.agent_thread,panestria.agent_thread_order")
    kept = {name for (name,) in fleet.sql("SELECT attname FROM pg_stats WHERE tablename LIKE 'agent_thread%%'")}
    assert {"agent", "kind"} <= kept and not kept & {"title", "folder", "text"}


@pytest.mark.parametrize("folder", ["'/home/me/other'", "NULL"])
def test_the_project_of_a_thread_never_changes(fleet: Threads, folder: str) -> None:
    fleet.create(agent="codex", title="x")
    with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
        fleet.sql(f"UPDATE panestria.agent_thread SET folder={folder}")
    with denied("agent_project_not_usable"):  # Relative to what?
        fleet.create(agent="codex", title="x", folder="ledger")
    with pytest.raises(psycopg.errors.CheckViolation):
        fleet.sql(
            "INSERT INTO panestria.agent_thread(id,owner_id,project_id,agent,title,folder)"
            " VALUES (%s,%s,%s,'codex','x','ledger')",
            *(str(uuid4()), ME.owner_id, ME.project_id),
        )


def test_a_thread_from_before_projects_stays_and_a_downgrade_keeps_every_project(r1_database: str) -> None:
    with disposable_database(r1_database, REVISION, label="agent_thread_folder") as db:
        seed_representative_rows(db, workflow=False)
        old, schema, known = thread_before_projects(db), db.schema_fingerprint(), Threads(db)
        db.migrate("upgrade", WITH_FOLDER)
        with db.connect() as c:
            configure_policy(UnitOfWork(c), ME)
        assert known.thread(old).folder is None and known.begin_run(old, agent_version="1").folder is None
        db.migrate("downgrade", REVISION)  # Nothing is lost by that.
        assert db.schema_fingerprint() == schema
        db.migrate("upgrade", WITH_FOLDER)
        with pytest.raises(psycopg.errors.RaiseException, match="immutable"):  # Its conversation had no project.
            known.sql("UPDATE panestria.agent_thread SET folder='/home/me/ledger'")
        known.create(agent="codex", title="y")
        refused = db.alembic("downgrade", REVISION)
        assert refused.returncode != 0 and "panestria.agent_thread" in refused.stderr
        assert db.revision() == WITH_FOLDER and known.thread(old).folder is None


def test_the_last_event_of_an_earlier_program_says_nothing_about_this_one(fleet: Threads) -> None:
    """Every program counts from 1 again."""
    first = fleet.started()
    fleet.record(first, [said("One"), ENDED], "IDLE")
    fleet.end_run(first, "CLOSED", "closed_by_owner")
    fleet.confirm_gone(first)
    second = fleet.begin_run(first.thread_id, agent_version="0.163.0")
    for _ in range(2):
        fleet.record(second, [said("Two")], "IDLE", again=True)
    assert [entry.event.text for entry in fleet.history(first.thread_id)] == ["One", "", "Two"]


def test_a_look_at_a_run_changes_nothing(fleet: Threads) -> None:
    run = fleet.started()
    fleet.record(run, [said("One"), ENDED], "IDLE")
    before = fleet.thread(run.thread_id)
    fleet.check_open(run)
    assert fleet.thread(run.thread_id) == before
    fleet.end_run(run, "CLOSED", "closed_by_owner")
    with denied("thread_run_ended"):
        fleet.check_open(run)
