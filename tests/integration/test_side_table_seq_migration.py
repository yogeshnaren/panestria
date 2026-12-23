"""RP 1.7 (ARCH-P2-5): side tables store the seq of their event instead of drawing their own.

Migration 0043 drops the ``nextval`` default that made seven side tables draw ``seq``
from the event sequence outside the ADR 0002 lock. Their services now append the
event first and insert the row with that event's seq. Every database here is a
disposable ``CREATE DATABASE`` on the session test server; synthetic data only.
"""

from __future__ import annotations

import hashlib
from uuid import uuid4

from psycopg.types.json import Jsonb

from migration_harness import (
    OWNER,
    PROJECT,
    MigrationDatabase,
    disposable_database,
    seed_representative_rows,
    upgrade_from_previous_head,
)
from panestria.contracts.research import ResearchArtifactRef, ResearchLimits, ResearchRequestRecord, ResearchScope
from panestria.kernel.goals import Actor
from panestria.kernel.research_requests import ResearchRequestService
from panestria.kernel.uow import UnitOfWork

# Named revisions, not head-1 and head: these tests must keep proving 0043 after later
# migrations land, and their plain-SQL seed relies on the defaults that 0043 removes.
BEFORE_0043 = "0042_task_event_kind_indexes"
REVISION = "0043_side_table_event_seq"
# Each row stores the seq of the event appended with it, so seq has no default.
EVENT_SEQ_TABLES = (
    "connection_grant_decision",
    "connection_grant_review",
    "connection_grant_revision",
    "research_claim",
    "research_request",
    "research_source_capture",
    "research_source_snapshot",
)
# No event accompanies these project-scoped rows (task_event.goal_id is NOT NULL),
# so they still default to the event sequence. RP 1.7 leaves them to an owner decision.
EVENTLESS_TABLES = ("curated_example_review", "curated_example_withdrawal", "local_project_setup", "profile_event")

_SEQ_DEFAULTS = (
    "SELECT table_name, is_nullable, column_default FROM information_schema.columns"
    " WHERE table_schema='panestria' AND column_name='seq' AND table_name = ANY(%s) ORDER BY 1"
)


def test_only_eventless_side_tables_still_default_to_the_event_sequence(r1_database: str) -> None:
    with disposable_database(r1_database, "head", label="seq_ratchet") as db, db.connect() as c:
        borrowing = c.execute(
            "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema='panestria'"
            " AND position('panestria.task_event' in column_default) > 0 ORDER BY 1, 2"
        ).fetchall()
        columns = c.execute(_SEQ_DEFAULTS, (list(EVENT_SEQ_TABLES),)).fetchall()
        unique = c.execute(
            "SELECT conrelid::regclass::text FROM pg_constraint WHERE connamespace='panestria'::regnamespace"
            " AND contype='u' AND pg_get_constraintdef(oid)='UNIQUE (seq)'"
        ).fetchall()
    # A new table that borrows the event sequence must be reviewed here, not added silently.
    assert borrowing == [(table, "seq") for table in EVENTLESS_TABLES]
    assert columns == [(table, "NO", None) for table in EVENT_SEQ_TABLES]
    assert {f"panestria.{table}" for table in EVENT_SEQ_TABLES} <= {row[0] for row in unique}


