"""The R0 tests share one database server, and still cannot see each other's data."""

from __future__ import annotations

import subprocess

import psycopg
import pytest

from migration_harness import MigrationDatabase, current_head
from stack_support import COMPOSE, DATABASE_URL, ROOT, drop_database, fresh_database


def test_every_test_gets_an_empty_database_on_the_shared_server() -> None:
    fresh_database()
    try:
        left_open = psycopg.connect(DATABASE_URL, autocommit=True)
        left_open.execute("INSERT INTO panestria.principal (id, display_name) VALUES (gen_random_uuid(), 'earlier')")
        left_open.execute("CREATE TABLE panestria.left_behind ()")
        fresh_database()
        with pytest.raises(psycopg.OperationalError):
            left_open.execute("SELECT 1")
        with psycopg.connect(DATABASE_URL) as connection:
            found = connection.execute(
                "SELECT (SELECT count(*) FROM panestria.principal), to_regclass('panestria.left_behind')"
            ).fetchone()
        assert found == (0, None)
        assert MigrationDatabase(DATABASE_URL).revision() == current_head()
        # A test may remove the server, as the restore test does. The next one then gets a new server.
        subprocess.run([*COMPOSE, "down", "-v"], cwd=ROOT, check=True, capture_output=True)
        fresh_database()
        with psycopg.connect(DATABASE_URL) as connection:
            assert connection.execute("SELECT count(*) FROM panestria.goal").fetchone() == (0,)
    finally:
        drop_database()
