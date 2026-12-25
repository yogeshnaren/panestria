"""Delete a memory for good. Its text leaves the database; a tombstone without text stays.

The work is done by ``panestria.purge_memory`` in the database (migration 0045). Here are the way to it, and the
removal of the old copies that PostgreSQL keeps of every deleted row.
"""

from __future__ import annotations

import time
from typing import Any, Literal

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
# These hold only digests of it, and grow with every question, so nobody should have to wait for a rewrite. A plain
# VACUUM frees the place of the old rows, but does not overwrite it: the bytes of a digest stay until a new row does.
_DIGEST_TABLES = ("context_pack", "ask_request", "ask_profile_context", "learning_record", "memory_use_event")
_TOMBSTONE = (
    "SELECT item_id::text,texts,answers,corrections,examples,purged_by::text,purged_at"
    " FROM panestria.memory_tombstone WHERE owner_id=%s AND project_id=%s AND purged_at IS NOT NULL"
)
# About half a second of work, so that an answer that is still being written can wait for it.
_ANSWERS_AT_ONCE = 500
# How long the longest step of a purge may take, and how long to wait for the database to say so.
STEP_SECONDS = 60
PATIENCE_SECONDS = STEP_SECONDS + 15.0
_SHOWN = 20
# To write more than this anew takes too long whatever the disk does, so one try is enough.
_LARGE_BYTES = 32 * 1024 * 1024
_CLEANING_SECONDS = 45.0

OldCopies = Literal["in_use", "too_slow", "failed"]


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


def find_purging(uow: UnitOfWork, actor: Actor, shown: list[str]) -> tuple[str, ...]:
    """The memories whose purge has begun, but is not done, so their text is still there. Each of ``shown`` that is
    one of them, and then others, the newest first."""
    found = uow.execute(
        "SELECT item_id::text FROM panestria.memory_tombstone WHERE owner_id=%s AND project_id=%s AND purged_at IS NULL"
        " ORDER BY item_id=ANY(%s::uuid[]) DESC,working_at DESC,item_id LIMIT %s",
        (actor.owner_id, actor.project_id, shown, len(shown) + 20),
    )
    return tuple(row[0] for row in found.fetchall())


def purge_has_begun(uow: UnitOfWork, item_id: str) -> bool:
    """From then on nothing brings the memory back, also if the purge is not done."""
    row = uow.execute("SELECT 1 FROM panestria.memory_tombstone WHERE item_id=%s", (item_id,)).fetchone()
    return row is not None


