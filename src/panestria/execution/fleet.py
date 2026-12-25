"""Keeps agent threads running: what a program reports goes to the database, what the owner orders goes to the program.

Each running thread has one worker here. A worker always stores first and then acts: a run is stored before its program
starts, and an order or an answer is marked as handed over before the program gets it (`kernel/threads.py`).

This module does not choose how a program is started or isolated. The `Launcher` does, and only it can say that a
program is gone, with everything that it started.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable
from typing import Any, Protocol, TypeVar, get_args

import psycopg

from panestria.brokers.harness.codex_threads import ThreadProtocolError
from panestria.connection_pool import ConnectionPool
from panestria.contracts.threads import AgentKind, AgentStatus, ThreadEvent, ThreadState
from panestria.kernel import threads
from panestria.kernel.errors import KernelDenied
from panestria.kernel.goals import Actor
from panestria.kernel.threads import Answer, ThreadRun
from panestria.kernel.uow import UnitOfWork

T = TypeVar("T")
RUNNING = 6
BATCH = 200
BATCH_CHARS = 1024 * 1024
LOOK_SECONDS = 0.1  # So long an order waits at most, once `wake` was called.
CHECK_SECONDS = 5.0  # Without `wake`, and for answers whose time is over.
_LIVE = ("IDLE", "WORKING", "NEEDS_YOU", "STILL_RUNNING")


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
        """The pinned version. `KernelDenied` if this agent cannot be used here. It is asked often, so it is quick."""
        ...

    def launch(self, run: ThreadRun, agent: AgentKind) -> AgentProgram: ...

    def gone(self, run: ThreadRun) -> bool:
        """Is it certain that nothing of this run is left? It looks, and does not wait."""
        ...


class _Worker:
    def __init__(self) -> None:
        self.wake = threading.Event()
        self.ended = False  # Only its program is not confirmed as gone yet.
        self.thread: threading.Thread | None = None


class Fleet:
    def __init__(self, dsn: str, actor: Actor, launcher: Launcher, *, running: int = RUNNING) -> None:
        self._actor, self._launcher, self._limit = actor, launcher, running
        self._pool = ConnectionPool(
            dsn,
            connect_timeout=2,
            options="-c statement_timeout=5000 -c lock_timeout=5000 -c idle_in_transaction_session_timeout=10000",
        )
        self._lock = threading.Lock()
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
            except psycopg.Error:
                if self._closing.wait(CHECK_SECONDS):
                    return
        self._until_gone()

    @property
    def running(self) -> int:
        """Programs that run, or that may still run."""
        with self._lock:
            return len(self._workers)

    @property
    def limit(self) -> int:
        return self._limit

    def agents(self) -> tuple[AgentStatus, ...]:
        return tuple(AgentStatus(agent=agent, reason=self._why_not(agent)) for agent in get_args(AgentKind))

    def _why_not(self, agent: AgentKind) -> str:
        try:
            self._launcher.version(agent)
        except KernelDenied as error:
            return error.code
        return ""

    def run(self, thread_id: str) -> None:
        """Start a program for this thread, or a new one that continues it."""
        if not self._ready.is_set():
            raise KernelDenied("fleet_not_ready")
        self._confirm_gone(thread_id)
        agent = self._do(threads.thread, thread_id).agent
        version = self._launcher.version(agent)
        worker = _Worker()
        with self._lock:
            if self._closing.is_set():
                raise KernelDenied("fleet_closed")
            if (known := self._workers.get(thread_id)) is not None:
                raise KernelDenied("old_program_not_confirmed_gone" if known.ended else "thread_already_running")
            if len(self._workers) >= self._limit:
                raise KernelDenied("fleet_full")
            self._workers[thread_id] = worker
        try:
            run = self._do(threads.begin_run, thread_id, agent_version=version)
            worker.thread = threading.Thread(
                target=self._work, args=(run, agent, worker), daemon=True, name="panestria-agent-thread"
            )
            worker.thread.start()
        except BaseException:
            with self._lock:
                del self._workers[thread_id]
            raise

    def wake(self, thread_id: str) -> None:
        """There is a new order or answer. Call it after the commit. Without it, only the wait is longer."""
        with self._lock:
            worker = self._workers.get(thread_id)
        if worker is not None:
            worker.wake.set()

    def close(self) -> None:
        """End every program and store how it ended."""
        with self._lock:
            self._closing.set()
            workers = [worker.thread for worker in self._workers.values() if worker.thread is not None]
        deadline = time.monotonic() + 30
        for thread in workers:
            thread.join(max(0.0, deadline - time.monotonic()))
        self._pool.close()

    # One thread, from the start of its program to its end.

    def _work(self, run: ThreadRun, agent: AgentKind, worker: _Worker) -> None:
        program: AgentProgram | None = None
        left: list[ThreadEvent] = []
        state: ThreadState = "FAILED"
        reason = "launch_failed"
        try:
            program = self._launcher.launch(run, agent)
            state, reason = "UNKNOWN", "fleet_failed"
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
        finally:
            try:
                if program is not None:
                    program.close()
                    if state in _LIVE:
                        state = program.state
                    while (event := program.next_event(0)) is not None:
                        left.append(event)
                self._finish(run, left, state, reason)
                worker.ended = True
                self._until_gone(run.thread_id)  # Until then it takes one of the places, because it may still run.
            finally:
                with self._lock:
                    del self._workers[run.thread_id]

    def _serve(self, run: ThreadRun, program: AgentProgram, worker: _Worker, left: list[ThreadEvent]) -> None:
        """Until the program has stopped. What is not stored yet is then in `left`."""
        check = 0.0
        while True:
            stopped = bool(program.stop_reason)  # Before the events are read, so that none is missed.
            _read(program, left)
            state = program.state
            if left and state in _LIVE:
                self._do(threads.record, run, left, state)
                left.clear()
            if stopped:
                return
            if self._closing.is_set():
                program.close()
            elif worker.wake.is_set() or time.monotonic() >= check:
                worker.wake.clear()
                check = time.monotonic() + CHECK_SECONDS
                self._hand_over(run, program)

    def _hand_over(self, run: ThreadRun, program: AgentProgram) -> None:
        _tell(program, self._do(threads.take_answers, run))
        while not program.stop_reason and (order := self._do(threads.take_order, run)) is not None:
            refused = None
            try:
                if order.kind == "MESSAGE":
                    program.send(order.text)
                elif order.kind == "STEER":
                    program.steer(order.text)
                elif order.kind == "INTERRUPT":
                    program.interrupt()
                else:
                    program.close()
            except ThreadProtocolError as error:
                if program.stop_reason:
                    return  # Nobody knows whether it arrived. The end of the run says so.
                refused = str(error)
            except ValueError:
                refused = "invalid_message"
            _tell(program, order.answers)  # After the stop, because a no alone would let the agent go on.
            self._do(threads.settle_order, run, order.id, refused=refused)

    def _finish(self, run: ThreadRun, left: list[ThreadEvent], state: ThreadState, reason: str) -> None:
        """Store the end. Without a database it waits, because this thread must not look as if it still ran."""
        if state in _LIVE:
            state = "UNKNOWN"

        def end(uow: UnitOfWork, actor: Actor) -> None:
            if left:
                threads.record(uow, actor, run, left, "IDLE")
            threads.end_run(uow, actor, run, state, reason)

        while True:
            try:
                self._do(end)
                break
            except (KernelDenied, psycopg.Error) as error:
                if isinstance(error, KernelDenied) and (error.code == "thread_run_ended" or not left):
                    break  # Another server has already given this run up.
                if left and not isinstance(error, (psycopg.OperationalError, psycopg.InterfaceError)):
                    # The database works, but not with these events. The end counts more than they do.
                    left, state, reason = [], "UNKNOWN", "events_not_stored"
                    continue
                if self._closing.wait(CHECK_SECONDS):
                    return  # The next start finds the run open and gives it up.

    def _until_gone(self, thread_id: str | None = None) -> None:
        while True:
            try:
                if self._confirm_gone(thread_id):
                    return
            except psycopg.Error:
                pass
            if self._closing.wait(CHECK_SECONDS):
                return

    def _confirm_gone(self, thread_id: str | None = None) -> bool:
        """Whether every ended program, or that of one thread, is gone."""
        waiting = [run for run in self._do(threads.runs_not_gone) if thread_id in (None, run.thread_id)]
        for run in list(waiting):
            if self._launcher.gone(run):
                self._do(threads.confirm_gone, run)
                waiting.remove(run)
        return not waiting

    def _do(self, work: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """One transaction."""
        with self._pool.open() as connection:
            return work(UnitOfWork(connection), self._actor, *args, **kwargs)


def _tell(program: AgentProgram, answers: Iterable[Answer]) -> None:
    for answer in answers:
        try:
            program.answer(answer.request_id, answer.sha256, answer.allow)
        except ThreadProtocolError:
            pass  # The agent took its request back in the meantime, or the program stopped. Its events say which.


def _read(program: AgentProgram, into: list[ThreadEvent]) -> None:
    """What one transaction can store quickly. A request, which can be large, ends it, and reaches the owner sooner."""
    event, chars = program.next_event(LOOK_SECONDS), 0
    while event is not None:
        into.append(event)
        chars += len(event.text)
        full = len(into) >= BATCH or chars >= BATCH_CHARS or event.request is not None
        event = None if full else program.next_event(0)