def _seed_side_tables(db: MigrationDatabase) -> None:
    """One row in every table whose seq defaults to the event sequence at 0042, by plain SQL."""
    with db.connect() as c:
        found = c.execute(
            "SELECT t.goal_id::text, t.id::text FROM panestria.task t JOIN panestria.goal g ON g.id=t.goal_id"
            " WHERE g.owner_id=%s ORDER BY g.intent LIMIT 1",
            (OWNER,),
        ).fetchone()
        assert found is not None
        goal, task = found

        def artifact(kind: str) -> tuple[str, str]:
            identifier = str(uuid4())
            sha = hashlib.sha256(identifier.encode()).hexdigest()
            c.execute(
                "INSERT INTO panestria.artifact(id,task_id,kind,store_key,sha256,privacy_class,size_bytes)"
                " VALUES (%s,%s,%s,%s,%s,'PUBLIC',64)",
                (identifier, task, kind, sha, sha),
            )
            return identifier, sha

        request, (question, question_sha) = str(uuid4()), artifact("research.question")
        c.execute(
            "INSERT INTO panestria.research_request(id,schema_version,owner_id,project_id,goal_id,task_id,"
            "question_artifact_id,question_sha256,question_size_bytes,privacy_class,max_sources,max_source_bytes,"
            "max_total_bytes,max_redirects,deadline_seconds,request_sha256)"
            " VALUES (%s,1,%s,%s,%s,%s,%s,%s,64,'PUBLIC',4,1024,4096,1,30,%s)",
            (request, OWNER, PROJECT, goal, task, question, question_sha, "a1" * 32),
        )
        snapshot, (fetch, fetch_sha) = str(uuid4()), artifact("research.fetch")
        receipt = {
            "schema_version": 1,
            "artifact_id": fetch,
            "task_id": task,
            "sha256": fetch_sha,
            "size_bytes": 64,
            "privacy_label": "PUBLIC",
        }
        scope = {"owner_id": OWNER, "project_id": PROJECT, "goal_id": goal, "task_id": task}
        body = {
            "schema_version": 1,
            "snapshot": {"snapshot_id": snapshot, "request_id": request, "scope": scope, "completeness": "ERROR"},
            "fetch_receipt": receipt,
        }
        c.execute(
            "INSERT INTO panestria.research_source_snapshot(id,request_id,owner_id,project_id,goal_id,task_id,"
            "schema_version,body,body_sha256,privacy_class,completeness)"
            " VALUES (%s,%s,%s,%s,%s,%s,1,%s,%s,'PUBLIC','ERROR')",
            (snapshot, request, OWNER, PROJECT, goal, task, Jsonb(body), "b2" * 32),
        )
        c.execute(
            "INSERT INTO panestria.research_source_artifact(snapshot_id,role,ordinal,reference)"
            " VALUES (%s,'fetch',0,%s)",
            (snapshot, Jsonb(receipt)),
        )
        proof, proof_sha = artifact("research.proof")
        c.execute(
            "INSERT INTO panestria.research_source_capture(snapshot_id,task_id,metadata_sha256,proof_artifact_id,"
            "proof_sha256,proof_size_bytes,privacy_class) VALUES (%s,%s,%s,%s,%s,64,'PUBLIC')",
            (snapshot, task, "b2" * 32, proof, proof_sha),
        )
        (payload, payload_sha), (report, report_sha) = artifact("research.claim"), artifact("research.claim-report")
        c.execute(
            "INSERT INTO panestria.research_claim(id,request_id,owner_id,project_id,goal_id,task_id,"
            "payload_artifact_id,payload_sha256,payload_size_bytes,report_artifact_id,report_sha256,report_size_bytes,"
            "privacy_class,draft_kind,verdict,verified_passage_count,support_status,verifier_version)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,64,%s,%s,64,'PUBLIC','FACT','NO_EVIDENCE',0,'NOT_ASSESSED',"
            "'source-citation-v1')",
            (str(uuid4()), request, OWNER, PROJECT, goal, task, payload, payload_sha, report, report_sha),
        )
        grant, review, policy_ref = str(uuid4()), str(uuid4()), "project-policy:1:" + "c3" * 32
        c.execute(
            "INSERT INTO panestria.connection_grant(id,owner_id,project_id) VALUES (%s,%s,%s)", (grant, OWNER, PROJECT)
        )
        c.execute(
            "INSERT INTO panestria.connection_grant_review(id,grant_id,owner_id,project_id,goal_id,task_id,"
            "expected_version,operation,request_sha256,manifest_sha256,manifest_body,policy_ref,effect_digest,expires_at)"
            " VALUES (%s,%s,%s,%s,%s,%s,0,'REPLACE',%s,%s,%s,%s,%s,clock_timestamp()+interval '10 minutes')",
            (
                review,
                grant,
                OWNER,
                PROJECT,
                goal,
                task,
                "d4" * 32,
                "e5" * 32,
                Jsonb({"synthetic": True}),
                policy_ref,
                "f6" * 32,
            ),
        )
        c.execute(
            "INSERT INTO panestria.connection_grant_decision(review_id,grant_id,owner_id,project_id,expected_version,"
            "effect_digest,decision,granted_version,decided_by) VALUES (%s,%s,%s,%s,0,%s,'APPROVED',1,%s)",
            (review, grant, OWNER, PROJECT, "f6" * 32, OWNER),
        )
        c.execute(
            "INSERT INTO panestria.connection_grant_revision(grant_id,version,owner_id,project_id,review_id,"
            "manifest_sha256,operation,policy_ref) VALUES (%s,1,%s,%s,%s,%s,'REPLACE',%s)",
            (grant, OWNER, PROJECT, review, "e5" * 32, policy_ref),
        )
        c.execute("UPDATE panestria.connection_grant SET current_version=1 WHERE id=%s", (grant,))
        c.execute(
            "INSERT INTO panestria.curated_example_review(review_sha256,owner_id,project_id,example_sha256,"
            "content_sha256,preview,eligibility,purpose_consent,decided_by,expires_at)"
            " VALUES (%s,%s,%s,%s,%s,%s,'UNKNOWN',false,%s,clock_timestamp()+interval '1 day')",
            ("a7" * 32, OWNER, PROJECT, "c9" * 32, "b8" * 32, Jsonb({"synthetic": True}), OWNER),
        )
        c.execute(
            "INSERT INTO panestria.curated_example_withdrawal(owner_id,project_id,content_sha256,review_sha256,"
            "withdrawn_by) VALUES (%s,%s,%s,%s,%s)",
            (OWNER, PROJECT, "b8" * 32, "a7" * 32, OWNER),
        )
        c.execute(
            "INSERT INTO panestria.project_policy_revision(project_id,owner_id,version,trust_version,privacy_version,"
            "autonomy_version,body,sha256) VALUES (%s,%s,1,1,1,1,'{}',%s)",
            (PROJECT, OWNER, "d0" * 32),
        )
        c.execute(
            "INSERT INTO panestria.local_project_setup(project_id,owner_id,schema_version,intent,policy_version,"
            "policy_sha256) VALUES (%s,%s,1,'OFFLINE_ASK',1,%s)",
            (PROJECT, OWNER, "d0" * 32),
        )
        profile, ciphertext = str(uuid4()), bytes(range(32))
        c.execute("INSERT INTO panestria.profile(id,owner_id,project_id) VALUES (%s,%s,%s)", (profile, OWNER, PROJECT))
        c.execute(
            "INSERT INTO panestria.profile_revision(id,profile_id,owner_id,project_id,version,key_id,schema_version,"
            "algorithm,privacy_label,nonce,ciphertext,ciphertext_sha256,consented_by,consent_ref)"
            " VALUES (%s,%s,%s,%s,1,%s,1,'A256GCM','RESTRICTED',%s,%s,%s,%s,%s)",
            (
                str(uuid4()),
                profile,
                OWNER,
                PROJECT,
                str(uuid4()),
                bytes(12),
                ciphertext,
                hashlib.sha256(ciphertext).hexdigest(),
                OWNER,
                str(uuid4()),
            ),
        )


