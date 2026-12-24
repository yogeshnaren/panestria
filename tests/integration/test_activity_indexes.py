"""E32: the activity view reads one page from an index, and shows the same as without it."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

import psycopg
import pytest

from migration_harness import OWNER, PROJECT, disposable_database, seed_representative_rows
from panestria.contracts.activity import ProjectActivity
from panestria.kernel import activity
from panestria.kernel.goals import Actor
from panestria.kernel.uow import UnitOfWork

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools" / "perf"))
from history import add_history  # noqa: E402

INDEXES = ("ix_ask_request_project_newest", "ix_goal_project_newest")
ACTOR = Actor(OWNER, PROJECT)


class Explained(UnitOfWork):
    """Also keeps the plan that PostgreSQL chooses for the page."""

    plan: str = ""

    def execute(self, query: Any, params: Any = ()) -> Any:
        if str(query).startswith("WITH page"):
            rows = self.connection.execute("EXPLAIN (ANALYZE, TIMING OFF, SUMMARY OFF) " + query, params).fetchall()
            self.plan = "\n".join(row[0] for row in rows)
        return super().execute(query, params)


def pages(connection: psycopg.Connection[Any], number: int) -> tuple[list[ProjectActivity], str]:
    connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    found, plan, before = [], "", None
    for _ in range(number):
        uow = Explained(connection)
        found.append(activity.project_activity(uow, ACTOR, before=before, limit=16))
        plan, before = plan or uow.plan, found[-1].next_cursor
    connection.rollback()
    return found, plan


@pytest.fixture(scope="module")
def year(r1_database: str) -> Any:
    with disposable_database(r1_database, "head", label="activity_index") as db:
        seed_representative_rows(db)
        add_history(db.dsn, ACTOR, goals=200, asks=1500)
        yield db


def test_the_page_comes_from_the_indexes_and_reads_only_what_it_shows(year: Any) -> None:
    with year.connect() as c:
        _, plan = pages(c, 1)
    for index in INDEXES:
        read = re.search(rf"{index} .*actual rows=(\d+) ", plan)
        assert read is not None and int(read[1]) <= 17, plan  # One more than the page shows.


def test_every_page_is_the_same_as_without_the_indexes(year: Any) -> None:
    with year.connect() as c:
        with_indexes, _ = pages(c, 12)
    with year.connect(autocommit=True) as c:
        definitions = [
            c.execute("SELECT indexdef FROM pg_indexes WHERE indexname=%s", (index,)).fetchone()[0] for index in INDEXES
        ]
        for index in INDEXES:
            c.execute(f"DROP INDEX panestria.{index}")
        try:
            with year.connect() as other:
                without, plan = pages(other, 12)
        finally:
            for definition in definitions:
                c.execute(definition)
    assert not any(index in plan for index in INDEXES)
    assert [page.entries for page in with_indexes] == [page.entries for page in without]
    assert len({entry.id for page in with_indexes for entry in page.entries}) == 12 * 16
