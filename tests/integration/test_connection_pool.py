"""Reused database connections: nothing of one user reaches the next, and a lost database is noticed."""

from __future__ import annotations

import select
import socket
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Thread
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from test_owner_sessions import _app, _session

from migration_harness import MigrationDatabase, migrated_copy
from panestria import connection_pool
from panestria.api import db
from panestria.api.db import DatabaseUnavailable, open_database, reuse_connections
from panestria.api.health import default_readiness_probe
from panestria.api.main import create_app
from panestria.config import Settings
from panestria.connection_pool import Answering, ConnectionPool


@pytest.fixture
def url(r1_database: str) -> Iterator[str]:
    with migrated_copy(r1_database, "pool") as copied:
        yield copied.dsn


@pytest.fixture
def reused(url: str) -> Iterator[str]:
    with reuse_connections(url):
        yield url


def value(connection: psycopg.Connection[Any], query: str) -> Any:
    row = connection.execute(query).fetchone()
    assert row is not None
    return row[0]


def server_process(url: str) -> int:
    with open_database(url) as connection:
        return int(value(connection, "SELECT pg_backend_pid()"))


def sessions(url: str) -> int:
    """How many sessions of the server's own database the pool holds open now."""
    name = urlsplit(url).path[1:]
    with psycopg.connect(url, autocommit=True) as observer:
        for _ in range(100):  # A closed session takes a moment to end.
            count = int(
                value(
                    observer,
                    f"SELECT count(*) FROM pg_stat_activity WHERE datname='{name}' AND pid<>pg_backend_pid()"
                    " AND backend_type='client backend'",
                )
            )
            if count <= connection_pool.IDLE_CONNECTIONS:
                break
            time.sleep(0.02)
        return count


def test_only_a_server_reuses_connections(url: str) -> None:
    assert server_process(url) != server_process(url)
    with reuse_connections(url):
        assert server_process(url) == server_process(url)
        with reuse_connections(url):  # A second app in the same process.
            assert server_process(url) == server_process(url)
        assert server_process(url) == server_process(url)
        assert sessions(url) == 1
    assert sessions(url) == 0
    assert server_process(url) != server_process(url)


def test_an_app_reuses_connections_from_its_start_to_its_end(url: str) -> None:
    app = create_app(Settings(database_url=url).validate_profile(), default_readiness_probe)
    assert url not in db._POOLS
    with TestClient(app):
        assert url in db._POOLS
    assert url not in db._POOLS


STATE = {
    "role": ("SET ROLE pg_read_all_data", "SELECT current_user"),
    "session user": ("SET SESSION AUTHORIZATION pg_read_all_data", "SELECT session_user"),
    "setting": ("SET statement_timeout = 77", "SHOW statement_timeout"),
    "own setting": (
        "SET panestria.synthetic = 'private'",
        "SELECT coalesce(current_setting('panestria.synthetic', true), '')",
    ),
    "isolation": (
        "SET SESSION CHARACTERISTICS AS TRANSACTION ISOLATION LEVEL SERIALIZABLE, READ ONLY",
        "SELECT current_setting('transaction_isolation') || current_setting('transaction_read_only')",
    ),
    "advisory lock": (
        "SELECT pg_advisory_lock(7)",
        "SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND pid=pg_backend_pid()",
    ),
    "temporary table": ("CREATE TEMP TABLE private AS SELECT 1", "SELECT to_regclass('pg_temp.private')::text"),
    "listener": ("LISTEN private", "SELECT count(*) FROM pg_listening_channels()"),
    "cursor": ("DECLARE private CURSOR WITH HOLD FOR SELECT 1", "SELECT count(*) FROM pg_cursors"),
    "prepared statement": ("PREPARE private AS SELECT 1", "SELECT count(*) FROM pg_prepared_statements"),
}


@pytest.mark.parametrize("left", STATE)
def test_nothing_of_the_last_user_remains(reused: str, left: str) -> None:
    change, question = STATE[left]
    process = server_process(reused)
    with open_database(reused) as connection:
        before = value(connection, question)
    with open_database(reused) as connection:
        connection.execute(change)
        connection.commit()
        changed = value(connection, question)
        assert changed != before
    with open_database(reused) as connection:
        assert value(connection, question) == before
        assert value(connection, "SELECT pg_backend_pid()") == process, "the test did not reuse the session"


