"""The fleet with stored threads and a stand-in program: no Codex, no account and no model is used here."""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable
from typing import Any
from uuid import uuid4

import psycopg
import pytest
import test_acp_threads as acp
from test_agent_threads import ME, Threads, denied, fleet  # noqa: F401
from test_codex_threads import FAKE, ID, TURN, TURN_STARTS, Play, command, ended, item

from panestria.brokers.harness.acp_threads import CURSOR, AcpThread
from panestria.brokers.harness.codex_threads import AgentLaunch, CodexThread
from panestria.contracts.threads import ThreadEvent, ThreadRequest
from panestria.execution import fleet as fleet_module
from panestria.execution.fleet import Fleet
from panestria.kernel import threads
from panestria.kernel.errors import KernelDenied
from panestria.kernel.threads import ThreadRun


class Stage:
    """Launches the stand-in with the next script. A run is gone when its program has ended and nobody says no."""

    def __init__(self, folder: Any) -> None:
        self.folder, self.play, self.scripts = folder, Play(folder), []
        self.programs: dict[tuple[str, int], CodexThread | AcpThread] = {}
        self.not_gone: set[int] = set()
        self.known: str | None = "0.163.0"
        self.agents = {"codex"}
        self.broken = False

    def script(self, *steps: Any, method: str = "thread/start") -> None:
        self.scripts.append([*self.play.opening(method), *steps])

    def version(self, agent: str) -> str:
        if self.known is None or agent not in self.agents:
            raise KernelDenied("agent_unavailable")
        return self.known

    def launch(self, run: ThreadRun, agent: str) -> CodexThread | AcpThread:
        if self.broken:
            raise OSError("no program")
        number = len(self.programs)
        script = self.folder / f"steps-{number}.json"
        # Every conversation has a vendor id of its own, and keeps it.
        vendor_id, steps = run.vendor_thread_id or f"vendor-{number}", json.dumps(self.scripts.pop(0))
        script.write_text(steps.replace(ID, vendor_id).replace(acp.ID, vendor_id))
        argv = (sys.executable, "-I", str(FAKE), str(script), str(self.folder / f"record-{number}"))
        launch = AgentLaunch(argv, self.folder, {})
        cursor = agent == "cursor"
        program = AcpThread(CURSOR, launch, answer_seconds=5) if cursor else CodexThread(launch, answer_seconds=5)
        self.programs[run.thread_id, run.number] = program
        return program

    def gone(self, run: ThreadRun) -> bool:
        program = self.programs.get((run.thread_id, run.number))
        return run.number not in self.not_gone and (program is None or program._process.poll() is not None)

    def sent(self, number: int = 0) -> list[dict[str, Any]]:
        path = self.folder / f"record-{number}"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


class Case:
    def __init__(self, stored: Threads, folder: Any) -> None:
        self.stored, self.stage, self.fleets = stored, Stage(folder), []
        self.fleet = self.again()

    def again(self, **kwargs: Any) -> Fleet:
        self.fleet = Fleet(self.stored.db.dsn, ME, self.stage, **kwargs)
        self.fleets.append(self.fleet)
        self.fleet.start()
        assert self.fleet._ready.wait(10)
        return self.fleet

    def thread(self) -> str:
        return str(self.stored.create(agent="codex", title="Fix the login"))

    def running(self, *steps: Any) -> str:
        self.stage.script(*steps)
        thread_id = self.thread()
        self.fleet.run(thread_id)
        return thread_id

    def say(self, thread_id: str, kind: str = "MESSAGE", text: str = "Go") -> str:
        identity = str(uuid4())
        self.stored.order(thread_id, order_id=identity, kind=kind, text=text)
        self.fleet.wake(thread_id)
        return identity

    def state(self, thread_id: str) -> str:
        return str(self.stored.thread(thread_id).state)

    def orders(self) -> list[tuple[Any, ...]]:
        return self.stored.sql("SELECT kind,state,reason FROM panestria.agent_thread_order ORDER BY created_at")

    def kinds(self, thread_id: str) -> list[str]:
        return [entry.order or entry.event.kind for entry in self.stored.history(thread_id)]


