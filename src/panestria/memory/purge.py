"""Delete a memory for good. Its text leaves the database; a tombstone without text stays.

The work is done by ``panestria.purge_memory`` in the database (migration 0045). Here are the way to it, and the
removal of the old copies that PostgreSQL keeps of every deleted row.
"""

from __future__ import annotations

import time
from typing import Any

import psycopg

from panestria.contracts.memory import PurgedMemory
from panestria.kernel.errors import KernelDenied
from panestria.kernel.goals import Actor
from panestria.kernel.uow import UnitOfWork

# The tables that hold texts. They grow with what an owner writes, not with use, so it is quick to write them anew.
_TEXT_TABLES = (
    "memory_source",
    "memory_revision",
    "memory_item",
    "memory_review",
    "memory_classification",
    "user_correction",
    "curated_example_review",
    "curated_example_withdrawal",
)
# These hold only digests of it, and grow with every question, so nobody should have to wait for a rewrite.
_DIGEST_TABLES = ("context_pack", "ask_request", "ask_profile_context", "learning_record", "memory_use_event")
_TOMBSTONE = (
    "SELECT item_id::text,texts,answers,corrections,examples,purged_by::text,purged_at"
    " FROM panestria.memory_tombstone WHERE owner_id=%s AND project_id=%s"
)


def find_purged(uow: UnitOfWork, actor: Actor, item_id: str, *, limit: int = 20) -> tuple[PurgedMemory, ...]:
    """The purged memories whose id, or the id of one of their texts, begins like this. The newest first."""
    found = uow.execute(
        _TOMBSTONE + " AND (starts_with(item_id::text,%s)"
        " OR EXISTS (SELECT 1 FROM unnest(source_ids) source WHERE starts_with(source::text,%s)))"
        " ORDER BY purged_at DESC,item_id LIMIT %s",
        (actor.owner_id, actor.project_id, item_id, item_id, limit),
    )
    names = [column.name for column in found.description or ()]
    return tuple(PurgedMemory(**dict(zip(names, row, strict=True))) for row in found.fetchall())


class MemoryPurge:
    def preview(self, uow: UnitOfWork, actor: Actor, item_id: str) -> dict[str, object]:
        """What a purge would delete now, in numbers. After it, what it has deleted."""
        row = uow.execute(
            "SELECT status,row_version,(SELECT count(*) FROM panestria.memory_revision r WHERE r.item_id=i.id),"
            " (SELECT count(*) FROM panestria.asks_with_memory(i.id)) FROM panestria.memory_item i"
            " WHERE i.id=%s AND i.owner_id=%s AND i.project_id=%s",
            (item_id, actor.owner_id, actor.project_id),
        ).fetchone()
        if row is None:
            return self._purged(uow, actor, item_id)
        copies: dict[str, list[str]] = {"correction": [], "example": [], "memory": []}
        for kind, identity in uow.execute(
            "SELECT kind,id FROM panestria.copies_of_memory(%s) ORDER BY id", (item_id,)
        ).fetchall():
            copies[kind].append(identity)
        return {
            "item_id": item_id,
            "state": row[0],
            "row_version": row[1],
            "texts": row[2],
            "answers": row[3],
            "corrections": len(copies["correction"]),
            "examples": len(copies["example"]),
            # They stay. Each is a memory of its own, which its owner can purge as well.
            "other_memories": copies["memory"],
        }

    def purge(self, uow: UnitOfWork, actor: Actor, item_id: str, expected_version: int) -> dict[str, object]:
        """Irreversible. For a memory that is purged already it only answers what the first time did.

        A memory that was part of 20,000 answers takes about ten seconds. Whoever suppresses it first, in a transaction
        of its own, makes no question wait: then none uses it, and this locks nothing that another one needs.
        """
        uow.execute("SET LOCAL statement_timeout='60s'")
        try:
            uow.execute(
                "SELECT panestria.purge_memory(%s,%s,%s,%s)",
                (item_id, actor.owner_id, actor.project_id, expected_version),
            )
        except psycopg.errors.NoDataFound:
            raise KernelDenied("not_found") from None
        except psycopg.errors.ObjectNotInPrerequisiteState:
            raise KernelDenied("version_conflict") from None
        # PostgreSQL counts deleted rows, but tells others of it only when this connection rests for a while or ends.
        # If that came after ``remove_old_copies``, clean tables would seem to have old copies again.
        uow.execute("SELECT pg_stat_force_next_flush()")
        return self._purged(uow, actor, item_id)

    def _purged(self, uow: UnitOfWork, actor: Actor, item_id: str) -> dict[str, object]:
        found = find_purged(uow, actor, item_id, limit=2)
        if len(found) != 1 or found[0].item_id != item_id:
            raise KernelDenied("not_found")
        return found[0].model_dump(mode="json")


def remove_old_copies(connection: psycopg.Connection[Any], *, seconds: float = 15.0) -> bool:
    """Remove what PostgreSQL still keeps of the rows that a purge has deleted. True if nothing of a text is left.

    A deleted row stays in the files of the database until a VACUUM. Autovacuum may never come to tables this small:
    it waits for 50 changed rows and more. And a plain VACUUM only marks the place as free, and keeps the words in the
    search index. So the tables with texts are written anew. Not even that removes a row which another open
    transaction may still read; then this answers False, and can be repeated later.

    It runs after the purge, on a connection of its own. Whatever goes wrong here does not undo the purge.
    """
    deadline = time.monotonic() + seconds
    try:
        connection.autocommit = True
        # Workers would share 64 MB of memory with each other. A container has less than that, and VACUUM would fail.
        connection.execute("SET max_parallel_maintenance_workers=0")
        waiting = [f"panestria.{name}" for name in _TEXT_TABLES] + ["pg_catalog.pg_statistic"]
        for attempt in range(4):
            time.sleep(0.5 if attempt else 0)
            waiting = [name for name in waiting if time.monotonic() > deadline or not _written_anew(connection, name)]
            if not waiting or time.monotonic() > deadline:
                break
        if waiting:
            return False
        for name in _DIGEST_TABLES:  # This stops nobody.
            connection.execute(f"SET statement_timeout={max(1, int((deadline - time.monotonic()) * 1000))}")
            connection.execute(f"VACUUM panestria.{name}")
        return True
    except psycopg.Error:
        return False


def _written_anew(connection: psycopg.Connection[Any], table: str) -> bool:
    # Nobody can read a table while it is written anew, or while this waits for it, and a question gives up after two
    # seconds. A busy disk can take longer, because every new file has to reach it. Then there is another try.
    connection.execute("SET statement_timeout='1500ms'")
    try:
        row = connection.execute("SELECT clock_timestamp(),pg_relation_size(%s::regclass)", (table,)).fetchone()
        assert row is not None
        if row[1] == 0:
            return True  # Most owners have no corrections and no examples.
        # ANALYZE counts what could not be removed. Asking for it is the only way to learn of that.
        connection.execute(f"VACUUM (FULL, ANALYZE) {table}")
    except (psycopg.errors.QueryCanceled, psycopg.errors.LockNotAvailable):
        return False
    if table == "pg_catalog.pg_statistic":
        return True  # Every ANALYZE leaves old rows there. The migration 0045 keeps texts out of new ones.
    clean = connection.execute(
        "SELECT last_analyze>=%s AND n_dead_tup=0 FROM pg_catalog.pg_stat_all_tables WHERE relid=%s::regclass",
        (row[0], table),
    ).fetchone()
    return clean == (True,)
