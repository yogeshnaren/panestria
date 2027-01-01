"""Keeps agent threads running: what a program reports goes to the database, what the owner orders goes to the program.

Each running thread has one worker here. A worker always stores first and then acts: a run is stored before its program
starts, and an order or an answer is marked as handed over before the program gets it (`kernel/threads.py`).

This module does not choose how a program is started or isolated. The `Launcher` does, and only it can say that a
program is gone, with everything that it started.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import Future
from typing import Any, Literal, Protocol, TypeVar, get_args
from uuid import UUID

import psycopg

from panestria.brokers.harness.codex_threads import ThreadProtocolError
from panestria.connection_pool import ConnectionPool
from panestria.contracts.threads import (
    AgentKind,
    AgentStatus,
    Changes,
    LastWords,
    TakenChanges,
    ThreadEvent,
    ThreadState,
    ThreadSummary,
)
from panestria.execution.agent_copies import Project
from panestria.failure_log import report, report_repeated, say
from panestria.kernel import threads
from panestria.kernel.errors import KernelDenied
from panestria.kernel.goals import Actor
from panestria.kernel.threads import Answer, Order, ThreadRun
from panestria.kernel.uow import UnitOfWork

T = TypeVar("T")
RUNNING = 6
BATCH = 200
BATCH_CHARS = 1024 * 1024
SAID_CHARS = 300  # Of the last words of an agent.
ATTEMPTS = 3  # To store events that a working database does not take.
LOOK_SECONDS = 0.1  # So long an order waits after `wake`, unless the program still owes an answer to an earlier one.
CHECK_SECONDS = 5.0  # Without `wake`, and for answers whose time is over.
LAST_SECONDS = 10.0  # So long a server that stops still asks whether its programs are gone.
_LIVE = ("IDLE", "WORKING", "NEEDS_YOU", "STILL_RUNNING")
_IN_TURN = ("WORKING", "NEEDS_YOU")
_NOT_TAKEN = ("thread_not_idle", "no_turn_running", "steer_refused", "steer_not_supported")  # A message, for certain.


class AgentProgram(Protocol):
    """What the adapter of every vendor offers."""

    @property
    def state(self) -> ThreadState: ...
    @property
    def stop_reason(self) -> str: ...
    def open(self) -> str: ...
    def resume(self, thread_id: str) -> str: ...
    def send(self, text: str) -> None: ...
    def steer(self, text: str) -> None: ...
    def interrupt(self) -> None: ...
    def answer(self, request_id: str, request_sha256: str, allow: bool) -> None: ...
    def next_event(self, timeout: float) -> ThreadEvent | None: ...
    def close(self) -> None: ...


class Launcher(Protocol):
    def version(self, agent: AgentKind) -> str:
        """The pinned version. `KernelDenied` if this agent cannot be used here.

        It is asked often, so it takes milliseconds, or a few seconds if what it needs does not answer.
        """
        ...

    def project(self, folder: str) -> Project:
        """What a thread would work on. `KernelDenied` if no thread can work on it."""
        ...

    def launch(self, run: ThreadRun, agent: AgentKind) -> AgentProgram: ...

    def gone(self, run: ThreadRun) -> bool:
        """End whatever is left of this run, and say whether it is certain that nothing is.

        It waits for that end, which can take seconds. After a no, ask again. It can be asked at any time, by two at
        once, and for a run of an earlier server.
        """
        ...

    def left(self) -> list[ThreadRun]:
        """Of which runs something is still there, in the same project. It can be of a run that was gone already, if
        what was asked for came only after that.
        """
        ...

    def files(self, thread_id: str) -> Literal["HERE", "PART"] | None:
        """What is on the disk of this thread only. PART: a deletion was cut off, and the copy is not whole any more."""
        ...

    def delete_files(self, thread_id: str) -> None:
        """Delete that. No program of this thread runs then. It can be asked again, also if nothing is there.

        `KernelDenied` if anything is left.
        """
        ...

    def changes(self, thread_id: str, folder: str) -> Changes:
        """What the agent changed in its copy of the project in `folder`. It can take a minute, and changes nothing."""
        ...

    def take_changes(self, thread_id: str, folder: str, tree: str, message: str) -> TakenChanges:
        """A new branch in the project with exactly what `changes` named `tree`. Twice gives the same branch."""
        ...


class _Worker:
    def __init__(self) -> None:
        self.wake = threading.Event()
        self.ended = False  # Only its program is not confirmed as gone yet.
        self.deletes = False  # There is no program. It holds the thread while its files are deleted.
        self.program: AgentProgram | None = None
        self.stopping = False  # The program has taken a stop, and its turn has not ended yet.
        self.stored: Future[None] = Future()  # Whether there is a run now.
        self.said: LastWords | None = None


class Fleet:
    def __init__(self, dsn: str, actor: Actor, launcher: Launcher, *, running: int = RUNNING) -> None:
        self._actor, self._launcher, self._limit = actor, launcher, running
        self._pool = ConnectionPool(
            dsn,
            connect_timeout=2,
            options="-c statement_timeout=5000 -c lock_timeout=5000 -c idle_in_transaction_session_timeout=10000",
        )
        self._lock = threading.Condition()  # Notified when a place is free.
        self._workers: dict[str, _Worker] = {}
        self._closing = threading.Event()
        self._ready = threading.Event()

    def start(self) -> None:
        """Give up what an earlier server held. `run` works after that; the new server does not wait for it."""
        threading.Thread(target=self._take_over, daemon=True, name="panestria-agent-takeover").start()

    def _take_over(self) -> None:
        while not self._ready.is_set():
            try:
                self._do(threads.lose_open_runs)
                self._ready.set()
            except Exception:  # Whatever it is, without this step no agent can start.
                if self._closing.wait(CHECK_SECONDS):
                    return
        self._until_gone()
        if not self._closing.is_set():
            self._remove_late()

    def _remove_late(self) -> None:
        """What came after its run was gone. It does nothing, but it takes room. The next server looks again."""
        try:
            for run in self._launcher.left():
                if self._do(threads.is_gone, run) and not self._is_gone(run):
                    say("agent_leftovers_stay", run=f"{run.thread_id}.{run.number}")
        except Exception as error:
            report("agent_leftovers_stay", error)

    @property
    def limit(self) -> int:
        return self._limit

    def agents(self) -> tuple[AgentStatus, ...]:
        return tuple(AgentStatus(agent=agent, reason=self._why_not(agent)) for agent in get_args(AgentKind))

    def said(self) -> dict[str, LastWords]:
        """What each running agent said last. An agent wrote this, and nobody has checked it."""
        with self._lock:
            return {name: one.said for name, one in self._workers.items() if one.said is not None and not one.ended}

    def project(self, folder: str) -> Project:
        """This folder, if a thread can work on it. Ask before there is a thread, which would stay."""
        return self._launcher.project(folder)

    def _why_not(self, agent: AgentKind) -> str:
        try:
            self._version(agent)
        except KernelDenied as error:
            return error.code
        return ""

    def _version(self, agent: AgentKind) -> str:
        """An agent that cannot be looked at is like one that is not here. The log says why."""
        try:
            return self._launcher.version(agent)
        except KernelDenied:
            raise
        except Exception as error:  # The owner still needs the overview, for example to answer another agent.
            report_repeated("agent_check_failed", error, agent=agent)
            raise KernelDenied("agent_unavailable") from error

    def run(self, thread_id: str) -> None:
        """Start a program for this thread, or a new one that continues it."""
        if not self._ready.is_set():
            raise KernelDenied("fleet_not_ready")
        thread = self._do(threads.thread, thread_id)
        thread_id, agent = thread.id, thread.agent  # From here on in the spelling of the database.
        self._confirm_gone(thread_id)
        version = self._version(agent)
        worker = self._take(thread_id, self._limit)
        try:
            threading.Thread(
                target=self._work, args=(thread_id, agent, version, worker), daemon=True, name="panestria-agent-thread"
            ).start()
        except BaseException:
            self._free(thread_id)
            raise
        worker.stored.result()

    def files(self, thread_id: str) -> Literal["HERE", "PART"] | None:
        return self._launcher.files(thread_id)

    def delete_files(self, thread_id: str) -> None:
        """The copy of the project and what the agent knows of this thread. Its history stays, but it cannot go on."""
        if not self._ready.is_set():  # Before that, nobody knows whether an earlier program still works there.
            raise KernelDenied("fleet_not_ready")
        thread_id = self._do(threads.thread, thread_id).id
        self._confirm_gone(thread_id)
        self._take(thread_id)  # As long as this lasts, nothing can start there.
        try:
            if not self._do(threads.thread, thread_id).can_start:  # A program that this server does not know.
                raise KernelDenied("thread_already_running")
            self._launcher.delete_files(thread_id)
        finally:
            self._free(thread_id)

    def changes(self, thread_id: str) -> Changes:
        """It can be asked at any time, also while the agent works."""
        thread, folder = self._with_folder(thread_id)
        return self._launcher.changes(thread.id, folder)

    def take_changes(self, thread_id: str, tree: str) -> TakenChanges:
        thread, folder = self._with_folder(thread_id)
        message = f"{' '.join(thread.title.split())}\n\nMade by an AI agent ({thread.agent}) in Panestria.\n"
        return self._launcher.take_changes(thread.id, folder, tree, message)

    def _with_folder(self, thread_id: str) -> tuple[ThreadSummary, str]:
        thread = self._do(threads.thread, thread_id)
        if thread.folder is None:  # From before threads had one.
            raise KernelDenied("agent_copy_missing")
        return thread, thread.folder

    def _take(self, thread_id: str, limit: int | None = None) -> _Worker:
        """This thread, to start its program, or without `limit` to delete its files.

        Refused if a program can still run.
        """
        worker, old = _Worker(), {run.thread_id for run in self._do(threads.runs_not_gone)}
        worker.deletes = limit is None
        with self._lock:
            if self._closing.is_set():
                raise KernelDenied("fleet_closed")
            if (known := self._workers.get(thread_id)) is not None and not known.ended:
                raise KernelDenied("thread_files_being_deleted" if known.deletes else "thread_already_running")
            if known is not None or thread_id in old:
                raise KernelDenied("old_program_not_confirmed_gone")
            running = old | {name for name, one in self._workers.items() if not one.deletes}
            if limit is not None and len(running) >= limit:  # Also what an earlier server left behind.
                raise KernelDenied("fleet_full")
            self._workers[thread_id] = worker
        return worker

    def _free(self, thread_id: str) -> None:
        with self._lock:
            del self._workers[thread_id]
            self._lock.notify_all()

    def wake(self, thread_id: str) -> None:
        """There is a new order or answer. Call it after the commit. Without it, only the wait is longer."""
        with self._lock:
            worker = self._workers.get(str(UUID(thread_id)))
        if worker is not None:
            worker.wake.set()

    def close(self) -> None:
        """End every program and store how it ended."""
        with self._lock:
            self._closing.set()
            programs = [worker.program for worker in self._workers.values() if worker.program is not None]
        for program in programs:  # Its worker may wait for an answer of the program.
            threading.Thread(target=_shut, args=(program,), daemon=True, name="panestria-agent-close").start()
        with self._lock:
            self._lock.wait_for(lambda: not self._workers, 30)
        self._pool.close()

    # One thread, from before the start of its program to its end.

    def _work(self, thread_id: str, agent: AgentKind, version: str, worker: _Worker) -> None:
        try:
            run = self._begin(thread_id, version, worker)
            if run is not None:
                self._run(run, agent, worker)
            worker.ended = True
            self._until_gone(thread_id)  # Until then it takes one of the places, because it may still run.
        finally:
            self._free(thread_id)

    def _begin(self, thread_id: str, version: str, worker: _Worker) -> ThreadRun | None:
        try:
            run = self._do(threads.begin_run, thread_id, agent_version=version)
        except KernelDenied as error:
            worker.stored.set_exception(error)
            return None
        except Exception as error:  # Nobody knows whether there is a run now. No program was started for it.
            worker.ended = True
            worker.stored.set_exception(error)
            while True:
                try:
                    self._do(threads.lose_open_runs, thread_id)
                    return None
                except Exception:
                    if self._closing.wait(CHECK_SECONDS):
                        return None
        worker.stored.set_result(None)
        return run

    def _run(self, run: ThreadRun, agent: AgentKind, worker: _Worker) -> None:
        program: AgentProgram | None = None
        left: list[ThreadEvent] = []
        state: ThreadState = "FAILED"
        reason = "launch_failed"
        try:
            if self._closing.is_set():
                raise KernelDenied("fleet_closed")
            program = self._launcher.launch(run, agent)
            state, reason = "UNKNOWN", "fleet_failed"
            with self._lock:
                worker.program, closing = program, self._closing.is_set()
            if closing:  # `close` has not seen this program.
                _shut(program)
            name = program.resume(run.vendor_thread_id) if run.vendor_thread_id else program.open()
            self._do(threads.opened, run, name)
            self._serve(run, program, worker, left)
            state, reason = program.state, program.stop_reason
        except ThreadProtocolError as error:
            state, reason = ("FAILED" if program is None else program.state), str(error)
        except KernelDenied as error:
            reason = error.code
        except psycopg.Error:
            reason = "database_failed"
        except Exception:
            pass  # An unforeseen error may contain text of the agent, so only `reason` is kept.
        try:
            if program is not None:
                _shut(program)
                if state in _LIVE:
                    state = program.state
                while (event := program.next_event(0)) is not None:
                    left.append(event)
        except Exception:
            state, reason = "UNKNOWN", "fleet_failed"
        self._finish(run, left, state, reason)

    def _serve(self, run: ThreadRun, program: AgentProgram, worker: _Worker, left: list[ThreadEvent]) -> None:
        """Until the program has stopped. What is not stored yet is then in `left`."""
        check = 0.0
        while True:
            stopped = bool(program.stop_reason)  # Before the events are read, so that none is missed.
            _read(program, left)
            state = program.state
            if worker.stopping and state not in _IN_TURN:
                worker.stopping = False
                worker.wake.set()  # For what was ordered after the stop.
            if left and state in _LIVE:
                self._do(threads.record, run, left, state)
                worker.said = _last_words(run.thread_id, left) or worker.said
                left.clear()
            if stopped:
                return
            if self._closing.is_set():
                _shut(program)
            elif worker.wake.is_set() or time.monotonic() >= check:
                worker.wake.clear()
                check = time.monotonic() + CHECK_SECONDS
                self._hand_over(run, program, worker)

    def _hand_over(self, run: ThreadRun, program: AgentProgram, worker: _Worker) -> None:
        """Orders first: a stop must not come after a yes that the owner gave before it.

        A message after a stop waits for the end of the turn. The turn that ends could still take it, and never read it.
        """
        while not program.stop_reason:
            order = self._do(threads.take_order, run, stops_only=worker.stopping)
            if order is not None and not self._deliver(run, program, order, worker):
                return
            _tell(program, self._do(threads.take_answers, run))
            if order is None:
                return

    def _deliver(self, run: ThreadRun, program: AgentProgram, order: Order, worker: _Worker) -> bool:
        refused = None
        try:
            if order.kind in ("MESSAGE", "STEER"):
                _say(program, order)
            elif order.kind == "INTERRUPT":
                program.interrupt()
                worker.stopping = True
            else:
                _shut(program)
        except ThreadProtocolError as error:
            if program.stop_reason:
                return False  # Nobody knows whether it arrived. The end of the run says so.
            refused = str(error)
        except ValueError:
            refused = "invalid_message"
        _tell(program, order.answers)  # After the stop, because a no alone would let the agent go on.
        self._do(threads.settle_order, run, order.id, refused=refused)
        return True

    def _finish(self, run: ThreadRun, left: list[ThreadEvent], state: ThreadState, reason: str) -> None:
        """Store the rest and the end. Without a database it waits: this thread must not look as if it still ran."""
        if state in _LIVE:
            state = "UNKNOWN"
        failures = 0
        while True:
            part = left[: _fitting(left)]
            end = (state, reason) if len(part) == len(left) else None
            try:
                self._do(_store_rest, run, part, end)
                if end is not None:
                    return
                del left[: len(part)]
                failures = 0
                continue
            except Exception as error:
                if isinstance(error, KernelDenied) and (error.code == "thread_run_ended" or not left):
                    return  # Another server has already given this run up.
                if not isinstance(error, (psycopg.OperationalError, psycopg.InterfaceError)):
                    failures = ATTEMPTS
                elif left and self._database_answers(run):
                    failures += 1
            if left and failures >= ATTEMPTS:
                # The database works, but not with these events. The end counts more than they do.
                left, state, reason = [], "UNKNOWN", "events_not_stored"
            elif self._closing.wait(CHECK_SECONDS):
                return  # The next start finds the run open and gives it up.

    def _database_answers(self, run: ThreadRun) -> bool:
        """Also whether nobody else holds this thread in the database."""
        try:
            self._do(threads.check_open, run)
            return True
        except Exception:
            return False

    def _until_gone(self, thread_id: str | None = None) -> None:
        """Ask until it is certain. A server that stops asks for some seconds more, because an end takes a moment."""
        last: float | None = None
        while True:
            known = True
            try:
                if self._confirm_gone(thread_id):
                    return
            except Exception:
                known = False
            if last is None:
                if not self._closing.wait(CHECK_SECONDS):
                    continue
                last = time.monotonic() + LAST_SECONDS
            if not known or time.monotonic() >= last:
                return  # The next server asks again.
            time.sleep(LOOK_SECONDS)

    def _confirm_gone(self, thread_id: str | None = None) -> bool:
        """Whether every ended program, or that of one thread, is gone."""
        waiting = [run for run in self._do(threads.runs_not_gone) if thread_id in (None, run.thread_id)]
        for run in list(waiting):
            if self._is_gone(run):
                self._do(threads.confirm_gone, run)
                waiting.remove(run)
        return not waiting

    def _is_gone(self, run: ThreadRun) -> bool:
        try:
            return self._launcher.gone(run)
        except Exception:
            return False  # Who cannot look does not know.

    def _do(self, work: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """One transaction."""
        with self._pool.open() as connection:
            return work(UnitOfWork(connection), self._actor, *args, **kwargs)


def _say(program: AgentProgram, order: Order) -> None:
    """A message begins a turn, or goes to the one that runs.

    The owner writes it without knowing which, because a turn can begin or end while it is on its way. So if the program
    does not take it one way, it goes the other way.
    """
    begin, add = program.send, program.steer
    refused: list[ThreadProtocolError] = []
    for way in (add, begin, add) if order.kind == "STEER" else (begin, add, begin):
        try:
            return way(order.text)
        except ThreadProtocolError as error:
            if str(error) not in _NOT_TAKEN:
                raise
            refused.append(error)
    raise refused[0]


def _tell(program: AgentProgram, answers: Iterable[Answer]) -> None:
    for answer in answers:
        try:
            program.answer(answer.request_id, answer.sha256, answer.allow)
        except ThreadProtocolError:
            pass  # The agent took its request back in the meantime, or the program stopped. Its events say which.


def _store_rest(
    uow: UnitOfWork, actor: Actor, run: ThreadRun, events: list[ThreadEvent], end: tuple[ThreadState, str] | None
) -> None:
    if events:  # An earlier attempt may have stored them, but its answer was lost.
        threads.record(uow, actor, run, events, "WORKING", again=True)
    if end is not None:
        threads.end_run(uow, actor, run, *end)


def _last_words(thread_id: str, events: Sequence[ThreadEvent]) -> LastWords | None:
    for event in reversed(events):
        if event.kind == "MESSAGE" and event.text.strip():
            cut = event.shortened or len(event.text) > SAID_CHARS
            return LastWords(thread_id=thread_id, text=event.text[:SAID_CHARS], shortened=cut)
    return None


def _shut(program: AgentProgram) -> None:
    try:
        program.close()
    except Exception:
        pass  # Whether it is gone is the launcher's word.


def _size(event: ThreadEvent) -> int:
    return len(event.text) + sum(map(len, event.files))


def _fitting(events: Sequence[ThreadEvent]) -> int:
    """How many of them one transaction can store quickly. A request can be large, so it is the last one."""
    chars = 0
    for count, event in enumerate(events, 1):
        chars += _size(event)
        if count >= BATCH or chars >= BATCH_CHARS or event.request is not None:
            return count
    return len(events)


def _read(program: AgentProgram, into: list[ThreadEvent]) -> None:
    """What one transaction can store. A request ends it, and so reaches the owner sooner."""
    event, chars = program.next_event(LOOK_SECONDS), 0
    while event is not None:
        into.append(event)
        chars += _size(event)
        full = len(into) >= BATCH or chars >= BATCH_CHARS or event.request is not None
        event = None if full else program.next_event(0)