def soon(what: Callable[[], Any], seconds: float = 10) -> Any:
    deadline = time.monotonic() + seconds
    while not (found := what()):
        assert time.monotonic() < deadline, "did not happen"
        time.sleep(0.02)
    return found


@pytest.fixture
def case(fleet: Threads, tmp_path: Any) -> Any:  # noqa: F811
    case = Case(fleet, tmp_path)
    yield case
    for one in case.fleets:
        one.close()
    for program in case.stage.programs.values():
        program.close()


def test_a_whole_conversation(case: Case) -> None:
    said = item("completed", type="agentMessage", text="Done.")
    thread_id = case.running(*TURN_STARTS, said, ended())
    soon(lambda: case.stored.thread(thread_id).state == "IDLE")
    case.say(thread_id, text="Please fix it")
    soon(lambda: "TURN_ENDED" in case.kinds(thread_id))
    soon(lambda: case.orders() == [("MESSAGE", "DONE", None)])
    assert case.kinds(thread_id) == ["MESSAGE", "TURN_STARTED", "MESSAGE", "TURN_ENDED"]
    assert case.state(thread_id) == "IDLE"
    case.say(thread_id, "CLOSE", "")
    soon(lambda: case.stored.thread(thread_id).can_start)
    assert case.state(thread_id) == "CLOSED" and case.orders()[-1] == ("CLOSE", "DONE", None)
    assert case.kinds(thread_id)[-2:] == ["CLOSE", "STOPPED"]

    case.stage.script(method="thread/resume")
    case.fleet.run(thread_id)
    soon(lambda: len(case.stage.sent(1)) == 3)
    assert case.stage.sent(1)[2]["params"]["threadId"] == "vendor-0"


@pytest.mark.parametrize("allow", [True, False])
def test_the_owner_answers_a_request(case: Case, allow: bool) -> None:
    thread_id = case.running(*TURN_STARTS, command(), ["expect", None], ended())
    case.say(thread_id)
    (request,) = soon(case.stored.waiting)
    assert request.thread_id == thread_id and case.state(thread_id) == "NEEDS_YOU"
    case.stored.decide(request.id, sha256=request.sha256, allow=allow)
    case.fleet.wake(thread_id)
    soon(lambda: case.state(thread_id) == "IDLE")
    assert case.stage.sent()[4] == {"id": 70, "result": {"decision": "accept" if allow else "decline"}}


def test_an_agent_of_another_vendor(case: Case) -> None:
    done = [["expect", None], acp.tool_ended(rawOutput={"exitCode": 0}), acp.ended()]
    case.stage.agents.add("cursor")
    case.stage.scripts.append([*acp.NEW, acp.GO, acp.tool(command="make"), acp.ask(title="`make`"), *done])
    thread_id = str(case.stored.create(agent="cursor", title="Fix the login"))
    case.fleet.run(thread_id)
    case.say(thread_id)
    (request,) = soon(case.stored.waiting)
    assert not request.request.folder_is_told and not case.stored.thread(thread_id).can_add
    case.say(thread_id, "STEER", "Also this")
    soon(lambda: case.orders()[1:] == [("STEER", "REFUSED", "steer_not_supported")])
    case.stored.decide(request.id, sha256=request.sha256, allow=True)
    case.fleet.wake(thread_id)
    soon(lambda: case.state(thread_id) == "IDLE")
    assert case.stage.sent()[4] == acp.chose("allow-once")
    assert case.stored.thread(thread_id).state == "IDLE"


def test_no_answer_in_time_is_a_no(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fleet_module, "CHECK_SECONDS", 0.2)
    monkeypatch.setattr(fleet_module.threads.record, "__kwdefaults__", {"answer_seconds": 1})
    thread_id = case.running(*TURN_STARTS, command(), ["expect", None], ended())
    case.say(thread_id)
    soon(lambda: "TURN_ENDED" in case.kinds(thread_id))
    assert case.stage.sent()[4]["result"] == {"decision": "decline"}


def test_an_order_arrives_without_a_wake(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fleet_module, "CHECK_SECONDS", 0.2)
    monkeypatch.setattr(case.fleet, "wake", lambda thread_id: None)
    thread_id = case.running(*TURN_STARTS, ended())
    case.say(thread_id)
    soon(lambda: "TURN_ENDED" in case.kinds(thread_id))