class MemoryPurge:
    def preview(self, uow: UnitOfWork, actor: Actor, item_id: str) -> dict[str, object]:
        """What a purge would delete now, in numbers. After it, what it has deleted."""
        # It reads every correction, example and memory. For 20,000 of them that takes a second.
        uow.execute("SET LOCAL statement_timeout='8s'")
        row = uow.execute(
            "SELECT i.status,i.row_version,(SELECT count(*) FROM panestria.memory_revision r WHERE r.item_id=i.id),"
            " COALESCE(t.answers,0)+(SELECT count(DISTINCT u.context_pack_id) FROM panestria.memory_use_event u"
            " WHERE u.item_id=i.id AND u.stage='included'),COALESCE(t.corrections,0),t.item_id IS NOT NULL,"
            " EXISTS (SELECT 1 FROM unnest(panestria.words_of_memory(i.id)) w WHERE strpos(w,' ')=0)"
            " FROM panestria.memory_item i LEFT JOIN panestria.memory_tombstone t ON t.item_id=i.id"
            " WHERE i.id=%s AND i.owner_id=%s AND i.project_id=%s",
            (item_id, actor.owner_id, actor.project_id),
        ).fetchone()
        if row is None:
            return self._purged(uow, actor, item_id)
        sure: dict[str, list[str]] = {"correction": [], "example": [], "memory": []}
        similar = []
        for kind, identity, is_copy in uow.execute(
            "SELECT kind,id,sure FROM panestria.copies_of_memory(%s) ORDER BY kind,id", (item_id,)
        ).fetchall():
            if is_copy:
                sure[kind].append(identity)
            else:
                similar.append({"kind": kind, "id": identity})
        return {
            "item_id": item_id,
            "state": "PURGING" if row[5] else row[0],
            "row_version": row[1],
            "texts": row[2],
            "answers": row[3],
            "corrections": row[4] + len(sure["correction"]),
            "examples": len(sure["example"]),
            # Everything else with this one word goes, whatever it is about.
            "single_word": row[6],
            # They stay. Each is a memory of its own, which its owner can purge as well.
            "other_memories": sure["memory"],
            # They stay too: they have the text only inside of longer words, so they may mean something else.
            "similar": similar[:_SHOWN],
            "similar_count": len(similar),
        }

    def begin(self, uow: UnitOfWork, actor: Actor, item_id: str, expected_version: int) -> None:
        """Forgets the memory for good. When this is saved no question uses it, so none waits for the rest.

        Nothing to do for a memory that is purged, or whose purge has begun: whoever repeats it knows an old version.
        """
        self._step(uow, actor, item_id, expected_version, 0)

    def purge(
        self,
        connection: psycopg.Connection[Any],
        actor: Actor,
        item_id: str,
        expected_version: int,
        *,
        seconds: float = 50.0,
    ) -> dict[str, object]:
        """Irreversible. For a memory that is purged already it only answers what the first time did.

        A memory can be part of very many answers. So this saves its work in portions, and stops after ``seconds``.
        Then the state is PURGING: the text is still there, and the next call goes on where this one stopped.
        """
        deadline, uow = time.monotonic() + seconds, UnitOfWork(connection)
        while True:
            with connection.transaction():
                done, answers, corrections, texts = self._step(uow, actor, item_id, expected_version, _ANSWERS_AT_ONCE)
            if done:
                break
            if time.monotonic() >= deadline:
                counts = {"texts": texts, "answers": answers, "corrections": corrections}
                return {"item_id": item_id, "state": "PURGING", **counts}
        # PostgreSQL counts deleted rows, but tells others of it only when this connection rests for a while or ends.
        # If that came after ``remove_old_copies``, clean tables would seem to have old copies again.
        uow.execute("SELECT pg_stat_force_next_flush()")
        return self._purged(uow, actor, item_id)

    def _step(self, uow: UnitOfWork, actor: Actor, item_id: str, version: int, answers: int) -> tuple[Any, ...]:
        if answers:
            uow.execute(f"SET LOCAL statement_timeout='{STEP_SECONDS}s'")
            uow.execute(f"SET LOCAL lock_timeout='{STEP_SECONDS}s'")
        try:
            row = uow.execute(
                "SELECT purged_at IS NOT NULL,answers,corrections,texts FROM panestria.purge_memory(%s,%s,%s,%s,%s)",
                # No memory has a version as high as the highest number that the database knows.
                (item_id, actor.owner_id, actor.project_id, min(version, 2**63 - 1), answers),
            ).fetchone()
        except psycopg.errors.NoDataFound:
            raise KernelDenied("not_found") from None
        except psycopg.errors.ObjectNotInPrerequisiteState:
            raise KernelDenied("version_conflict") from None
        assert row is not None
        return row

    def _purged(self, uow: UnitOfWork, actor: Actor, item_id: str) -> dict[str, object]:
        found = find_purged(uow, actor, item_id, limit=2)
        if len(found) != 1 or found[0].item_id != item_id:
            raise KernelDenied("not_found")
        return found[0].model_dump(mode="json")