def test_upgrade_from_0042_keeps_side_rows_and_drops_only_their_defaults(r1_database: str) -> None:
    def check(db: MigrationDatabase) -> None:
        with db.connect() as c:
            defaults = {
                table: default
                for table, _, default in c.execute(_SEQ_DEFAULTS, ([*EVENT_SEQ_TABLES, *EVENTLESS_TABLES],))
            }
            counts = {
                table: c.execute(f"SELECT count(*) FROM panestria.{table}").fetchone()
                for table in (*EVENT_SEQ_TABLES, *EVENTLESS_TABLES)
            }
            highest = max(
                c.execute(f"SELECT max(seq) FROM panestria.{table}").fetchall()[0][0]
                for table in (*EVENT_SEQ_TABLES, *EVENTLESS_TABLES, "task_event")
            )
            [(goal, task)] = c.execute("SELECT goal_id::text, task_id::text FROM panestria.research_request").fetchall()
            artifact, sha = str(uuid4()), "e7" * 32
            c.execute(
                "INSERT INTO panestria.artifact(id,task_id,kind,store_key,sha256,privacy_class,size_bytes)"
                " VALUES (%s,%s,'research.question',%s,%s,'PUBLIC',64)",
                (artifact, task, sha, sha),
            )
            c.commit()
            # Product writes continue on the upgraded database, past every older seq.
            scope = ResearchScope(owner_id=OWNER, project_id=PROJECT, goal_id=goal, task_id=task)
            question = ResearchArtifactRef(
                artifact_id=artifact, task_id=task, sha256=sha, size_bytes=64, privacy_label="PUBLIC"
            )
            record = ResearchRequestRecord(
                request_id=str(uuid4()), scope=scope, question=question, limits=ResearchLimits()
            )
            receipt = ResearchRequestService().prepare(UnitOfWork(c), Actor(OWNER, PROJECT), record)
            c.commit()
            stored = c.execute(
                "SELECT r.seq, e.seq FROM panestria.research_request r JOIN panestria.task_event e"
                " ON e.kind='research.request.prepared' AND e.payload->>'request_id'=r.id::text WHERE r.id=%s",
                (record.request_id,),
            ).fetchone()
        assert all(defaults[table] is None for table in EVENT_SEQ_TABLES)
        assert all("panestria.task_event" in str(defaults[table]) for table in EVENTLESS_TABLES)
        assert set(counts.values()) == {(1,)}
        assert stored == (receipt.seq, receipt.seq) and receipt.seq > highest

    upgrade_from_previous_head(r1_database, seed=_seed_side_tables, check=check, start=BEFORE_0043)


def test_populated_downgrade_restores_the_defaults_and_changes_no_row(r1_database: str) -> None:
    # The downgrade drops no table or column, so it has nothing for refuse_populated_drop to guard.
    with disposable_database(r1_database, BEFORE_0043, label="seq_downgrade") as db:
        seed_representative_rows(db, workflow=False)
        _seed_side_tables(db)
        schema, data = db.schema_fingerprint(), db.data_snapshot()
        db.migrate("upgrade", REVISION)
        assert db.schema_fingerprint() != schema
        db.migrate("downgrade", BEFORE_0043)
        assert db.revision() == BEFORE_0043
        assert db.schema_fingerprint() == schema
        assert db.data_snapshot() == data