def test_the_owner_adds_to_a_turn_and_stops_it(case: Case) -> None:
    steer = [["expect", "turn/steer"], ["answer", {"turnId": TURN}]]
    stop = [["expect", "turn/interrupt"], ["answer", {}], ended("interrupted")]
    thread_id = case.running(*TURN_STARTS, *steer, *stop)
    for kind, text in (("MESSAGE", "Go"), ("STEER", "Also this"), ("INTERRUPT", "")):
        identity = case.say(thread_id, kind, text)
        soon(
            lambda identity=identity: case.stored.sql(
                "SELECT 1 FROM panestria.agent_thread_order WHERE id=%s AND state='DONE'", identity
            )
        )
    soon(lambda: case.state(thread_id) == "IDLE")
    assert [entry.event.result for entry in case.stored.history(thread_id) if entry.event][-1] == "INTERRUPTED"


def test_what_the_program_refuses_is_told(case: Case) -> None:
    thread_id = case.running(["expect", "turn/start"], ["refuse", "no"])
    case.say(thread_id)
    soon(lambda: case.orders() == [("MESSAGE", "REFUSED", "turn_refused")])
    case.stage.programs[thread_id, 1].send = lambda text: int("x")  # An adapter that takes less than the contract.
    case.say(thread_id)
    soon(lambda: case.orders()[1:] == [("MESSAGE", "REFUSED", "invalid_message")])
    assert case.state(thread_id) == "IDLE"


def test_an_order_does_not_wait_for_the_next_check(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fleet_module, "CHECK_SECONDS", 600)
    thread_id = case.running()
    for count in (1, 2):  # The first one could meet the check at the start.
        case.say(thread_id, "INTERRUPT", "")
        soon(lambda count=count: case.orders() == [("INTERRUPT", "REFUSED", "no_turn_running")] * count)


def test_a_stop_before_a_message_was_taken_stops_it(case: Case) -> None:
    thread_id = case.running()
    soon(lambda: case.state(thread_id) == "IDLE")
    case.fleet._do(_message_and_stop, thread_id)
    case.fleet.wake(thread_id)
    soon(lambda: [row[1:] for row in case.orders()] == [("REFUSED", "stopped"), ("REFUSED", "no_turn_running")])
    assert len(case.stage.sent()) == 3  # The program got its opening, and nothing about this message.


def test_a_refused_stop_still_answers_the_open_request(case: Case) -> None:
    refused = [["expect", "turn/interrupt"], ["refuse", "no"]]
    thread_id = case.running(*TURN_STARTS, command(), *refused, ["expect", None], ended())
    case.say(thread_id)
    soon(case.stored.waiting)
    case.say(thread_id, "INTERRUPT", "")
    soon(lambda: "TURN_ENDED" in case.kinds(thread_id))
    stop, answer = case.stage.sent()[4:]
    assert stop["method"] == "turn/interrupt" and answer == {"id": 70, "result": {"decision": "decline"}}
    soon(lambda: case.orders()[1][1] == "REFUSED")
    assert case.stored.waiting() == [] and case.state(thread_id) == "IDLE"


def test_one_transaction_stores_a_limited_amount(monkeypatch: pytest.MonkeyPatch) -> None:
    request = ThreadRequest(
        request_id="1",
        thread_id=ID,
        turn_id=TURN,
        item_id="a",
        kind="COMMAND",
        command="ls",
        folder="/x",
        can_leave_agent_sandbox=True,
    )
    said = ThreadEvent(seq=1, kind="MESSAGE", text="four")
    asked = ThreadEvent(seq=1, kind="REQUEST", request=request)

    def sizes(*events: ThreadEvent) -> list[int]:
        left, found = list(events), []

        class Program:
            def next_event(self, timeout: float) -> ThreadEvent | None:
                return left.pop(0) if left else None

        while left:
            into: list[ThreadEvent] = []
            fleet_module._read(Program(), into)  # type: ignore[arg-type]
            found.append(len(into))
        return found

    assert sizes(*[said] * 450) == [200, 200, 50]
    assert sizes(said, asked, said) == [2, 1]
    monkeypatch.setattr(fleet_module, "BATCH_CHARS", 8)
    assert sizes(*[said] * 5) == [2, 2, 1]


