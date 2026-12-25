"""Reuse of PostgreSQL sessions, each as good as new for its next user."""

from __future__ import annotations

import select
import time
from threading import Lock
from typing import TYPE_CHECKING, Any, NamedTuple

import psycopg
from psycopg.pq import ExecStatus, PGconn, TransactionStatus
from psycopg.pq.abc import PGconn as AnyPGconn

if TYPE_CHECKING:
    from psycopg.abc import RV, PQGen

IDLE_CONNECTIONS = 4
IDLE_SECONDS = 60.0
LIFETIME_SECONDS = 600.0  # After it, a role that may no longer log in, or has other settings, has no session left.


class Answering(psycopg.Connection[Any]):
    """A connection that gives up when a single wait for the database takes longer than ``patience`` seconds.

    ``statement_timeout`` cannot do that: the database keeps it, and its reply may never arrive. What it was asked
    last may have happened or not, as after every lost connection. Jobs also set the database's own limit for an idle
    transaction to ten seconds. So a COMMIT that never arrived does not take effect long after the job gave up.
    """

    patience = 10.0

    def wait(self, gen: PQGen[RV], interval: float = 0.1, timeout: float | None = None) -> RV:
        try:
            return super().wait(gen, interval, self.patience if timeout is None else timeout)
        except psycopg.OperationalError:
            if self.pgconn.transaction_status == TransactionStatus.ACTIVE:  # No reply, so not an error from it.
                self.pgconn.finish()
            raise


class _Reused(Answering):
    """A connection whose session goes back to its pool when it is closed.

    Each user gets a new object, so nothing that an earlier one set on theirs remains.
    After ``close`` this object is closed for good, although the session lives on.
    """

    _home: ConnectionPool
    _opened: float

    def close(self) -> None:
        if not self.closed:
            session, self.pgconn = self.pgconn, _FINISHED
            self._closed = True
            self._home._keep(session, self._opened)


class _Idle(NamedTuple):
    session: AnyPGconn
    opened: float
    since: float

    def expired(self, now: float) -> bool:
        return now - self.since > IDLE_SECONDS or now - self.opened > LIFETIME_SECONDS


class ConnectionPool:
    """Idle sessions of one database URL, and so of one database role.

    ``open`` takes the place of ``psycopg.connect(url, **options)``. It never makes anybody wait: without an
    idle session it connects, as it would without a pool. It only limits how many idle ones stay. They are looked
    through whenever somebody opens or closes a connection, so a server without requests keeps its last ones open.
    """

    def __init__(self, url: str, *, connect_timeout: int, options: str, patience: float = Answering.patience) -> None:
        self._url, self._connect_timeout, self._options = url, connect_timeout, options
        self._patience = patience
        self._lock = Lock()
        self._idle: list[_Idle] = []
        self._closed = False

    def open(self, patience: float | None = None) -> psycopg.Connection[Any]:
        idle = self._take()
        if idle is None:
            connection = _Reused.connect(self._url, connect_timeout=self._connect_timeout, options=self._options)
        else:
            connection = _Reused(idle.session)
        connection._home, connection._opened = self, idle.opened if idle else time.monotonic()
        connection.patience = self._patience if patience is None else patience
        return connection

    def close(self) -> None:
        """Close every idle session, and from now on every other one when its user is done."""
        with self._lock:
            self._closed = True
        self._finish_idle()

    def _take(self) -> _Idle | None:
        with self._lock:
            idle = self._idle.pop() if self._idle else None
        if idle is None:
            return None
        lost: Exception | None = None
        try:
            # A sign of life, for which it waits as long as the driver does for a new connection: at least two seconds.
            if not idle.expired(time.monotonic()) and _succeeds(idle.session, b"", max(self._connect_timeout, 2)):
                return idle
        except TimeoutError as error:
            lost = error
        idle.session.finish()
        # The others have waited longer. If the database was restarted, none of them works.
        self._finish_idle()
        if lost is not None:
            # A new connection would have to wait as long again, only to end like this.
            raise psycopg.errors.ConnectionTimeout("the database does not answer") from lost
        return None

    def _keep(self, session: AnyPGconn, opened: float) -> None:
        """Take back a session whose user is done, if it can be made as good as new."""
        if self._closed or not _reset(session, self._connect_timeout):
            session.finish()
            return
        with self._lock:
            now = time.monotonic()
            # The newest is used first, so the oldest are the ones that nobody needs.
            idle = [*self._idle, _Idle(session, opened, now)]
            kept = [] if self._closed else [each for each in idle[-IDLE_CONNECTIONS:] if not each.expired(now)]
            self._idle = kept
        for each in idle:
            if each not in kept:
                each.session.finish()

    def _finish_idle(self) -> None:
        with self._lock:
            idle, self._idle = self._idle, []
        for each in idle:
            each.session.finish()


def _succeeds(session: AnyPGconn, command: bytes, seconds: float) -> bool:
    """Whether the database does this. TimeoutError if it says nothing: ``exec_`` would wait forever."""
    deadline = time.monotonic() + seconds
    reply, succeeded = select.poll(), True
    try:
        session.send_query(command)
        reply.register(session.socket, select.POLLIN)
        while True:
            while session.is_busy():
                if not reply.poll(max(0.0, deadline - time.monotonic()) * 1000):
                    raise TimeoutError
                session.consume_input()
            result = session.get_result()
            if result is None:
                return succeeded and session.transaction_status == TransactionStatus.IDLE
            succeeded = succeeded and result.status in (ExecStatus.COMMAND_OK, ExecStatus.EMPTY_QUERY)
    except psycopg.Error:
        return False


def _reset(session: AnyPGconn, seconds: float) -> bool:
    """Forget everything that the last user may have left: an open transaction, role, settings, advisory locks,
    temporary tables, listeners, cursors and prepared statements. False if the session cannot be used again."""
    try:
        if session.transaction_status == TransactionStatus.INTRANS and not _succeeds(session, b"ROLLBACK", seconds):
            return False
        # The database refuses it in a failed transaction, and the driver while a query runs. Both are rare.
        if not _succeeds(session, b"DISCARD ALL", seconds):
            return False
    except TimeoutError:
        return False
    while session.notifies() is not None:  # These arrived before, and wait in this process.
        pass
    return True


def _finished() -> AnyPGconn:
    session = PGconn.connect_start(b"host=/nonexistent")
    session.finish()
    return session


_FINISHED = _finished()