def remove_old_copies(
    connection: psycopg.Connection[Any], *, seconds: float = 15.0, rewrite: bool = False
) -> OldCopies | None:
    """Remove what PostgreSQL still keeps of the rows that a purge has deleted. None if nothing of a text is left.
    Bytes of digests can be left in freed space, see ``_DIGEST_TABLES``.

    A deleted row stays in the files of the database until a VACUUM. Autovacuum may never come to tables this small:
    it waits for 50 changed rows and more. And a plain VACUUM only marks the place as free, and keeps the words in the
    search index. So the tables with texts are written anew. Otherwise this says why old copies are left:

    - ``in_use``: another open transaction may still read them, or uses the table. Later it will work.
    - ``too_slow``: nobody can use a table while it is written anew, and a question gives up after two seconds. So
      this stops before. The table is large or the disk is busy. With ``rewrite`` it takes the time that it needs.
    - ``failed``: for example because the disk has no room for a second copy of the table.

    It runs after the purge, on a connection of its own. Whatever goes wrong here does not undo the purge.
    """
    waiting: dict[str, OldCopies] = {f"panestria.{name}": "in_use" for name in _TEXT_TABLES}
    waiting["pg_catalog.pg_statistic"] = "in_use"
    if rewrite:
        seconds = float(STEP_SECONDS)
    deadline = time.monotonic() + seconds
    large: set[str] = set()
    try:
        connection.autocommit = True
        # Workers would share 64 MB of memory with each other. A container has less than that, and VACUUM would fail.
        connection.execute("SET max_parallel_maintenance_workers=0")
        for pause in (0, 0.5, 1, 2, 4, 8):  # PostgreSQL's own analysis of a table can also still read old rows.
            time.sleep(max(0.0, min(pause, deadline - time.monotonic())))
            for name in [name for name in waiting if name not in large]:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                problem = _written_anew(connection, name, left if rewrite else 1.5)
                if problem is None:
                    del waiting[name]
                else:
                    waiting[name] = problem
                    if problem == "too_slow" and _size(connection, name) > _LARGE_BYTES:
                        large.add(name)
            if waiting.keys() <= large or time.monotonic() >= deadline:
                break
        # This stops nobody, so it has time of its own: a table with a row for each question can be large. A table
        # that could not be written anew gets at least room for new texts, which then overwrite the old ones.
        deadline = time.monotonic() + _CLEANING_SECONDS
        for name in (*waiting, *(f"panestria.{name}" for name in _DIGEST_TABLES)):
            problem = _vacuum(connection, name, "", max(3.0, deadline - time.monotonic()))
            if problem is not None:
                waiting.setdefault(name, problem)
    except psycopg.Error:
        return "failed"
    return "too_slow" if "too_slow" in waiting.values() else "in_use" if waiting else None


def _vacuum(connection: psycopg.Connection[Any], table: str, options: str, seconds: float) -> OldCopies | None:
    connection.execute(f"SET statement_timeout={max(1, int(seconds * 1000))}")
    # Whoever wants to read a table waits behind a VACUUM FULL that waits. A plain VACUUM lets everybody pass, and
    # PostgreSQL's own cleaning makes room for it after a second.
    wait = min(seconds, 1.0 if options else 2.5)
    connection.execute(f"SET lock_timeout={max(1, int(wait * 1000))}")
    try:
        connection.execute(f"VACUUM {options} {table}")
    except psycopg.errors.LockNotAvailable:
        return "in_use"
    except psycopg.errors.QueryCanceled:
        return "too_slow"
    return None


def _size(connection: psycopg.Connection[Any], table: str) -> int:
    row = connection.execute("SELECT pg_total_relation_size(%s::regclass)", (table,)).fetchone()
    return int(row[0]) if row else 0


def _written_anew(connection: psycopg.Connection[Any], table: str, seconds: float) -> OldCopies | None:
    row = connection.execute("SELECT clock_timestamp()").fetchone()
    assert row is not None
    # An empty table is no exception: its indexes can still have the old texts. ANALYZE counts what could not be
    # removed. Asking for it is the only way to learn of that.
    problem = _vacuum(connection, table, "(FULL, ANALYZE)", seconds)
    if problem is not None:
        return problem
    if table == "pg_catalog.pg_statistic":
        return None  # Every ANALYZE leaves old rows there. The migration 0045 keeps texts out of new ones.
    clean = connection.execute(
        "SELECT last_analyze>=%s AND n_dead_tup=0 FROM pg_catalog.pg_stat_all_tables WHERE relid=%s::regclass",
        (row[0], table),
    ).fetchone()
    return None if clean == (True,) else "in_use"