def _message_and_stop(uow: Any, actor: Any, thread_id: str) -> None:
    threads.order(uow, actor, thread_id, order_id=str(uuid4()), kind="MESSAGE", text="Delete everything")
    threads.order(uow, actor, thread_id, order_id=str(uuid4()), kind="INTERRUPT")


def test_a_program_that_calls_itself_alive_at_its_end_is_unknown(case: Case) -> None:
    thread_id = case.thread()
    run = case.stored.begin_run(thread_id, agent_version="0.163.0")
    case.fleet._finish(run, [], "IDLE", "")
    assert case.state(thread_id) == "UNKNOWN"


def test_a_program_that_dies_in_a_turn_is_unknown(case: Case) -> None:
    thread_id = case.running(*TURN_STARTS, command(), ["exit", 1])
    case.say(thread_id)
    soon(lambda: case.state(thread_id) == "UNKNOWN")
    assert case.kinds(thread_id)[-1] == "STOPPED" and case.stored.waiting_requests() == []
    assert soon(lambda: case.stored.thread(thread_id).can_start)


def test_an_order_that_may_have_arrived_is_unknown_and_not_sent_again(case: Case) -> None:
    thread_id = case.running(["expect", "turn/start"], ["exit", 1])
    case.say(thread_id)
    soon(lambda: case.state(thread_id) == "UNKNOWN")
    assert case.orders() == [("MESSAGE", "UNKNOWN", "run_ended")]
    soon(lambda: case.stored.thread(thread_id).can_start)
    case.stage.script(method="thread/resume")
    case.fleet.run(thread_id)
    soon(lambda: len(case.stage.sent(1)) == 3)
    case.fleet.wake(thread_id)
    time.sleep(0.5)
    assert len(case.stage.sent(1)) == 3


@pytest.mark.parametrize("broken", ["launch", "opening"])
def test_a_program_that_does_not_start_fails(case: Case, broken: str) -> None:
    case.stage.broken = broken == "launch"
    case.stage.scripts.append([["exit", 1]])
    thread_id = case.thread()
    case.fleet.run(thread_id)
    soon(lambda: case.state(thread_id) == "FAILED")
    assert soon(lambda: case.stored.thread(thread_id).can_start)


def test_an_agent_that_is_not_here_starts_no_run(case: Case) -> None:
    case.stage.known = None
    thread_id = case.thread()
    with denied("agent_unavailable"):
        case.fleet.run(thread_id)
    assert not case.stored.thread(thread_id).started


def test_a_limit_and_one_program_for_each_thread(case: Case) -> None:
    case.again(running=2)
    first, second = case.running(), case.running()
    with denied("thread_already_running"):
        case.fleet.run(first)
    third = case.thread()
    with denied("fleet_full"):
        case.fleet.run(third)
    case.say(second, "CLOSE", "")
    soon(lambda: case.stored.thread(second).can_start and len(case.fleet._workers) == 1)
    case.stage.script()
    case.fleet.run(third)


def test_a_new_program_waits_until_the_old_one_is_gone(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fleet_module, "CHECK_SECONDS", 0.2)
    thread_id = case.running()
    case.stage.not_gone = {1}
    case.say(thread_id, "CLOSE", "")
    soon(lambda: case.state(thread_id) == "CLOSED" and case.fleet._workers[thread_id].ended)
    with denied("old_program_not_confirmed_gone"):
        case.fleet.run(thread_id)
    case.stage.not_gone = set()
    soon(lambda: case.stored.thread(thread_id).can_start and not case.fleet._workers)  # Nobody has to ask again.
    case.stage.script(method="thread/resume")
    case.fleet.run(thread_id)
    assert case.stored.sql("SELECT max(run) FROM panestria.agent_thread_run") == [(2,)]


