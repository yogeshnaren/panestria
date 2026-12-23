"""Real PostgreSQL request integrity; no fetch/source/citation authority."""

import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from test_memory_restore import _fixture_container

from event_lock_support import Running, run_behind_row_lock
from panestria.contracts.research import ResearchArtifactRef, ResearchLimits, ResearchRequestRecord, ResearchScope
from panestria.kernel.errors import KernelDenied
from panestria.kernel.goals import Actor
from panestria.kernel.research_requests import ResearchRequestService
from panestria.kernel.uow import UnitOfWork
from schema_support import current_schema_revision

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def research(r1_task):
    # New database inside our disposable R1 fixture, not the shared audit history.
    name = "panestria_research_" + uuid4().hex
    dsn = r1_task["dsn"].rsplit("/", 1)[0] + "/" + name
    with psycopg.connect(r1_task["dsn"], autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            migration = subprocess.run(
                [str(ROOT / ".venv/bin/alembic"), "-c", "migrations/alembic.ini", "upgrade", "head"],
                cwd=ROOT,
                env={**os.environ, "PANESTRIA_DATABASE_URL": dsn},
                capture_output=True,
                timeout=30,
            )
            assert migration.returncode == 0, "isolated research migration failed"
            with psycopg.connect(dsn) as c:
                c.execute(
                    "INSERT INTO panestria.principal(id,display_name) VALUES (%s,'synthetic research')",
                    (r1_task["owner"],),
                )
                c.execute(
                    "INSERT INTO panestria.project(id,owner_id) VALUES (%s,%s)", (r1_task["project"], r1_task["owner"])
                )
                c.execute(
                    "INSERT INTO panestria.goal(id,owner_id,project_id,intent,status) "
                    "VALUES (%s,%s,%s,'test','ACTIVE')",
                    (r1_task["goal"], r1_task["owner"], r1_task["project"]),
                )
                c.execute(
                    "INSERT INTO panestria.goal_contract(id,goal_id,version,body,sha256) "
                    "VALUES (%s,%s,1,'{}',repeat('ab',32))",
                    (r1_task["contract"], r1_task["goal"]),
                )
                c.execute(
                    "INSERT INTO panestria.task(id,goal_id,contract_id,name,state) "
                    "VALUES (%s,%s,%s,'research','READY')",
                    (r1_task["task"], r1_task["goal"], r1_task["contract"]),
                )
                artifact = str(uuid4())
                c.execute(
                    "INSERT INTO panestria.artifact(id,task_id,kind,store_key,sha256,privacy_class,size_bytes) "
                    "VALUES (%s,%s,'question','synthetic-not-actual-blob',%s,'INTERNAL',4)",
                    (artifact, r1_task["task"], "ab" * 32),
                )
            scope = ResearchScope(**{key + "_id": r1_task[key] for key in ("owner", "project", "goal", "task")})
            request = ResearchRequestRecord(
                request_id=str(uuid4()),
                scope=scope,
                question=ResearchArtifactRef(
                    artifact_id=artifact,
                    task_id=scope.task_id,
                    sha256="ab" * 32,
                    size_bytes=4,
                    privacy_label="INTERNAL",
                ),
                limits=ResearchLimits(),
            )
            yield dsn, Actor(scope.owner_id, scope.project_id), request
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def test_request_commits_one_immutable_receipt_and_event_and_retries(research):
    dsn, actor, request = research
    with psycopg.connect(dsn) as c:
        receipt = ResearchRequestService().prepare(UnitOfWork(c), actor, request)
    with psycopg.connect(dsn) as c:
        repeated = ResearchRequestService().prepare(UnitOfWork(c), actor, request)
        assert repeated.replayed and repeated.seq == receipt.seq and repeated.request_sha256 == receipt.request_sha256
        events = c.execute(
            "SELECT seq,payload FROM panestria.task_event WHERE kind='research.request.prepared'"
        ).fetchall()
        assert len(events) == 1 and events[0][0] == receipt.seq
        assert events[0][1] == {"request_id": request.request_id, "request_sha256": receipt.request_sha256}
        assert c.execute("SELECT count(*) FROM panestria.research_request").fetchone() == (1,)
        assert c.execute("SELECT count(*) FROM panestria.worker_invocation").fetchone() == (0,)
        for statement in (
            "UPDATE panestria.research_request SET max_sources=2",
            "DELETE FROM panestria.research_request",
            "UPDATE panestria.artifact SET sha256=repeat('cd',32)",
            "DELETE FROM panestria.artifact",
        ):
            with pytest.raises(psycopg.Error), c.transaction():
                c.execute(statement)


def test_request_and_event_rollback_together(research):
    dsn, actor, request = research
    with pytest.raises(RuntimeError, match="synthetic failure"), psycopg.connect(dsn) as c:
        ResearchRequestService().prepare(UnitOfWork(c), actor, request)
        raise RuntimeError("synthetic failure")
    with psycopg.connect(dsn) as c:
        assert c.execute("SELECT count(*) FROM panestria.research_request").fetchone() == (0,)
        assert c.execute("SELECT count(*) FROM panestria.task_event").fetchone() == (0,)


def test_autocommit_cannot_split_receipt_from_event_but_explicit_transaction_works(research):
    dsn, actor, request = research
    with psycopg.connect(dsn, autocommit=True) as c:
        with pytest.raises(KernelDenied, match="research_caller_transaction_required"):
            ResearchRequestService().prepare(UnitOfWork(c), actor, request)
        assert c.execute("SELECT count(*) FROM panestria.research_request").fetchone() == (0,)
        with pytest.raises(RuntimeError, match="synthetic failure"), c.transaction():
            ResearchRequestService().prepare(UnitOfWork(c), actor, request)
            raise RuntimeError("synthetic failure")
        assert c.execute("SELECT count(*) FROM panestria.task_event").fetchone() == (0,)
        with c.transaction():
            assert not ResearchRequestService().prepare(UnitOfWork(c), actor, request).replayed
        assert c.execute("SELECT count(*) FROM panestria.research_request").fetchone() == (1,)
        assert c.execute("SELECT count(*) FROM panestria.task_event").fetchone() == (1,)


@pytest.mark.parametrize(
    "change", [{"sha256": "cd" * 32}, {"size_bytes": 5}, {"artifact_id": str(uuid4())}, {"privacy_label": "PUBLIC"}]
)
def test_question_metadata_cannot_be_forged(research, change):
    dsn, actor, request = research
    question = request.question.model_copy(update=change)
    with pytest.raises(KernelDenied, match="research_artifact_or_scope_mismatch"), psycopg.connect(dsn) as c:
        ResearchRequestService().prepare(UnitOfWork(c), actor, request.model_copy(update={"question": question}))


def test_owner_and_task_scope_deny_and_changed_retry_conflicts(research):
    dsn, actor, request = research
    with psycopg.connect(dsn) as c:
        with pytest.raises(KernelDenied, match="not_found"), c.transaction():
            ResearchRequestService().prepare(UnitOfWork(c), Actor(str(uuid4()), actor.project_id), request)
        with pytest.raises(KernelDenied, match="not_found"), c.transaction():
            wrong = request.scope.model_copy(update={"goal_id": str(uuid4())})
            ResearchRequestService().prepare(UnitOfWork(c), actor, request.model_copy(update={"scope": wrong}))
        ResearchRequestService().prepare(UnitOfWork(c), actor, request)
        with pytest.raises(KernelDenied, match="research_request_conflict"), c.transaction():
            ResearchRequestService().prepare(
                UnitOfWork(c), actor, request.model_copy(update={"limits": ResearchLimits(max_sources=2)})
            )
        with pytest.raises(KernelDenied, match="invalid_research_request"), c.transaction():
            ResearchRequestService().prepare(UnitOfWork(c), actor, request.model_copy(update={"schema_version": True}))


def test_concurrent_retry_returns_one_receipt_and_one_event(research):
    dsn, actor, request = research
    barrier = Barrier(2)

    def prepare(_):
        barrier.wait(timeout=10)
        with psycopg.connect(dsn) as c:
            return ResearchRequestService().prepare(UnitOfWork(c), actor, request)

    with ThreadPoolExecutor(max_workers=2) as pool:
        for _ in range(24):
            request = request.model_copy(update={"request_id": str(uuid4())})
            receipts = list(pool.map(prepare, range(2)))
            assert sorted(r.replayed for r in receipts) == [False, True]
            assert len({r.seq for r in receipts}) == 1
    with psycopg.connect(dsn) as c:
        assert c.execute("SELECT count(*) FROM panestria.task_event").fetchone() == (24,)
        assert c.execute("SELECT count(*) FROM panestria.research_request").fetchone() == (24,)


def test_request_row_stores_the_seq_of_its_prepared_event(research):
    # RP 1.7 (ARCH-P2-5): the side row's seq is its event's seq, allocated under the ADR 0002 lock.
    dsn, actor, request = research
    with psycopg.connect(dsn) as c:
        receipt = ResearchRequestService().prepare(UnitOfWork(c), actor, request)
    with psycopg.connect(dsn) as c:
        stored = c.execute("SELECT seq FROM panestria.research_request WHERE id=%s", (request.request_id,)).fetchone()
        event = c.execute(
            "SELECT seq FROM panestria.task_event WHERE kind='research.request.prepared' AND payload->>'request_id'=%s",
            (request.request_id,),
        ).fetchone()
    assert stored == event == (receipt.seq,)


# A bigint key below 2**31 shows as (classid 0, objid key, objsubid 1) in pg_locks; the two-integer
# ADR 0002 event lock shows as (106971, 1, 2). The fixture database is disposable.
PAUSE_LOCK = 1_700_007
LOCK_WAITERS = (
    "SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND NOT granted"
    " AND classid=%s AND objid=%s AND objsubid=%s"
)


def _waiting(connection, key):
    return connection.execute(LOCK_WAITERS, key).fetchone() != (0,)


def _wait_until(done, *, timeout=15.0):
    deadline = time.monotonic() + timeout
    while not done():
        assert time.monotonic() < deadline, "timed out waiting for the racing transaction"
        time.sleep(0.02)


def test_side_rows_become_visible_in_seq_order_when_commits_race(research):
    """A reader tailing research_request by seq never sees a lower seq become visible after a higher one.

    The first transaction starts first and pauses inside its research_request INSERT, after its seq is
    fixed and before it commits. The second transaction then tries to finish and commit before it. The
    reader keeps a cursor, as an event-replay consumer does, and must still see every row.
    """
    dsn, actor, request = research
    later = request.model_copy(update={"request_id": str(uuid4())})
    with psycopg.connect(dsn, autocommit=True) as control:
        # Test-only hook in this disposable database: a session that sets panestria_test.pause waits
        # inside the INSERT, after the column values (seq included) are fixed, until control releases it.
        control.execute(
            sql.SQL(
                "CREATE FUNCTION panestria.test_pause_side_insert() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN"
                " IF current_setting('panestria_test.pause', true) = 'on' THEN"
                " PERFORM pg_advisory_xact_lock_shared({}); END IF; RETURN NEW; END $$"
            ).format(sql.Literal(PAUSE_LOCK))
        )
        control.execute(
            "CREATE TRIGGER test_pause_side_insert BEFORE INSERT ON panestria.research_request"
            " FOR EACH ROW EXECUTE FUNCTION panestria.test_pause_side_insert()"
        )
        control.execute("SELECT pg_advisory_lock(%s)", (PAUSE_LOCK,))

        def prepare(record, pause):
            with psycopg.connect(dsn) as c:
                if pause:
                    c.execute("SET panestria_test.pause = 'on'")
                return ResearchRequestService().prepare(UnitOfWork(c), actor, record)

        seen, cursor = [], 0

        def tail():
            nonlocal cursor
            rows = control.execute(
                "SELECT seq FROM panestria.research_request WHERE seq > %s ORDER BY seq", (cursor,)
            ).fetchall()
            seen.extend(row[0] for row in rows)
            cursor = max([cursor, *seen])

        with ThreadPoolExecutor(max_workers=2) as pool:
            try:
                started_first = pool.submit(prepare, request, True)
                _wait_until(lambda: _waiting(control, (0, PAUSE_LOCK, 1)))
                started_second = pool.submit(prepare, later, False)
                # The second either commits first or waits for the global event lock.
                _wait_until(lambda: started_second.done() or _waiting(control, (106971, 1, 2)))
                tail()
            finally:
                control.execute("SELECT pg_advisory_unlock(%s)", (PAUSE_LOCK,))
            receipts = [started_first.result(timeout=15), started_second.result(timeout=15)]
        tail()
        committed = [row[0] for row in control.execute("SELECT seq FROM panestria.research_request ORDER BY seq")]
        events = dict(
            control.execute(
                "SELECT payload->>'request_id',seq FROM panestria.task_event WHERE kind='research.request.prepared'"
            ).fetchall()
        )
    assert seen == committed, "a lower seq became visible after the reader passed it"
    assert sorted(r.seq for r in receipts) == committed
    assert events == {request.request_id: receipts[0].seq, later.request_id: receipts[1].seq}


HOLD = {
    "goal": "SELECT 1 FROM panestria.goal WHERE id=%s FOR UPDATE",
    "task": "SELECT 1 FROM panestria.task WHERE id=%s FOR UPDATE",
}


@pytest.mark.parametrize("row", sorted(HOLD))
def test_prepare_waits_for_a_held_goal_or_task_before_it_takes_the_event_lock(research, row):
    # ADR 0002 note: the request row references the goal and the task, so prepare locks both before the
    # event lock. Waiting for them under that lock would hold up every other event writer meanwhile.
    dsn, actor, request = research
    held = run_behind_row_lock(
        dsn,
        HOLD[row],
        (getattr(request.scope, row + "_id"),),
        lambda c: ResearchRequestService().prepare(UnitOfWork(c), actor, request),
    )
    assert held.waited and not held.held_event_lock
    assert held.result.replayed is False


def test_prepare_locks_the_goal_before_the_task_as_other_commands_do(research):
    # Other commands lock the goal, then the task. Had prepare locked the task first, it would hold the
    # task while it waits for the goal, and such a command would then wait for the task: a deadlock.
    dsn, actor, request = research
    scope = request.scope
    with psycopg.connect(dsn, autocommit=True) as watch, psycopg.connect(dsn) as other:
        other.execute(HOLD["goal"], (scope.goal_id,))
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = Running(pool, dsn, lambda c: ResearchRequestService().prepare(UnitOfWork(c), actor, request))
            try:
                assert running.blocked(watch)
                other.execute(HOLD["task"], (scope.task_id,))
            finally:
                other.rollback()
            assert running.future.result(timeout=30).replayed is False


def test_database_enforces_limits_without_service_and_guard_preserves_receipt(research):
    dsn, actor, request = research
    with psycopg.connect(dsn) as c:
        ResearchRequestService().prepare(UnitOfWork(c), actor, request)
        for column, value in (
            ("max_sources", 0),
            ("max_source_bytes", 2097153),
            ("max_total_bytes", 1),
            ("max_redirects", 6),
            ("deadline_seconds", "NaN"),
        ):
            # Immutable row update denies independently too; insert a distinct row
            # via JSON reconstruction to exercise column constraints themselves.
            row = c.execute("SELECT to_jsonb(r) FROM panestria.research_request r").fetchone()[0]
            row.update(id=str(uuid4()), seq=100000)
            row[column] = value
            with pytest.raises(psycopg.errors.CheckViolation), c.transaction():
                c.execute(
                    "INSERT INTO panestria.research_request SELECT "
                    "(jsonb_populate_record(NULL::panestria.research_request,%s::jsonb)).*",
                    (json.dumps(row, default=str),),
                )
    before = subprocess.run(
        [str(ROOT / ".venv/bin/alembic"), "-c", "migrations/alembic.ini", "downgrade", "0022_local_setup"],
        cwd=ROOT,
        env={**os.environ, "PANESTRIA_DATABASE_URL": dsn},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert before.returncode != 0 and "research request audit exists" in before.stderr
    with psycopg.connect(dsn) as c:
        assert c.execute("SELECT version_num FROM alembic_version").fetchone() == (current_schema_revision(),)
        assert ResearchRequestService().prepare(UnitOfWork(c), actor, request).replayed


def test_sql_foreign_scope_cannot_bypass_kernel(research):
    dsn, actor, request = research
    with psycopg.connect(dsn) as c:
        ResearchRequestService().prepare(UnitOfWork(c), actor, request)
        for column in ("owner_id", "project_id", "goal_id", "task_id"):
            row = c.execute("SELECT to_jsonb(r) FROM panestria.research_request r").fetchone()[0]
            row.update(id=str(uuid4()), seq=100000)
            row[column] = str(uuid4())
            with pytest.raises(psycopg.errors.ForeignKeyViolation), c.transaction():
                c.execute(
                    "INSERT INTO panestria.research_request SELECT "
                    "(jsonb_populate_record(NULL::panestria.research_request,%s::jsonb)).*",
                    (json.dumps(row, default=str),),
                )


def test_actual_dump_restore_preserves_receipts_events_and_global_sequence(research):
    dsn, actor, request = research
    with psycopg.connect(dsn) as c:
        receipt = ResearchRequestService().prepare(UnitOfWork(c), actor, request)
    container = _fixture_container()
    source_name = dsn.rsplit("/", 1)[1]
    backup = subprocess.run(
        ["docker", "exec", container, "pg_dump", "-U", "panestria_synthetic", "-d", source_name, "-Fc"],
        capture_output=True,
        check=True,
        timeout=30,
    )
    name = "panestria_research_restore_" + uuid4().hex
    restored_dsn = dsn.rsplit("/", 1)[0] + "/" + name
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            restored = subprocess.run(
                ["docker", "exec", "-i", container, "pg_restore", "-U", "panestria_synthetic", "-d", name],
                input=backup.stdout,
                capture_output=True,
                timeout=30,
            )
            assert restored.returncode == 0, "research restore failed"
            with psycopg.connect(restored_dsn) as c:
                retry = ResearchRequestService().prepare(UnitOfWork(c), actor, request)
                assert retry.replayed and retry.seq == receipt.seq
                assert c.execute("SELECT count(*) FROM panestria.task_event").fetchone() == (1,)
                next_request = request.model_copy(update={"request_id": str(uuid4())})
                following = ResearchRequestService().prepare(UnitOfWork(c), actor, next_request)
                assert following.seq > receipt.seq and not following.replayed
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def test_upgrade_preserves_existing_artifact_and_empty_downgrade_reapplies(research):
    dsn, _, _ = research
    with psycopg.connect(dsn) as c:
        before = c.execute("SELECT to_jsonb(a) FROM panestria.artifact a").fetchall()
    for direction, revision in (("downgrade", "0022_local_setup"), ("upgrade", "head")):
        result = subprocess.run(
            [str(ROOT / ".venv/bin/alembic"), "-c", "migrations/alembic.ini", direction, revision],
            cwd=ROOT,
            env={**os.environ, "PANESTRIA_DATABASE_URL": dsn},
            capture_output=True,
            timeout=30,
        )
        assert result.returncode == 0, "empty research migration failed"
        with psycopg.connect(dsn) as c:
            assert c.execute("SELECT to_jsonb(a) FROM panestria.artifact a").fetchall() == before