def test_the_drivers_own_state_does_not_remain_either(reused: str) -> None:
    process = server_process(reused)
    with open_database(reused) as connection:
        connection.autocommit = True
        connection.isolation_level = psycopg.IsolationLevel.SERIALIZABLE
        connection.read_only = True
        connection.row_factory = psycopg.rows.dict_row  # type: ignore[assignment]
        for _ in range(9):  # psycopg prepares a statement that it sees often.
            connection.execute("SELECT %s::int", (1,))
        assert connection.execute("SELECT count(*) AS n FROM pg_prepared_statements").fetchone() == {"n": 1}
    with open_database(reused) as connection:
        assert (connection.autocommit, connection.isolation_level, connection.read_only) == (False, None, None)
        for _ in range(9):
            assert connection.execute("SELECT %s::int", (1,)).fetchone() == (1,)
        assert value(connection, "SELECT pg_backend_pid()") == process


def test_a_notification_for_the_last_user_does_not_reach_the_next(reused: str) -> None:
    process = server_process(reused)
    with open_database(reused) as connection:
        connection.execute("LISTEN private")
        connection.commit()
        with psycopg.connect(reused, autocommit=True) as other:
            other.execute("NOTIFY private, 'for the last user'")
        # It has arrived, but the driver hands it over only with the next answer, and there is none for this user.
        assert select.select([connection], [], [], 5)[0]
    received: list[psycopg.Notify] = []
    with open_database(reused) as connection:
        connection.add_notify_handler(received.append)
        assert value(connection, "SELECT pg_backend_pid()") == process
        assert received == [] and connection.pgconn.notifies() is None


def test_unfinished_work_is_rolled_back(reused: str) -> None:
    process = server_process(reused)
    left = open_database(reused)
    left.execute("CREATE TABLE public.unfinished()")
    left.close()  # As a caller does that neither commits nor leaves a `with` block.
    with open_database(reused) as connection:
        assert value(connection, "SELECT to_regclass('public.unfinished')::text") is None
        assert value(connection, "SELECT pg_backend_pid()") == process


def test_a_closed_connection_cannot_reach_the_next_users_session(reused: str) -> None:
    old = open_database(reused)
    cursor = old.cursor()
    cursor.execute("SELECT 1")
    old.close()
    with open_database(reused) as current:
        current.execute("CREATE TABLE public.current()")
        uses: list[Callable[[], object]] = [
            lambda: old.execute("SELECT 1"),
            lambda: cursor.execute("COMMIT"),
            lambda: cursor.executemany("SELECT %s", [(1,), (2,)]),
            lambda: list(cursor.stream("SELECT 1")),
            lambda: cursor.copy("COPY (SELECT 1) TO STDOUT").__enter__(),
            old.commit,
            old.rollback,
            old.cursor,
            old.fileno,
        ]
        for use in uses:
            with pytest.raises(psycopg.OperationalError, match="closed"):
                use()
        old.close()  # Closing it twice does not return the session twice.
        old.cancel()
        assert value(current, "SELECT to_regclass('public.current')::text") == "current"
        assert len(db._POOLS[reused]._idle) == 0
    assert old.closed and len(db._POOLS[reused]._idle) == 1


@pytest.mark.parametrize("query", ["SELECT 1/0", "SELECT pg_sleep(9)"])
def test_a_session_after_an_error_or_time_limit_is_not_kept_unless_it_is_clean(reused: str, query: str) -> None:
    with open_database(reused) as connection:
        connection.execute("SET statement_timeout = 50")
        connection.commit()
        with pytest.raises(psycopg.Error):
            connection.execute(query)
        # Closed in the failed transaction, without a rollback.
        connection.close()
    assert db._POOLS[reused]._idle == []
    with open_database(reused) as connection:
        assert value(connection, "SHOW statement_timeout") == "2s"


def test_a_busy_session_is_ended_and_not_given_to_another_user(reused: str) -> None:
    connection = open_database(reused)
    process = value(connection, "SELECT pg_backend_pid()")
    connection.commit()  # Otherwise the open transaction would be the reason.
    connection.pgconn.send_query(b"SELECT pg_sleep(1)")
    connection.close()
    assert db._POOLS[reused]._idle == []
    assert server_process(reused) != process