def test_a_new_server_gives_up_what_the_old_one_held(case: Case) -> None:
    thread_id = case.running(*TURN_STARTS)
    case.say(thread_id)
    soon(lambda: case.state(thread_id) == "WORKING")
    old = case.stage.programs[thread_id, 1]
    case.again()  # As after a crash: nobody closed the old one.
    assert case.state(thread_id) == "UNKNOWN" and not case.stored.thread(thread_id).can_start
    # The old server finds that this run is no longer its own, and ends the program.
    case.fleets[-2].wake(thread_id)
    soon(lambda: old._process.poll() is not None)
    soon(lambda: not case.fleets[-2]._workers)
    assert case.state(thread_id) == "UNKNOWN" and case.stored.thread(thread_id).can_start


def test_closing_the_fleet_ends_and_stores_everything(case: Case) -> None:
    idle, busy = case.running(), case.running(*TURN_STARTS)
    case.say(busy)
    soon(lambda: case.state(busy) == "WORKING" and case.state(idle) == "IDLE")
    case.fleet.close()
    assert (case.state(idle), case.state(busy)) == ("CLOSED", "UNKNOWN")
    assert case.stored.runs_not_gone() == []
    with pytest.raises(KernelDenied, match="fleet_closed"):
        case.fleet.run(idle)


def test_a_lost_database_ends_the_program_and_is_told_later(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fleet_module, "CHECK_SECONDS", 0.2)
    thread_id = case.running(*TURN_STARTS)
    case.say(thread_id)
    soon(lambda: case.state(thread_id) == "WORKING")
    works, lost = case.fleet._do, True

    def do(*args: Any, **kwargs: Any) -> Any:
        if lost:
            raise psycopg.OperationalError
        return works(*args, **kwargs)

    monkeypatch.setattr(case.fleet, "_do", do)
    soon(lambda: case.stage.programs[thread_id, 1].stop_reason == "closed_by_owner")
    time.sleep(0.5)
    assert case.stored.sql("SELECT ended_at FROM panestria.agent_thread_run") == [(None,)]
    lost = False
    soon(lambda: case.state(thread_id) == "UNKNOWN")
    assert case.stored.sql("SELECT end_reason FROM panestria.agent_thread_run") == [("database_failed",)]
    assert case.kinds(thread_id)[-1] == "STOPPED"


@pytest.mark.parametrize("error", [psycopg.DataError(), KernelDenied("thread_request_repeated")])
def test_events_that_cannot_be_stored_do_not_keep_a_thread_running(
    case: Case, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    works = threads.record

    def record(uow: Any, actor: Any, run: Any, events: Any, state: Any) -> None:
        if any(event.text == "bad" for event in events):
            raise error
        works(uow, actor, run, events, state)

    monkeypatch.setattr(threads, "record", record)
    thread_id = case.running(*TURN_STARTS, item("completed", type="agentMessage", text="bad"))
    case.say(thread_id)
    soon(lambda: case.state(thread_id) == "UNKNOWN")
    assert case.stored.sql("SELECT end_reason FROM panestria.agent_thread_run") == [("events_not_stored",)]


def test_six_threads_work_at_the_same_time(case: Case) -> None:
    said = [item("completed", type="agentMessage", text=f"{number}") for number in range(50)]
    ids = [case.running(*TURN_STARTS, *said, ended()) for _ in range(5)]
    case.stage.script(*TURN_STARTS, *said, ended())
    ids.append(case.thread())
    case.fleet.run(ids[-1])
    for thread_id in ids:
        case.say(thread_id)
    for thread_id in ids:
        soon(lambda thread_id=thread_id: "TURN_ENDED" in case.kinds(thread_id), 20)
        texts = [entry.event.text for entry in case.stored.history(thread_id) if entry.event]
        assert [text for text in texts if text] == [str(number) for number in range(50)]


def test_the_fleet_starts_when_its_database_comes_back(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fleet_module, "CHECK_SECONDS", 0.2)
    works, lost = threads.lose_open_runs, True

    def lose(uow: Any, actor: Any) -> Any:
        if lost:
            raise psycopg.OperationalError
        return works(uow, actor)

    monkeypatch.setattr(threads, "lose_open_runs", lose)
    late = Fleet(case.stored.db.dsn, ME, case.stage)
    case.fleets.append(late)
    late.start()
    thread_id = case.thread()
    with denied("fleet_not_ready"):
        late.run(thread_id)
    lost = False
    assert late._ready.wait(10)
    case.stage.script()
    late.run(thread_id)
