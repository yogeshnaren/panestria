"""Watch a command from outside while another transaction holds a row it needs (ADR 0002 lock order).

A test holds the row in one connection, runs the command in a second and reads ``pg_locks`` from a
third, all on the disposable database it created. A command that stores its event's seq must lock
the rows its side-row inserts reference before it takes the event lock, so while such a row is held
it waits without holding that lock.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

import psycopg

from panestria.kernel.repositories.events import EVENT_LOCK

# A two-key advisory lock shows in pg_locks as classid and objid, with objsubid 2.
_HOLDS_EVENT_LOCK = (
    "SELECT EXISTS(SELECT 1 FROM pg_locks WHERE locktype='advisory' AND granted"
    " AND classid=%s AND objid=%s AND objsubid=2 AND pid=%s)"
)
_WAITING = "SELECT EXISTS(SELECT 1 FROM pg_locks WHERE pid=%s AND NOT granted)"


def wait_until(done: Callable[[], bool], *, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while not done():
        assert time.monotonic() < deadline, "timed out waiting for the other transaction"
        time.sleep(0.02)


def _flag(watch: psycopg.Connection, query: str, params: tuple[object, ...]) -> bool:
    row = watch.execute(query, params).fetchone()
    return bool(row and row[0])


class Running:
    """``command`` in its own connection and transaction on a worker thread, committed if it returns."""

    def __init__(self, pool: ThreadPoolExecutor, dsn: str, command: Callable[[psycopg.Connection], Any]) -> None:
        self._pid: list[int] = []
        self.future = pool.submit(self._run, dsn, command)

    def _run(self, dsn: str, command: Callable[[psycopg.Connection], Any]) -> Any:
        with psycopg.connect(dsn) as c:
            self._pid.append(c.info.backend_pid)
            return command(c)

    def blocked(self, watch: psycopg.Connection) -> bool:
        """Wait until the command finishes or waits for a lock. True while it waits."""
        wait_until(lambda: self.future.done() or (bool(self._pid) and _flag(watch, _WAITING, (self._pid[0],))))
        return not self.future.done()

    def holds_event_lock(self, watch: psycopg.Connection) -> bool:
        return bool(self._pid) and _flag(watch, _HOLDS_EVENT_LOCK, (*EVENT_LOCK, self._pid[0]))


@dataclass(frozen=True)
class BehindRow:
    waited: bool
    held_event_lock: bool
    result: Any


def run_behind_row_lock(
    dsn: str, lock_sql: str, params: tuple[object, ...], command: Callable[[psycopg.Connection], Any]
) -> BehindRow:
    """Hold a row with ``lock_sql``, run ``command`` until it waits, read its locks, then release the row."""
    with psycopg.connect(dsn, autocommit=True) as watch, psycopg.connect(dsn) as holder:
        holder.execute(lock_sql, params)
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = Running(pool, dsn, command)
            try:
                waited = running.blocked(watch)
                held = running.holds_event_lock(watch)
            finally:
                holder.rollback()
            return BehindRow(waited, held, running.future.result(timeout=30))
