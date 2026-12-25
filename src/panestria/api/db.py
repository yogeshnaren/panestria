"""Bounded database connections for request handlers, reused while a server runs."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, TypeVar

import psycopg

from panestria.api.failure_log import report_repeated
from panestria.connection_pool import ConnectionPool

T = TypeVar("T")


class DatabaseUnavailable(Exception):
    """The database could not be reached. The message is not the URL."""


# The database cannot do its work at the moment: it is down, full, too slow or has too many connections. Any other
# ``psycopg.Error`` says something about the request (``DataError``) or about this program.
UNAVAILABLE = (DatabaseUnavailable, psycopg.OperationalError, psycopg.InterfaceError)


def may_pass(error: Exception) -> bool:
    """Whether the same request may succeed later although nobody changes anything. Not if a file is missing."""
    return isinstance(error, (*UNAVAILABLE, TimeoutError))


def unavailable(error: Exception, event: str = "database_unavailable") -> DatabaseUnavailable:
    """What to raise for one of ``UNAVAILABLE``. The log says why. ``event`` names another cause than the database."""
    if not isinstance(error, DatabaseUnavailable):
        report_repeated("database_unavailable" if isinstance(error, psycopg.Error) else event, error)
    return DatabaseUnavailable()


_OPTIONS: dict[str, Any] = {
    "connect_timeout": 2,
    # Requests run short queries. If PostgreSQL thinks that one is costly, it compiles it first (JIT),
    # which takes longer than to run it. None of the measured requests needs this now; it keeps that so
    # as the data grows.
    "options": "-c statement_timeout=2000 -c lock_timeout=2000 -c jit=off",
}
_POOLS: dict[str, ConnectionPool] = {}


@contextmanager
def reuse_connections(url: str) -> Iterator[None]:
    """Until the end, ``open_database(url)`` reuses connections. For servers; a command needs only one or two."""
    if url in _POOLS:  # Another app in this process already does it.
        yield
        return
    pool = _POOLS[url] = ConnectionPool(url, **_OPTIONS)
    try:
        yield
    finally:
        del _POOLS[url]
        pool.close()


def open_database(url: str, *, patience: float | None = None) -> psycopg.Connection[Any]:
    """A connection with nothing left from an earlier user. The caller closes it.

    ``patience`` is for work that takes longer than any request may: how long one reply of the database may take.
    """
    pool = _POOLS.get(url)
    try:
        return psycopg.connect(url, **_OPTIONS) if pool is None else pool.open(patience)
    except psycopg.Error as error:
        if pool is None:  # A command. It says itself what failed, and its stderr is not the log of a server.
            raise DatabaseUnavailable from None
        raise unavailable(error) from None


async def run_database(function: Callable[..., T], /, *args: Any) -> T:
    """Run one synchronous database call off the request listener."""
    return await asyncio.to_thread(function, *args)
