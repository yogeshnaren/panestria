"""The fleet with stored threads and a stand-in program: no Codex, no account and no model is used here."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from typing import Any, Literal
from uuid import uuid4

import psycopg
import pytest
import test_acp_threads as acp
from test_agent_threads import FOLDER, ME, Threads, denied, fleet  # noqa: F401
from test_codex_threads import FAKE, ID, TURN, TURN_STARTS, Play, command, ended, item

from panestria.brokers.harness.acp_threads import CURSOR, AcpThread
from panestria.brokers.harness.codex_threads import AgentLaunch, CodexThread, ThreadProtocolError
from panestria.contracts.threads import Changes, TakenChanges, ThreadEvent, ThreadRequest
from panestria.execution import fleet as fleet_module
from panestria.execution.agent_copies import Project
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
        self.projects = {FOLDER: FOLDER, "~/ledger": FOLDER}
        self.asked: list[str] = []
        self.ended: list[ThreadRun] = []  # What `gone` was asked about.
        self.late: list[ThreadRun] = []
        self.open_changes: tuple[str, ...] | None = ()
        self.runs: list[ThreadRun] = []
        self.has: set[str] = set()  # Of threads. A launch makes them.
        self.looks: list[tuple[str, str]] = []
        self.taken: list[tuple[str, str, str]] = []
        self.deleting: Callable[[], None] = lambda: None

    def script(self, *steps: Any, method: str = "thread/start") -> None:
        self.scripts.append([*self.play.opening(method), *steps])

    def version(self, agent: str) -> str:
        if self.known is None or agent not in self.agents:
            raise KernelDenied("agent_unavailable")
        return self.known

    def project(self, folder: str) -> Project:
        self.asked.append(folder)
        if folder not in self.projects:
            raise KernelDenied("agent_project_not_usable")
        return Project(
            self.projects[folder], self.open_changes, self.open_changes is not None and len(self.open_changes) > 1
        )

    def launch(self, run: ThreadRun, agent: str) -> CodexThread | AcpThread:
        self.runs.append(run)
        if self.broken:
            raise OSError("no program")
        number = len(self.programs)
        script = self.folder / f"steps-{number}.json"
        # Every conversation has a vendor id of its own, and keeps it.
        vendor_id, steps = run.vendor_thread_id or f"vendor-{number}", json.dumps(self.scripts.pop(0))
        script.write_text(steps.replace(ID, vendor_id).replace(acp.ID, vendor_id))
        argv = (sys.executable, "-I", str(FAKE), str(script), str(self.folder / f"record-{number}"))
        launch = AgentLaunch(argv, self.folder, {}, "0.163.0")
        cursor = agent == "cursor"
        program = AcpThread(CURSOR, launch, answer_seconds=5) if cursor else CodexThread(launch, answer_seconds=5)
        self.programs[run.thread_id, run.number] = program
        self.has.add(run.thread_id)
        return program

    def files(self, thread_id: str) -> Literal["HERE"] | None:
        return "HERE" if thread_id in self.has else None

    def delete_files(self, thread_id: str) -> None:
        self.deleting()
        self.has.discard(thread_id)

    def changes(self, thread_id: str, folder: str) -> Changes:
        found = Changes(
            thread_id=thread_id, tree="0" * 40, files=(), count=0, left_out=(), more_left_out=False, branch=None
        )
        self.looks.append((thread_id, folder))
        return found

    def take_changes(self, thread_id: str, folder: str, tree: str, message: str) -> TakenChanges:
        if tree != "0" * 40:
            raise KernelDenied("agent_changes_moved")
        self.taken.append((thread_id, folder, message))
        return TakenChanges(thread_id=thread_id, branch="panestria/1", commit="1" * 40)

    def gone(self, run: ThreadRun) -> bool:
        program = self.programs.get((run.thread_id, run.number))
        self.ended.append(run)
        return run.number not in self.not_gone and (program is None or program._process.poll() is not None)

    def left(self) -> list[ThreadRun]:
        return self.late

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
    monkeypatch.setattr(fleet_module.threads.record, "__kwdefaults__", {"answer_seconds": 1, "again": False})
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
    stop = [["expect", "turn/interrupt"], ["answer", {}], ended("interrupted")]
    thread_id = case.running(*TURN_STARTS, *STEERED, *stop)
    for kind, text in (("MESSAGE", "Go"), ("STEER", "Also this"), ("INTERRUPT", "")):
        identity = case.say(thread_id, kind, text)
        soon(
            lambda identity=identity: case.stored.sql(
                "SELECT 1 FROM panestria.agent_thread_order WHERE id=%s AND state='DONE'", identity
            )
        )
    soon(lambda: case.state(thread_id) == "IDLE")
    assert [entry.event.result for entry in case.stored.history(thread_id) if entry.event][-1] == "INTERRUPTED"


STEERED = [["expect", "turn/steer"], ["answer", {"turnId": TURN}]]


def texts(case: Case) -> list[tuple[str, str]]:
    """What the program was told in words, and how."""
    sent = [one for one in case.stage.sent() if one.get("method") in ("turn/start", "turn/steer")]
    return [(one["method"], one["params"]["input"][0]["text"]) for one in sent]


def test_two_messages_before_the_program_is_ready_go_to_one_turn(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    """The owner starts work and adds a sentence at once. Nobody could know then that a turn would run."""
    ready, launch = threading.Event(), case.stage.launch
    monkeypatch.setattr(case.stage, "launch", lambda run, agent: ready.wait(10) and launch(run, agent))
    thread_id = case.running(*TURN_STARTS, *STEERED, ended())
    case.say(thread_id, text="Move the files")
    case.say(thread_id, text="But do not delete the old ones")
    ready.set()
    soon(lambda: case.orders() == [("MESSAGE", "DONE", None)] * 2)
    assert texts(case) == [("turn/start", "Move the files"), ("turn/steer", "But do not delete the old ones")]


def test_a_message_for_a_turn_that_has_ended_begins_another(case: Case) -> None:
    thread_id = case.running(*TURN_STARTS, ended())
    case.say(thread_id, "STEER", "Go")
    soon(lambda: case.orders() == [("STEER", "DONE", None)])
    assert texts(case) == [("turn/start", "Go")]


def test_a_message_that_crosses_the_end_of_its_turn_begins_another(case: Case) -> None:
    again = json.loads(json.dumps([*TURN_STARTS, ended()]).replace(TURN, "turn-2"))
    thread_id = case.running(*TURN_STARTS, ["expect", "turn/steer"], ended(), ["refuse", "no"], *again)
    case.say(thread_id)
    soon(lambda: case.state(thread_id) == "WORKING")
    case.say(thread_id, "STEER", "Also this")
    soon(lambda: case.orders() == [("MESSAGE", "DONE", None), ("STEER", "DONE", None)])
    assert texts(case) == [("turn/start", "Go"), ("turn/steer", "Also this"), ("turn/start", "Also this")]


@pytest.mark.parametrize("agent", ["codex", "cursor"])
def test_a_message_after_a_stop_waits_for_the_end_of_the_turn(case: Case, agent: str) -> None:
    """ "Stop. Do this instead." The turn that is being stopped could still take the second part, and never read it."""
    case.stage.agents.add("cursor")
    if agent == "codex":
        again = json.loads(json.dumps([*TURN_STARTS, ended()]).replace(TURN, "turn-2"))
        thread_id = case.running(
            *TURN_STARTS, ["expect", "turn/interrupt"], ["answer", {}], ["sleep", 1], ended("interrupted"), *again
        )
    else:
        stop = [["expect", "session/cancel"], ["sleep", 1], acp.ended("cancelled")]
        second = ["say", {"id": acp.PROMPT + 1, "result": {"stopReason": "end_turn"}}]
        case.stage.scripts.append([*acp.NEW, acp.GO, *stop, acp.GO, second])
        thread_id = str(case.stored.create(agent="cursor", title="Fix the login"))
        case.fleet.run(thread_id)
    case.say(thread_id)
    soon(lambda: case.state(thread_id) == "WORKING")
    case.say(thread_id, "INTERRUPT", "")
    soon(lambda: case.orders()[1:] == [("INTERRUPT", "DONE", None)])
    case.say(thread_id, "STEER", "Do this instead")
    time.sleep(0.4)
    assert case.orders()[2:] == [("STEER", "WAITING", None)] and case.state(thread_id) == "WORKING"
    begun = time.monotonic()
    soon(lambda: case.orders()[2:] == [("STEER", "DONE", None)])
    assert time.monotonic() - begun < 3  # At the end of the turn, and not only when the server looks again by itself.
    soon(lambda: case.state(thread_id) == "IDLE")
    if agent == "codex":
        assert texts(case) == [("turn/start", "Go"), ("turn/start", "Do this instead")]


def test_a_second_stop_and_the_end_do_not_wait_for_the_first(case: Case) -> None:
    """A program can take a stop and go on all the same."""
    stop = [["expect", "turn/interrupt"], ["answer", {}]]
    thread_id = case.running(*TURN_STARTS, *stop, *stop, ["sleep", 30])
    case.say(thread_id)
    soon(lambda: case.state(thread_id) == "WORKING")
    case.say(thread_id, "INTERRUPT", "")
    soon(lambda: case.orders()[1:] == [("INTERRUPT", "DONE", None)])
    case.say(thread_id, "STEER", "Do this instead")
    case.say(thread_id, "INTERRUPT", "")
    soon(lambda: case.orders()[2:] == [("STEER", "REFUSED", "stopped"), ("INTERRUPT", "DONE", None)])
    case.say(thread_id, "CLOSE", "")
    soon(lambda: case.stored.thread(thread_id).can_start)
    assert case.orders()[-1] == ("CLOSE", "DONE", None)


def test_after_a_refused_stop_a_message_joins_the_turn(case: Case) -> None:
    refused = [["expect", "turn/interrupt"], ["refuse", "no"]]
    thread_id = case.running(*TURN_STARTS, *refused, *STEERED, ["sleep", 30])
    case.say(thread_id)
    soon(lambda: case.state(thread_id) == "WORKING")
    case.say(thread_id, "INTERRUPT", "")
    soon(lambda: case.orders()[1:] == [("INTERRUPT", "REFUSED", "interrupt_refused")])
    case.say(thread_id, "STEER", "Also this")
    soon(lambda: case.orders()[2:] == [("STEER", "DONE", None)])


def test_a_question_is_not_the_end_of_a_stopped_turn(case: Case) -> None:
    again = json.loads(json.dumps([*TURN_STARTS, ended()]).replace(TURN, "turn-2"))
    stop = [["expect", "turn/interrupt"], ["answer", {}], command(), ["sleep", 1], ended("interrupted")]
    thread_id = case.running(*TURN_STARTS, *stop, *again)
    case.say(thread_id)
    soon(lambda: case.state(thread_id) == "WORKING")
    case.say(thread_id, "INTERRUPT", "")
    soon(lambda: case.state(thread_id) == "NEEDS_YOU")
    case.say(thread_id, "STEER", "Do this instead")
    time.sleep(0.4)
    assert case.orders()[2:] == [("STEER", "WAITING", None)] and case.state(thread_id) == "NEEDS_YOU"
    soon(lambda: case.orders()[2:] == [("STEER", "DONE", None)])
    assert texts(case) == [("turn/start", "Go"), ("turn/start", "Do this instead")]


@pytest.mark.parametrize("kind,ways", [("STEER", ["steer", "send"] * 2), ("MESSAGE", ["send", "steer"] * 2)])
def test_a_message_is_tried_three_times(kind: str, ways: list[str]) -> None:
    """A turn can end after the first try, and another one can begin by itself before the second."""
    tried: list[str] = []

    class Moving:
        def __getattr__(self, way: str) -> object:
            def take(text: str) -> None:
                tried.append(way)
                if len(tried) < 3:
                    raise ThreadProtocolError("steer_refused" if way == "steer" else "thread_not_idle")

            return take

    fleet_module._say(Moving(), threads.Order("1", kind, "Go"))
    assert tried == ways[:3]


def test_an_agent_that_takes_nothing_during_its_turn_says_so(case: Case) -> None:
    case.stage.agents.add("cursor")
    case.stage.scripts.append([*acp.NEW, acp.GO, ["sleep", 0.5], acp.ended(), acp.GO])
    thread_id = str(case.stored.create(agent="cursor", title="Fix the login"))
    case.fleet.run(thread_id)
    case.say(thread_id)
    case.say(thread_id, text="Also this")
    soon(lambda: case.orders() == [("MESSAGE", "DONE", None), ("MESSAGE", "REFUSED", "thread_not_idle")])
    soon(lambda: "TURN_ENDED" in case.kinds(thread_id))  # Until the start is stored, the state is the old "IDLE".
    case.say(thread_id, "STEER", "Now this")
    soon(lambda: case.orders()[2:] == [("STEER", "DONE", None)])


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
    changed = ThreadEvent(seq=1, kind="FILES", files=("four", "more"), text="")
    assert sizes(*[changed] * 3) == [1, 1, 1] and fleet_module._fitting([changed] * 3) == 1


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


def test_closing_waits_a_moment_for_what_it_has_ended(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    """Docker can need a moment to remove a container that has ended."""
    thread_id, looks, asked = case.running(), case.stage.gone, list[float]()

    def gone(run: ThreadRun) -> bool:
        if case.stage.programs[thread_id, 1].stop_reason is not None:
            asked.append(time.monotonic())
        return len(asked) > 3 and looks(run)

    monkeypatch.setattr(case.stage, "gone", gone)
    case.fleet.close()
    assert case.stored.runs_not_gone() == [] and len(asked) == 4


def test_files_are_deleted_only_when_no_program_can_use_them(case: Case) -> None:
    thread_id = case.running()
    soon(lambda: case.stage.programs)
    with denied("thread_already_running"):
        case.fleet.delete_files(thread_id)
    case.stage.not_gone.add(1)
    case.stage.programs[thread_id, 1].close()
    soon(lambda: case.fleet._workers[thread_id].ended)
    with denied("old_program_not_confirmed_gone"):
        case.fleet.delete_files(thread_id.upper())
    assert case.fleet.files(thread_id)

    case.stage.not_gone.clear()
    case.fleet.close()
    case.fleets.append(server := Fleet(case.stored.db.dsn, ME, case.stage))
    with denied("fleet_not_ready"):  # An earlier server can have left a program.
        server.delete_files(thread_id)
    server.start()
    assert server._ready.wait(10)

    def deleting() -> None:
        with denied("thread_files_being_deleted"):
            server.run(thread_id)
        with denied("thread_files_being_deleted"):
            server.delete_files(thread_id)
        raise OSError("the disk is broken")

    case.stage.deleting = deleting
    with pytest.raises(OSError, match="broken"):
        server.delete_files(thread_id)
    case.stage.deleting = lambda: None
    server.delete_files(thread_id.upper())  # The attempt that failed holds nothing.
    assert not server.files(thread_id) and not server._workers

    with psycopg.connect(case.stored.db.dsn) as db:  # A program of a server that this one does not know.
        db.execute("SET session_replication_role=replica")
        db.execute("UPDATE panestria.agent_thread_run SET ended_at=NULL,end_state=NULL,end_reason=NULL,gone_at=NULL")
    case.stage.has.add(thread_id)
    with denied("thread_already_running"):
        server.delete_files(thread_id)
    assert server.files(thread_id) and not server._workers


def test_files_can_be_deleted_while_every_place_is_taken(case: Case) -> None:
    server = case.again(running=1)
    done, works = case.thread(), case.thread()
    case.stage.has.add(done)
    case.stage.script()
    case.stage.deleting = lambda: server.run(works)  # A deletion takes no place either.
    server.delete_files(done)
    case.stage.deleting = lambda: None
    case.stage.has.add(done)
    server.delete_files(done)
    assert not server.files(done)


def test_closing_does_not_wait_for_ever(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fleet_module, "LAST_SECONDS", 0.5)
    thread_id = case.running()
    case.stage.not_gone.add(1)
    began = time.monotonic()
    case.fleet.close()
    assert 0.5 <= time.monotonic() - began < 5 and not case.fleet._workers
    assert [run.thread_id for run in case.stored.runs_not_gone()] == [thread_id]  # The next server asks again.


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


@pytest.mark.parametrize(
    "error", [psycopg.DataError(), KernelDenied("thread_request_repeated"), psycopg.OperationalError("too much")]
)
def test_events_that_cannot_be_stored_do_not_keep_a_thread_running(
    case: Case, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    works = threads.record

    def record(uow: Any, actor: Any, run: Any, events: Any, state: Any, **kwargs: Any) -> None:
        if any(event.text == "bad" for event in events):
            raise error
        works(uow, actor, run, events, state, **kwargs)

    monkeypatch.setattr(threads, "record", record)
    monkeypatch.setattr(fleet_module, "CHECK_SECONDS", 0.1)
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


# What goes wrong at the worst moment.


@pytest.mark.parametrize("stop", ["INTERRUPT", "CLOSE"])
def test_a_stop_overtakes_a_yes_that_was_not_handed_over(case: Case, stop: str) -> None:
    interrupted = [["expect", "turn/interrupt"], ["answer", {}], ["expect", None], ended("interrupted")]
    thread_id = case.running(*TURN_STARTS, command(), *(interrupted if stop == "INTERRUPT" else [["wait", 5]]))
    case.say(thread_id)
    (request,) = soon(case.stored.waiting)
    case.stored.decide(request.id, sha256=request.sha256, allow=True)
    case.say(thread_id, stop, "")
    soon(lambda: case.orders()[-1] == (stop, "DONE", None))
    soon(lambda: case.state(thread_id) in ("IDLE", "UNKNOWN"))
    answers = [message["result"] for message in case.stage.sent() if message.get("id") == 70]
    assert answers == ([{"decision": "decline"}] if stop == "INTERRUPT" else [])


def test_no_yes_goes_out_while_a_stop_waits(case: Case) -> None:
    run = case.stored.started()
    asked = case.stored.asked(run)
    case.stored.decide(asked.id, sha256=asked.sha256, allow=True)
    case.stored.order(run.thread_id, order_id=str(uuid4()), kind="INTERRUPT")
    assert case.stored.take_answers(run) == []
    assert [answer.allow for answer in case.stored.take_order(run).answers] == [False]


@pytest.mark.parametrize("what", ["order", "request"])
def test_nothing_reaches_the_program_before_it_is_stored(case: Case, what: str) -> None:
    """The database refuses at the commit, which is the last moment."""
    thread_id = case.running(*TURN_STARTS, command(), ["expect", None], ended())
    if what == "request":
        case.say(thread_id)
        soon(case.stored.waiting)
    change = "NEW.state='TAKEN'" if what == "order" else "NEW.delivered_at IS NOT NULL"
    case.stored.sql(
        "CREATE FUNCTION panestria.refuse_commit() RETURNS trigger LANGUAGE plpgsql AS"
        " $$ BEGIN RAISE EXCEPTION 'refused'; END $$"
    )
    case.stored.sql(
        f"CREATE CONSTRAINT TRIGGER refuse_commit AFTER UPDATE ON panestria.agent_thread_{what}"
        f" DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN ({change}) EXECUTE FUNCTION panestria.refuse_commit()"
    )
    soon(lambda: len(case.stage.sent()) == (3 if what == "order" else 4))
    sent = len(case.stage.sent())
    if what == "order":
        case.say(thread_id)
    else:
        (request,) = case.stored.waiting()
        case.stored.decide(request.id, sha256=request.sha256, allow=True)
        case.fleet.wake(thread_id)
    soon(lambda: case.state(thread_id) in ("CLOSED", "UNKNOWN"))
    assert len(case.stage.sent()) == sent


def test_an_order_that_comes_during_the_hand_over_is_not_forgotten(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fleet_module, "CHECK_SECONDS", 600)
    works, late = threads.take_answers, []

    def take_answers(uow: Any, actor: Any, run: Any) -> Any:
        found = works(uow, actor, run)
        if not late:
            late.append(case.say(run.thread_id, "INTERRUPT", ""))
        return found

    monkeypatch.setattr(threads, "take_answers", take_answers)
    case.running()
    soon(lambda: case.orders() == [("INTERRUPT", "REFUSED", "no_turn_running")])


def test_an_answer_that_the_program_does_not_take_changes_nothing(case: Case) -> None:
    thread_id = case.running(*TURN_STARTS, command(), ["wait", 5])
    case.say(thread_id)
    (request,) = soon(case.stored.waiting)

    def answer(*args: Any) -> None:
        raise ThreadProtocolError("request_not_waiting")

    case.stage.programs[thread_id, 1].answer = answer
    case.stored.decide(request.id, sha256=request.sha256, allow=False)
    case.fleet.wake(thread_id)
    soon(lambda: case.stored.sql("SELECT 1 FROM panestria.agent_thread_request WHERE delivered_at IS NOT NULL"))
    time.sleep(0.3)
    assert not case.stage.programs[thread_id, 1].stop_reason and case.state(thread_id) == "NEEDS_YOU"


class Ended:
    """A program that has stopped, with everything that it still had to say."""

    def __init__(self, events: list[ThreadEvent]) -> None:
        self.left, self.state, self.stop_reason = events, "IDLE", ""

    def open(self) -> str:
        self.state, self.stop_reason = "UNKNOWN", "events_not_read"
        return "v"

    def next_event(self, timeout: float) -> ThreadEvent | None:
        return self.left.pop(0) if self.left else None

    def close(self) -> None:
        pass


def test_the_last_events_are_stored_in_parts(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    """As much as an adapter keeps, in letters that need the most room in the database."""
    works, sizes = threads.record, []

    def record(uow: Any, actor: Any, run: Any, events: Any, state: Any, **kwargs: Any) -> None:
        sizes.append(sum(len(event.text) for event in events))
        works(uow, actor, run, events, state, **kwargs)

    monkeypatch.setattr(threads, "record", record)
    said = [ThreadEvent(seq=seq, kind="MESSAGE", text="\U0001f6a2" * 65536) for seq in range(1, 129)]
    monkeypatch.setattr(case.stage, "launch", lambda run, agent: Ended(said))
    thread_id = case.thread()
    case.fleet.run(thread_id)
    soon(lambda: case.state(thread_id) == "UNKNOWN", 60)
    assert case.stored.sql("SELECT end_reason FROM panestria.agent_thread_run") == [("events_not_read",)]
    assert case.stored.sql("SELECT count(*) FROM panestria.agent_thread_event") == [(128,)]
    assert max(sizes) <= fleet_module.BATCH_CHARS


def test_a_zero_character_loses_nothing(case: Case) -> None:
    thread_id = case.running(*TURN_STARTS, ended(), item("completed", type="agentMessage", text="a\0b"))
    case.say(thread_id)
    soon(lambda: any(entry.event and entry.event.text == "a\0b" for entry in case.stored.history(thread_id)))
    case.say(thread_id, "CLOSE", "")
    soon(lambda: case.state(thread_id) == "CLOSED")
    assert case.stored.sql("SELECT end_reason FROM panestria.agent_thread_run") == [("closed_by_owner",)]
    assert case.kinds(thread_id)[-1] == "STOPPED"


def test_a_thread_is_the_same_in_every_spelling(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fleet_module, "CHECK_SECONDS", 600)
    case.stage.script()
    thread_id, case.stage.not_gone = case.thread(), {1}
    case.fleet.run(thread_id.upper())
    soon(lambda: case.state(thread_id) == "IDLE")
    time.sleep(3 * fleet_module.LOOK_SECONDS)  # The first look for orders is over.
    case.stored.order(thread_id, order_id=str(uuid4()), kind="CLOSE")
    case.fleet.wake(thread_id.upper())
    soon(lambda: case.state(thread_id) == "CLOSED")
    assert soon(lambda: case.fleet._workers[thread_id].ended)  # It keeps its place.
    case.stage.not_gone.clear()  # Else the end of the fleet waits for it.


def test_a_thread_that_somebody_else_holds_loses_no_events(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fleet_module, "CHECK_SECONDS", 0.05)
    monkeypatch.setattr(fleet_module, "ATTEMPTS", 1)
    works, tries = case.fleet._do, []

    def do(work: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return works(work, *args, **kwargs)
        except psycopg.OperationalError:
            tries.append(work)
            raise

    thread_id = case.running(*TURN_STARTS, ["wait", 60])
    case.say(thread_id)
    soon(lambda: case.state(thread_id) == "WORKING")
    monkeypatch.setattr(case.fleet, "_do", do)
    with psycopg.connect(case.stored.db.dsn) as other:
        other.execute("SET lock_timeout=0")
        with other.transaction():
            other.execute("SELECT 1 FROM panestria.agent_thread WHERE id=%s FOR UPDATE", (thread_id,))
            case.stage.programs[thread_id, 1].close()
            soon(lambda: tries.count(threads.check_open) >= 1, 60)
    soon(lambda: case.kinds(thread_id)[-1] == "STOPPED")
    assert case.stored.sql("SELECT end_reason FROM panestria.agent_thread_run") != [("events_not_stored",)]


def test_one_failed_start_does_not_touch_the_other_threads(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    other = case.running()
    soon(lambda: case.state(other) == "IDLE")
    _answer_is_lost(case, monkeypatch, threads.begin_run)
    with pytest.raises(psycopg.OperationalError):
        case.fleet.run(failed := case.thread())
    soon(lambda: case.state(failed) == "UNKNOWN")
    assert case.state(other) == "IDLE" and not case.stored.thread(other).can_start


def _answer_is_lost(case: Case, monkeypatch: pytest.MonkeyPatch, work: Any, *, times: int = 1) -> None:
    """The commit works, but the server does not hear of it."""
    works, left = case.fleet._do, [None] * times

    def do(asked: Any, *args: Any, **kwargs: Any) -> Any:
        found = works(asked, *args, **kwargs)
        if asked is work and left:
            left.pop()
            raise psycopg.OperationalError("answer lost")
        return found

    monkeypatch.setattr(case.fleet, "_do", do)


@pytest.mark.parametrize("last", [item("completed", type="agentMessage", text="Done."), command()])
def test_events_whose_answer_was_lost_are_stored_once(case: Case, monkeypatch: pytest.MonkeyPatch, last: Any) -> None:
    thread_id = case.running(*TURN_STARTS, last)
    _answer_is_lost(case, monkeypatch, threads.record)
    case.say(thread_id)
    soon(lambda: case.state(thread_id) == "UNKNOWN")
    seqs = [entry.event.seq for entry in case.stored.history(thread_id) if entry.event]
    assert seqs == list(range(1, len(seqs) + 1)) and case.kinds(thread_id)[-1] == "STOPPED"
    assert case.stored.sql("SELECT end_reason FROM panestria.agent_thread_run") == [("database_failed",)]


def test_a_start_whose_answer_was_lost_does_not_block_the_thread(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    _answer_is_lost(case, monkeypatch, threads.begin_run)
    thread_id = case.thread()
    with pytest.raises(psycopg.OperationalError):
        case.fleet.run(thread_id)
    soon(lambda: not case.fleet._workers and case.stored.thread(thread_id).can_start)
    assert not case.stage.programs and case.state(thread_id) == "UNKNOWN"
    case.stage.script()
    case.fleet.run(thread_id)


def test_without_a_free_system_thread_nothing_is_stored(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    def start(self: Any) -> None:
        raise RuntimeError("can't start new thread")

    thread_id = case.thread()
    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", start)
        with pytest.raises(RuntimeError):
            case.fleet.run(thread_id)
    assert not case.stored.thread(thread_id).started
    case.stage.script()
    case.fleet.run(thread_id)


def test_who_cannot_look_does_not_say_gone(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fleet_module, "CHECK_SECONDS", 0.1)
    case.again(running=1)
    thread_id, second = case.running(), case.thread()
    looks = case.stage.gone

    def gone(run: ThreadRun) -> bool:
        raise OSError("no Docker")

    monkeypatch.setattr(case.stage, "gone", gone)
    case.say(thread_id, "CLOSE", "")
    soon(lambda: case.state(thread_id) == "CLOSED")
    time.sleep(0.4)
    with denied("fleet_full"):
        case.fleet.run(second)
    monkeypatch.setattr(case.stage, "gone", looks)
    soon(lambda: case.stored.thread(thread_id).can_start and not case.fleet._workers)


def test_a_program_that_cannot_be_closed_still_ends(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    thread_id = case.running()
    soon(lambda: case.state(thread_id) == "IDLE")
    program = case.stage.programs[thread_id, 1]
    closes = program.close

    def close() -> None:
        closes()
        raise subprocess.TimeoutExpired("agent", 2)

    with monkeypatch.context() as patch:
        patch.setattr(program, "close", close)
        case.say(thread_id, "CLOSE", "")
        soon(lambda: case.stored.thread(thread_id).can_start and not case.fleet._workers)
    assert case.stored.sql("SELECT end_state,end_reason FROM panestria.agent_thread_run") == [
        ("CLOSED", "closed_by_owner")
    ]
    assert case.kinds(thread_id)[-1] == "STOPPED"


def test_what_an_earlier_server_left_behind_takes_a_place(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fleet_module, "CHECK_SECONDS", 0.1)
    case.stage.not_gone = {1}
    old = case.stored.started()
    case.again(running=1)
    thread_id = case.thread()
    with denied("fleet_full"):
        case.fleet.run(thread_id)
    with denied("old_program_not_confirmed_gone"):
        case.fleet.run(old.thread_id)
    case.stage.not_gone = set()
    soon(lambda: case.stored.thread(old.thread_id).can_start)  # The new server keeps looking.
    case.stage.script()
    case.fleet.run(thread_id)


def test_what_came_after_a_run_was_gone_is_removed_by_the_next_server(
    case: Case, caplog: pytest.LogCaptureFixture
) -> None:
    """Docker can still make what was asked for too late. What this database does not know is left alone."""
    gone, unknown = case.stored.started(), ThreadRun(str(uuid4()), 1, None, None)
    case.stored.end_run(gone, "FAILED", "start_failed")
    case.stored.confirm_gone(gone)
    case.stage.late = [unknown, gone]
    case.again()
    soon(lambda: case.stage.ended)
    assert [run.thread_id for run in case.stage.ended] == [gone.thread_id]

    # It is said when that does not work.
    case.stage.not_gone = {gone.number}
    case.again()
    soon(lambda: f"{gone.thread_id}.{gone.number}" in caplog.text)
    assert "agent_leftovers_stay" in caplog.text


def test_no_program_starts_after_the_fleet_has_closed(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    works, inside, go = case.fleet._do, threading.Event(), threading.Event()

    def do(work: Any, *args: Any, **kwargs: Any) -> Any:
        if work is threads.begin_run:
            inside.set()
            go.wait(10)
        return works(work, *args, **kwargs)

    monkeypatch.setattr(case.fleet, "_do", do)
    case.stage.script()
    thread_id = case.thread()
    starter = threading.Thread(target=case.fleet.run, args=(thread_id,))
    closer = threading.Thread(target=case.fleet.close)
    starter.start()
    assert inside.wait(5)
    closer.start()
    time.sleep(0.2)
    assert closer.is_alive()  # It waits for what has begun.
    go.set()
    closer.join(10)
    starter.join(10)
    assert not closer.is_alive() and not case.stage.programs
    assert case.stored.sql("SELECT end_state,end_reason FROM panestria.agent_thread_run") == [
        ("FAILED", "fleet_closed")
    ]


def test_closing_does_not_wait_for_an_answer_of_the_program(case: Case) -> None:
    thread_id = case.running(["expect", "turn/start"], ["wait", 60])
    case.say(thread_id)
    soon(lambda: len(case.stage.sent()) == 4)
    began = time.monotonic()
    case.fleet.close()
    assert time.monotonic() - began < 4 and case.stage.programs[thread_id, 1]._process.poll() is not None


@pytest.mark.parametrize("error", [psycopg.OperationalError(), KernelDenied("not_found"), OSError()])
def test_a_fleet_that_cannot_begin_tries_again_until_it_is_closed(
    case: Case, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    monkeypatch.setattr(fleet_module, "CHECK_SECONDS", 0.1)
    tries = []

    def lose(*args: Any) -> Any:
        tries.append(1)
        raise error

    monkeypatch.setattr(threads, "lose_open_runs", lose)
    late = Fleet(case.stored.db.dsn, ME, case.stage)
    late.start()
    soon(lambda: len(tries) > 2)
    late.close()
    time.sleep(0.3)
    count = len(tries)
    time.sleep(0.3)
    assert len(tries) == count and not late._ready.is_set()


def test_closing_without_a_database_does_not_wait_for_it(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    thread_id = case.running()
    soon(lambda: case.state(thread_id) == "IDLE")

    def do(*args: Any, **kwargs: Any) -> Any:
        raise psycopg.OperationalError

    with monkeypatch.context() as patch:
        patch.setattr(case.fleet, "_do", do)
        began = time.monotonic()
        case.fleet.close()
        assert time.monotonic() - began < 5 and not case.fleet._workers
    case.again()  # The next server finds the run open and gives it up.
    assert case.state(thread_id) == "UNKNOWN"
