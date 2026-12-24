"""Bounded database connections for request handlers, reused while a server runs."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, TypeVar

import psycopg

from panestria.connection_pool import ConnectionPool

T = TypeVar("T")


class DatabaseUnavailable(Exception):
    """The database could not be reached. The message is not the URL."""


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


def open_database(url: str) -> psycopg.Connection[Any]:
    """A connection with nothing left from an earlier user. The caller closes it."""
    try:
        pool = _POOLS.get(url)
        return psycopg.connect(url, **_OPTIONS) if pool is None else pool.open()
    except psycopg.Error:
        raise DatabaseUnavailable from None


async def run_database(function: Callable[..., T], /, *args: Any) -> T:
    """Run one synchronous database call off the request listener."""
    return await asyncio.to_thread(function, *args)