def test_more_users_than_idle_places_do_not_wait(reused: str) -> None:
    users = 12
    together = Barrier(users, timeout=10)

    def use(_: int) -> int:
        with open_database(reused) as connection:
            process = int(value(connection, "SELECT pg_backend_pid()"))
            together.wait()  # Passes only if all of them have a connection at the same time.
            return process

    with ThreadPoolExecutor(users) as threads:
        assert len(set(threads.map(use, range(users)))) == users
    assert len(db._POOLS[reused]._idle) == connection_pool.IDLE_CONNECTIONS == sessions(reused)


def test_an_old_session_is_replaced(reused: str, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = open_database(reused), open_database(reused)
    old = {value(c, "SELECT pg_backend_pid()") for c in (first, second)}
    first.close()
    second.close()
    now = time.monotonic()
    monkeypatch.setattr(connection_pool.time, "monotonic", lambda: now + connection_pool.IDLE_SECONDS + 1)
    assert server_process(reused) not in old
    assert sessions(reused) == 1


def test_a_session_that_is_always_in_use_is_replaced_too(reused: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Otherwise a role that may no longer log in could keep its session for as long as the server runs."""
    process, now = server_process(reused), [time.monotonic()]
    monkeypatch.setattr(connection_pool.time, "monotonic", lambda: now[0])
    used = []
    for _ in range(int(2 * connection_pool.LIFETIME_SECONDS / connection_pool.IDLE_SECONDS) + 1):
        now[0] += connection_pool.IDLE_SECONDS / 2
        used.append(server_process(reused))
    assert used[0] == process and used[-1] != process and len(set(used)) == 2
    assert sessions(reused) == 1


def test_sessions_that_the_database_ended_are_replaced_at_once(reused: str) -> None:
    connections = [open_database(reused) for _ in range(3)]
    old = [value(c, "SELECT pg_backend_pid()") for c in connections]
    for connection in connections:
        connection.close()
    with psycopg.connect(reused, autocommit=True) as admin:  # As a restart of the database does.
        admin.execute("SELECT pg_terminate_backend(pid, 5000) FROM unnest(%s::int[]) AS pid", (old,))
    assert server_process(reused) not in old
    assert len(db._POOLS[reused]._idle) == 1


def test_a_session_that_ends_while_it_is_used_is_not_kept(reused: str) -> None:
    with pytest.raises(psycopg.OperationalError), open_database(reused) as connection:
        with psycopg.connect(reused, autocommit=True) as admin:
            admin.execute("SELECT pg_terminate_backend(%s, 5000)", (value(connection, "SELECT pg_backend_pid()"),))
        connection.execute("SELECT 1")
    assert db._POOLS[reused]._idle == []


class Relay:
    """Passes bytes on to the database until it is frozen; then nothing arrives, but nothing is closed either."""

    def __init__(self, url: str) -> None:
        parts = urlsplit(url)
        assert parts.hostname and parts.port
        self.target = (parts.hostname, parts.port)
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.url = url.replace(f":{parts.port}/", f":{self.listener.getsockname()[1]}/")
        self.frozen = self.stopped = False
        self.freeze_when_idle = False  # Not in the middle of a transaction.
        self.freeze_at_commit = False  # The database has done everything, holds its locks, and hears no more.
        self.thread = Thread(target=self.run)
        self.thread.start()

    def run(self) -> None:
        other: dict[socket.socket, socket.socket] = {}
        given_back: socket.socket | None = None
        while not self.stopped:
            ready, _, _ = select.select([self.listener, *other], [], [], 0.02)
            for each in [] if self.frozen else ready:
                if each.fileno() < 0:
                    continue  # Closed a moment ago together with its other end.
                if each is self.listener:
                    client, server = self.listener.accept()[0], socket.create_connection(self.target)
                    other.update({client: server, server: client})
                elif data := each.recv(65536):
                    if self.freeze_at_commit and b"COMMIT" in data:
                        self.frozen = True
                        break
                    other[each].sendall(data)
                    if b"DISCARD ALL" in data:
                        given_back = other[each]
                    elif each is given_back:
                        given_back = None  # In use again, so from here on it is too late.
                        if self.freeze_when_idle:
                            self.frozen = True
                            break
                else:
                    for end in (each, other.pop(each)):
                        other.pop(end, None)
                        end.close()
            time.sleep(0.02 if self.frozen else 0)
        for each in (self.listener, *other):
            each.close()

    def __enter__(self) -> Relay:
        return self

    def __exit__(self, *_: object) -> None:
        self.stopped = True
        self.thread.join()


def test_a_frozen_database_is_reported_as_quickly_as_without_reuse(url: str) -> None:
    with Relay(url) as relay, reuse_connections(relay.url):
        connections = [open_database(relay.url) for _ in range(3)]
        for connection in connections:
            connection.close()
        relay.frozen = True
        began = time.monotonic()
        with pytest.raises(DatabaseUnavailable):
            open_database(relay.url)
        # One wait, and not another one for the next idle session or for a new connection.
        assert time.monotonic() - began < db._OPTIONS["connect_timeout"] + 1.5
        assert db._POOLS[relay.url]._idle == []
        relay.frozen = False
        assert server_process(relay.url)


@pytest.mark.parametrize("reused", [True, False])
def test_nobody_waits_forever_for_a_reply(url: str, monkeypatch: pytest.MonkeyPatch, reused: bool) -> None:
    monkeypatch.setattr(Answering, "patience", 1.0)
    with Relay(url) as relay:
        pool = ConnectionPool(relay.url, connect_timeout=2, options="", patience=1.0)
        connection = pool.open() if reused else Answering.connect(relay.url)
        connection.execute("SELECT 1")
        relay.frozen = True
        began = time.monotonic()
        with pytest.raises(psycopg.OperationalError):
            connection.execute("SELECT 2")
        assert 0.9 < time.monotonic() - began < 2
        assert connection.closed and pool._idle == []
        relay.frozen = False


def test_an_error_from_the_database_does_not_end_the_connection(url: str) -> None:
    with Answering.connect(url, options="-c statement_timeout=100") as connection:
        with pytest.raises(psycopg.errors.QueryCanceled):  # An OperationalError too, but it is a reply.
            connection.execute("SELECT pg_sleep(1)")
        connection.rollback()
        assert connection.execute("SELECT 1").fetchone() == (1,)


def test_closing_a_connection_does_not_wait_for_a_frozen_database(url: str) -> None:
    with Relay(url) as relay, reuse_connections(relay.url):
        for unfinished in (False, True):
            connection = open_database(relay.url)
            connection.execute("SELECT 1")
            if not unfinished:
                connection.commit()
            relay.frozen = True
            began = time.monotonic()
            connection.close()
            assert time.monotonic() - began < db._OPTIONS["connect_timeout"] + 0.5
            assert db._POOLS[relay.url]._idle == []
            relay.frozen = False


def test_a_full_database_is_reported_and_used_again_later(url: str) -> None:
    role = f"pool_user_{uuid4().hex}"
    limited = urlsplit(url)
    limited_url = limited._replace(netloc=f"{role}:synthetic@{limited.hostname}:{limited.port}").geturl()
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(f"CREATE ROLE {role} LOGIN PASSWORD 'synthetic' CONNECTION LIMIT 2")
        try:
            with reuse_connections(limited_url):
                first, second = open_database(limited_url), open_database(limited_url)
                with pytest.raises(DatabaseUnavailable):
                    open_database(limited_url)
                first.close()
                assert server_process(limited_url)
                second.close()
        finally:
            admin.execute(f"DROP ROLE {role}")


def test_a_session_in_use_when_the_server_stops_is_closed_afterwards(url: str) -> None:
    with reuse_connections(url):
        connection = open_database(url)
        assert value(connection, "SELECT 1") == 1
    assert value(connection, "SELECT 1") == 1  # It may finish its work.
    connection.close()
    assert sessions(url) == 0


def test_a_withdrawn_browser_session_is_refused_on_a_reused_connection(
    r1_database: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with migrated_copy(r1_database, "pool") as copied, reuse_connections(copied.dsn):
        database: MigrationDatabase = copied
        owner = _app(database.dsn, tmp_path, monkeypatch)
        headers = _session(owner, "activity").headers()
        assert owner.client().get("/v1/activity", headers=headers).status_code == 200
        process = server_process(database.dsn)
        with database.connect() as c:
            c.execute("UPDATE panestria.browser_session SET revoked_at=now()")
        assert owner.client().get("/v1/activity", headers=headers).status_code == 401
        assert server_process(database.dsn) == process
        owner.app.state.health.shutdown()
