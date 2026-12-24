"""Reuse of PostgreSQL sessions, each as good as new for its next user."""

from __future__ import annotations

import select
import time
from threading import Lock
from typing import Any

import psycopg
from psycopg.pq import ExecStatus, PGconn, TransactionStatus
from psycopg.pq.abc import PGconn as AnyPGconn

IDLE_CONNECTIONS = 4
IDLE_SECONDS = 60.0


class _Reused(psycopg.Connection[Any]):
    """A connection whose session goes back to its pool when it is closed.

    Each user gets a new object, so nothing that an earlier one set on theirs remains.
    After ``close`` this object is closed for good, although the session lives on.
    """

    _home: ConnectionPool

    def close(self) -> None:
        if not self.closed:
            session, self.pgconn = self.pgconn, _FINISHED
            self._closed = True
            self._home._keep(session)


class ConnectionPool:
    """Idle sessions of one database URL, and so of one database role.

    ``open`` takes the place of ``psycopg.connect(url, **options)``. It never makes anybody wait: without an
    idle session it connects, as it would without a pool. It only limits how many idle ones stay.
    """

    def __init__(self, url: str, *, connect_timeout: int, options: str) -> None:
        self._url, self._connect_timeout, self._options = url, connect_timeout, options
        self._lock = Lock()
        self._idle: list[tuple[float, AnyPGconn]] = []
        self._closed = False

    def open(self) -> psycopg.Connection[Any]:
        session = self._take()
        if session is None:
            connection = _Reused.connect(self._url, connect_timeout=self._connect_timeout, options=self._options)
        else:
            connection = _Reused(session)
        connection._home = self
        return connection

    def close(self) -> None:
        """Close every idle session, and from now on every other one when its user is done."""
        with self._lock:
            self._closed = True
        self._finish_idle()

    def _take(self) -> AnyPGconn | None:
        with self._lock:
            since, session = self._idle.pop() if self._idle else (0.0, None)
        if session is None or (time.monotonic() - since <= IDLE_SECONDS and _answers(session, self._connect_timeout)):
            return session
        session.finish()
        # The others have waited longer. If the database was restarted, none of them works.
        self._finish_idle()
        return None

    def _keep(self, session: AnyPGconn) -> None:
        """Take back a session whose user is done, if it can be made as good as new."""
        if self._closed or not _reset(session):
            session.finish()
            return
        now = time.monotonic()
        with self._lock:
            idle = [*self._idle, (now, session)]
            # The newest is used first, so the oldest are the ones that nobody needs.
            recent = [each for each in idle[-IDLE_CONNECTIONS:] if now - each[0] <= IDLE_SECONDS]
            self._idle = [] if self._closed else recent
            unused = idle[: len(idle) - len(self._idle)]
        for _, old in unused:
            old.finish()

    def _finish_idle(self) -> None:
        with self._lock:
            idle, self._idle = self._idle, []
        for _, session in idle:
            session.finish()


def _answers(session: AnyPGconn, seconds: int) -> bool:
    """Ask an idle session for a sign of life, and wait for it no longer than for a new connection."""
    try:
        session.send_query(b"")
        reply = select.poll()
        reply.register(session.socket, select.POLLIN)
        if not reply.poll(seconds * 1000):
            return False
        while session.get_result() is not None:
            pass
        return session.transaction_status == TransactionStatus.IDLE
    except psycopg.Error:
        return False


def _reset(session: AnyPGconn) -> bool:
    """Forget everything that the last user may have left: an open transaction, role, settings, advisory locks,
    temporary tables, listeners, cursors and prepared statements. False if the session cannot be used again."""
    try:
        if session.transaction_status == TransactionStatus.INTRANS:
            session.exec_(b"ROLLBACK")
        # A failed or unfinished transaction is rare. Its session is not worth the risk.
        if session.transaction_status != TransactionStatus.IDLE:
            return False
        return bool(session.exec_(b"DISCARD ALL").status == ExecStatus.COMMAND_OK)
    except psycopg.Error:
        return False


def _finished() -> AnyPGconn:
    session = PGconn.connect_start(b"host=/nonexistent")
    session.finish()
    return session


_FINISHED = _finished()
