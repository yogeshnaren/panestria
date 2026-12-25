"""0045: an upgrade changes no row and forgets samples of texts; a downgrade refuses once something is purged."""

from __future__ import annotations

import psycopg
import pytest
from test_activity_indexes import ACTOR, requests_and_goals

from migration_harness import (
    MigrationDatabase,
    disposable_database,
    seed_representative_rows,
    upgrade_from_previous_head,
)
from panestria.contracts.memory import MemoryObservation, MemorySubmission
from panestria.kernel.uow import UnitOfWork
from panestria.memory.service import MemoryService

BEFORE, REVISION = "0044_activity_page_indexes", "0045_memory_purge"
TEXT = "My dentist is Quirin Zwiebelfisch."
EVIDENCE = "said zwiebelfisch"
SAMPLES = """SELECT tablename,attname FROM pg_stats WHERE schemaname='panestria' AND
    concat_ws(' ',most_common_vals::text,histogram_bounds::text,most_common_elems::text) ~* 'zwiebelfisch'"""


# An index on an expression has samples of its own.
QUESTIONS = """SELECT tablename,attname FROM pg_stats WHERE schemaname='panestria' AND
    concat_ws(' ',most_common_vals::text,histogram_bounds::text,most_common_elems::text)
    ~ (SELECT string_agg(DISTINCT metadata->>'question_sha256','|') FROM panestria.context_pack)"""
EXPRESSIONS = """SELECT i.indexrelid::regclass::text,a.attstattarget FROM pg_index i
    JOIN pg_attribute a ON a.attrelid=i.indexrelid AND i.indkey[a.attnum-1]=0
    WHERE i.indrelid='panestria.context_pack'::regclass"""


def memories(db: MigrationDatabase) -> None:
    requests_and_goals(db)
    with db.connect() as c:
        service, uow = MemoryService(), UnitOfWork(c)
        first = service.add(uow, ACTOR, MemorySubmission(body=TEXT, label="INTERNAL", pinned=True))
        service.correct(uow, ACTOR, first.item_id, 0, MemorySubmission(body=TEXT + " Room 4.", label="CONFIDENTIAL"))
        kept = service.add(uow, ACTOR, MemorySubmission(body=TEXT + " Secret.", label="RESTRICTED"))
        for observer in ("owner", "another"):  # A sample is a value that comes more than once.
            seen = MemoryObservation(
                stage="candidate_helped", observer_kind="human", observer_id=observer, evidence_ref=EVIDENCE
            )
            service.record_usage(uow, ACTOR, kept, seen)
    with db.connect(autocommit=True) as c:
        c.execute("ANALYZE")
        found = c.execute(SAMPLES).fetchall()
        assert {("memory_source", "body"), ("memory_use_event", "evidence_ref")} <= set(found)


def test_an_upgrade_from_0044_changes_no_row_and_forgets_samples_of_texts(r1_database: str) -> None:
    def check(db: MigrationDatabase) -> None:
        with db.connect(autocommit=True) as c:
            assert c.execute(SAMPLES).fetchall() == []
            assert c.execute(EXPRESSIONS).fetchall() == [("panestria.ix_context_pack_question", 0)]
            c.execute(
                "INSERT INTO panestria.context_pack(id,owner_id,project_id,request_id,sha256,privacy_label,metadata)"
                " SELECT gen_random_uuid(),%s,%s,gen_random_uuid(),repeat('a',64),'PRIVATE',"
                " jsonb_build_object('question_sha256',encode(sha256(('question '||n%%3)::bytea),'hex'))"
                " FROM generate_series(1,30) n",
                (ACTOR.owner_id, ACTOR.project_id),
            )
            c.execute("ANALYZE")
            assert c.execute(SAMPLES).fetchall() == [] and c.execute(QUESTIONS).fetchall() == []
        with db.connect() as c:
            found = MemoryService().search(UnitOfWork(c), ACTOR, "dentist")
            assert [hit.body for hit in found] == [TEXT + " Room 4."]
            item = found[0].ref
            c.execute(
                "SELECT panestria.purge_memory(%s,%s,%s,%s,1)",
                (item.item_id, ACTOR.owner_id, ACTOR.project_id, item.row_version),
            )
            assert MemoryService().search(UnitOfWork(c), ACTOR, "dentist") == []

    upgrade_from_previous_head(r1_database, seed=memories, check=check, start=BEFORE)


def test_a_downgrade_restores_0044_unless_something_is_purged(r1_database: str) -> None:
    with disposable_database(r1_database, BEFORE, label="memory_purge_down") as db:
        seed_representative_rows(db, workflow=False)
        memories(db)
        schema, rows = db.schema_fingerprint(), db.data_snapshot()
        db.migrate("upgrade", REVISION)
        db.migrate("downgrade", BEFORE)
        assert db.schema_fingerprint() == schema and db.data_snapshot() == rows
        with db.connect() as c, pytest.raises(psycopg.errors.RaiseException, match="immutable"):
            c.execute("DELETE FROM panestria.memory_source")
        db.migrate("upgrade", REVISION)
        with db.connect() as c:
            c.execute(
                "SELECT panestria.purge_memory(id,owner_id,project_id,row_version,1) FROM panestria.memory_item LIMIT 1"
            )
        refused = db.alembic("downgrade", BEFORE)
        assert refused.returncode != 0 and "panestria.memory_tombstone (1 row) would be dropped" in refused.stderr
        assert db.revision() == REVISION
