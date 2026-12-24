"""Count work that must not grow: connections, queries, processes, packages, bytes.

The limits are in ``tests/fixtures/perf_budgets.json``. How to lower or raise one:
``docs/testing/PERF_BUDGETS.md``.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

import psycopg

ROOT = Path(__file__).resolve().parents[1]
BUDGETS = ROOT / "tests/fixtures/perf_budgets.json"
GUIDE = "docs/testing/PERF_BUDGETS.md"

Limits = dict[str, dict[str, Any]]


def limits() -> Limits:
    loaded: Limits = json.loads(BUDGETS.read_text())["limits"]
    return loaded


def problems(counts: dict[str, int], allowed: Limits, detail: str = "") -> list[str]:
    """One line for each count that is not exactly its limit; it says what to do."""
    found = []
    for name, count in counts.items():
        limit = allowed[name]["limit"] if name in allowed else None
        if limit is None:
            found.append(f"'{name}' has no limit. It is {count}: add it to {BUDGETS.name}.")
        elif count > limit:
            found.append(
                f"'{name}' is {count}, above its limit of {limit}. Remove the extra work. If it is really needed,"
                f" set the limit to {count} in {BUDGETS.name} and give the 'reason'.{detail}"
            )
        elif count < limit:
            found.append(
                f"'{name}' is {count}, below its limit of {limit}. Good: set the limit to {count} in"
                f" {BUDGETS.name}, so that the gain stays.{detail}"
            )
    return found


def check(counts: dict[str, int], detail: str = "") -> None:
    found = problems(counts, limits(), f" {detail}" if detail else "")
    assert not found, "\n".join([*found, f"See {GUIDE}."])


def unexplained_raises(before: Limits, now: Limits) -> list[str]:
    """Limits above ``before`` without a reason of their own. An old reason does not cover a new raise."""
    return [
        name
        for name, entry in now.items()
        if name in before
        and entry["limit"] > before[name]["limit"]
        and (not str(entry.get("reason", "")).strip() or entry["reason"] == before[name].get("reason"))
    ]


@dataclass
class DatabaseWork:
    connections: int = 0
    uses: int = 0
    queries: int = 0


@contextmanager
def database_work(dsn: str) -> Iterator[DatabaseWork]:
    """Count the new connections to this database, by any role, how often one was used, new or not, and the queries.

    Every psycopg connection of this process passes here, however it was opened. The BEGIN,
    COMMIT and ROLLBACK that psycopg adds are not counted.
    """
    work, database = DatabaseWork(), dsn.rsplit("/", 1)[1]

    def ours(connection: Any) -> bool:
        return bool(connection.info.dbname == database)

    def opened(original: Callable[..., Any]) -> Callable[..., Any]:
        def connect(*args: Any, **kwargs: Any) -> Iterator[Any]:
            session = yield from original(*args, **kwargs)
            work.connections += session.db == database.encode()
            return session

        return connect

    def used(original: Callable[..., None]) -> Callable[..., None]:
        def init(self: Any, *args: Any, **kwargs: Any) -> None:
            original(self, *args, **kwargs)
            work.uses += ours(self)

        return init

    def sent(original: Callable[..., Any]) -> Callable[..., Any]:
        def send(self: Any, *args: Any, **kwargs: Any) -> Any:
            work.queries += ours(self.connection)
            return original(self, *args, **kwargs)

        return send

    patches = [patch.object(psycopg.generators, "connect", opened(psycopg.generators.connect))]
    patches += [patch.object(c, "__init__", used(c.__init__)) for c in (psycopg.Connection, psycopg.AsyncConnection)]
    patches += [
        patch.object(cursor, name, sent(getattr(cursor, name)))
        for cursor in (psycopg.Cursor, psycopg.AsyncCursor)
        for name in ("execute", "executemany", "stream", "copy")
    ]
    # A server cursor has an execute of its own, which does not call the one above.
    patches += [patch.object(c, "execute", sent(c.execute)) for c in (psycopg.ServerCursor, psycopg.AsyncServerCursor)]
    for each in patches:
        each.start()
    try:
        yield work
    finally:
        for each in patches:
            each.stop()


@contextmanager
def started(
    program: str, rewrite: Callable[[list[str]], list[str]] = lambda command: command
) -> Iterator[list[list[str]]]:
    """Record every ``program`` process that this Python process starts. ``rewrite`` may change what runs."""
    commands: list[list[str]] = []
    original = subprocess.Popen.__init__

    def init(self: Any, args: Any, *rest: Any, **kwargs: Any) -> None:
        command = shlex.split(args) if isinstance(args, str) else [os.fsdecode(part) for part in args]
        if Path(command[0]).name == program:
            commands.append(command)
            args = rewrite(command)
        original(self, args, *rest, **kwargs)

    with patch.object(subprocess.Popen, "__init__", init):
        yield commands
