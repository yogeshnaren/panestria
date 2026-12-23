"""A test-process-owned Compose project, separate port and project-scoped volume."""

from __future__ import annotations

import os
import socket
import subprocess
from pathlib import Path

import psycopg
from psycopg import sql

from migration_harness import TEMPLATE, alembic, create_template

ROOT = Path(__file__).resolve().parents[1]


def free_port() -> int:
    """Return a currently unused loopback TCP port chosen by the kernel."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


# One disposable port per test process (override with R0_TEST_DATABASE_PORT).
# Deliberately not PANESTRIA_*: Settings rejects unknown variables with that prefix.
# Exported so every `docker compose` child publishes the same port.
TEST_DATABASE_PORT = int(os.environ.get("R0_TEST_DATABASE_PORT") or free_port())
os.environ["R0_TEST_DATABASE_PORT"] = str(TEST_DATABASE_PORT)
COMPOSE = [
    "docker",
    "compose",
    "-f",
    str(ROOT / "tests/fixtures/compose.r0-tests.yaml"),
    "-p",
    f"panestria-r0-tests-{os.getpid()}",
]
DATABASE_URL = (
    f"postgresql://panestria_synthetic:placeholder-not-a-secret@127.0.0.1:{TEST_DATABASE_PORT}/panestria_synthetic"
)
_SERVER, _NAME = DATABASE_URL.rsplit("/", 1)
started = False  # This session has tried to start the shared server, so it has to clean up.
_server: int | None = None  # The identity of the server that it has started.


def drop_database() -> None:
    """Remove the test's database, and end every connection that a test left open."""
    with psycopg.connect(f"{_SERVER}/postgres", autocommit=True) as admin:
        admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(_NAME)))


def fresh_database() -> None:
    """Give the test an empty database at head, at ``DATABASE_URL``.

    The first call starts the server and runs the migrations. Every later call copies
    that database, which takes a fraction of a second. ``_cleanup_regression_stack``
    removes the server at the end. A test that needs its own server, or that removes
    this one, only makes the next call start a new one.
    """
    global started, _server
    if _server is None or _server_with_template() != _server:
        started, _server = True, None
        subprocess.run([*COMPOSE, "down", "-v"], cwd=ROOT, check=False, capture_output=True)
        up = subprocess.run([*COMPOSE, "up", "-d", "--wait"], cwd=ROOT, text=True, capture_output=True, check=False)
        assert up.returncode == 0, up.stderr
        upgraded = alembic(DATABASE_URL, "upgrade", "head")
        assert upgraded.returncode == 0, upgraded.stderr
        create_template(DATABASE_URL)
        _server = _server_with_template()
    drop_database()
    with psycopg.connect(f"{_SERVER}/postgres", autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(sql.Identifier(_NAME), sql.Identifier(TEMPLATE)))


def _server_with_template() -> int | None:
    """The identity of the server at our address, which can be another session's, if it has the template."""
    query = "SELECT system_identifier FROM pg_control_system(), pg_database WHERE datname = %s"
    try:
        with psycopg.connect(f"{_SERVER}/postgres", connect_timeout=5) as admin:
            found = admin.execute(query, (TEMPLATE,)).fetchone()
    except psycopg.OperationalError:
        return None
    return None if found is None else int(found[0])
