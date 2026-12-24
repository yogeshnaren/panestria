"""The activity view chooses its page first. It has to give the same rows as the query that read everything."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import psycopg
import pytest

from panestria.api.db import open_database
from panestria.kernel.activity import project_activity
from panestria.kernel.goals import Actor
from panestria.kernel.uow import UnitOfWork

# The query until 2026-12-23. It worked out the details of every row, and then kept one page.
EVERYTHING_FIRST = """WITH entries AS (
          SELECT a.id,a.created_at,'ASK'::text AS source,'ASK'::text AS workflow,a.state,
            CASE WHEN a.state IN ('PREPARED','RUNNING') THEN 1 ELSE 0 END AS active,
            0::bigint AS reviews, NULL::bigint AS held,
            (a.state='UNAVAILABLE' OR (a.state IN ('PREPARED','RUNNING')
             AND a.deadline_at<=clock_timestamp())) AS attention
          FROM panestria.ask_request a WHERE a.owner_id=%s AND a.project_id=%s
          UNION ALL
          SELECT g.id,g.created_at,'GOAL'::text,
            CASE WHEN EXISTS(SELECT 1 FROM panestria.research_request r WHERE r.goal_id=g.id) THEN 'DELEGATE'
              WHEN EXISTS(SELECT 1 FROM panestria.build_plan p WHERE p.goal_id=g.id)
                OR EXISTS(SELECT 1 FROM panestria.task t WHERE t.goal_id=g.id
                          AND t.name='Owner PUBLIC native Build') THEN 'BUILD' ELSE 'KERNEL' END,
            g.status,
            (SELECT count(*) FROM panestria.task t WHERE t.goal_id=g.id
              AND t.state IN ('LEASED','RUNNING','VERIFYING')),
            (SELECT count(*) FROM panestria.task t WHERE t.goal_id=g.id AND t.state='WAITING_APPROVAL'),
            (SELECT count(*) FROM panestria.build_active_worker_claim c
             JOIN panestria.task t ON t.id=c.task_id WHERE t.goal_id=g.id),
            (g.status='FAILED' OR EXISTS(SELECT 1 FROM panestria.task t WHERE t.goal_id=g.id
              AND t.state IN ('WAITING_APPROVAL','RECONCILING','CANCELLING','FAILED','RETRY_WAIT'))
             OR EXISTS(SELECT 1 FROM panestria.build_active_worker_claim c
                JOIN panestria.task t ON t.id=c.task_id JOIN panestria.task_attempt a ON a.id=c.attempt_id
                WHERE t.goal_id=g.id AND (a.lease_expires_at<=clock_timestamp()
                OR EXISTS(SELECT 1 FROM panestria.worker_invocation i WHERE i.attempt_id=c.attempt_id
                          AND i.state='UNKNOWN'))))
          FROM panestria.goal g WHERE g.owner_id=%s AND g.project_id=%s
        ) SELECT * FROM entries WHERE (%s::timestamptz IS NULL
            OR (created_at,id,source)<(%s::timestamptz,%s::uuid,%s::text))
          ORDER BY created_at DESC,id DESC,source DESC LIMIT %s"""
NOW = datetime.now(UTC)
SHA = "ab" * 32


def insert(c: psycopg.Connection[Any], table: str, **row: object) -> None:
    names, places = ",".join(row), ",".join(["%s"] * len(row))
    c.execute(f"INSERT INTO panestria.{table}({names}) VALUES ({places})", tuple(row.values()))


def add_ask(c: psycopg.Connection[Any], chance: random.Random, actor: Actor, identity: str, at: datetime) -> None:
    state = chance.choice(("PREPARED", "RUNNING", "COMPLETED", "UNAVAILABLE", "CANCELLED"))
    insert(
        c,
        "ask_request",
        id=identity,
        owner_id=actor.owner_id,
        project_id=actor.project_id,
        request_sha256=SHA,
        context_pack_id=str(uuid4()),
        model_ref="synthetic",
        policy_ref="synthetic",
        trace_id="ab" * 16,
        state=state,
        response_sha256=SHA if state == "COMPLETED" else None,
        deadline_at=NOW + timedelta(days=chance.choice((-1, 1))),
        created_at=at,
    )


def add_goal(c: psycopg.Connection[Any], chance: random.Random, actor: Actor, identity: str, at: datetime) -> None:
    status = chance.choice(("CREATED", "ACTIVE", "COMPLETED", "FAILED", "CANCELLED"))
    scope = {"owner_id": actor.owner_id, "project_id": actor.project_id}
    insert(c, "goal", id=identity, **scope, intent="synthetic", status=status, created_at=at)
    states = ("READY", "LEASED", "RUNNING", "VERIFYING", "WAITING_APPROVAL", "RECONCILING", "COMPLETED", "COMPLETED")
    tasks = [str(uuid4()) for _ in range(chance.randrange(5))]
    for number, task in enumerate(tasks):
        name = "Owner PUBLIC native Build" if number == 0 and chance.random() < 0.3 else "node"
        contract = str(uuid4())
        insert(c, "task", id=task, goal_id=identity, contract_id=contract, name=name, state=chance.choice(states))
        if chance.random() < 0.5:
            attempt = str(uuid4())
            insert(
                c,
                "task_attempt",
                id=attempt,
                task_id=task,
                attempt_number=1,
                lease_epoch=1,
                status="RUNNING",
                adapter="synthetic",
                lease_expires_at=NOW + timedelta(days=chance.choice((-1, 1))),
            )
            insert(
                c,
                "build_worker_claim",
                attempt_id=attempt,
                plan_id=str(uuid4()),
                task_id=task,
                lease_epoch=1,
                worker_ref="synthetic",
                hardware="{}",
                hardware_sha256=SHA,
            )
            if chance.random() < 0.3:
                insert(
                    c,
                    "worker_invocation",
                    id=str(uuid4()),
                    task_id=task,
                    attempt_id=attempt,
                    invocation_key="synthetic",
                    binding="{}",
                    binding_sha256=SHA,
                    expires_at=NOW + timedelta(days=1),
                    state="UNKNOWN",
                    finished_at=NOW,
                )
    kind = chance.randrange(4)
    if kind == 0:
        insert(
            c,
            "research_request",
            id=str(uuid4()),
            schema_version=1,
            **scope,
            goal_id=identity,
            task_id=str(uuid4()),
            question_artifact_id=str(uuid4()),
            question_sha256=SHA,
            question_size_bytes=1,
            privacy_class="PUBLIC",
            max_sources=1,
            max_source_bytes=1,
            max_total_bytes=1,
            max_redirects=0,
            deadline_seconds=1,
            request_sha256=SHA,
            seq=chance.randrange(10**12),
        )
    elif kind == 1:
        plan = str(uuid4())
        insert(
            c,
            "build_plan",
            id=plan,
            **scope,
            goal_id=identity,
            contract_id=str(uuid4()),
            version=1,
            body=psycopg.types.json.Jsonb({"plan_id": plan, "goal_id": identity, **scope}),
            inventory="{}",
            validation="{}",
            consent="{}",
            proposal_sha256=SHA,
            inventory_sha256=SHA,
            effect_digest=SHA,
            expires_at=NOW,
        )


@pytest.fixture
def history(r1_migration_task: dict[str, str]) -> tuple[str, dict[str, Actor]]:
    """Two projects that share request IDs, and smaller ones. Many rows have the same time."""
    url, owner = r1_migration_task["dsn"], str(uuid4())
    actors = {name: Actor(owner, str(uuid4())) for name in ("first", "second", "only requests", "only goals", "empty")}
    chance = random.Random(19)
    with psycopg.connect(url, autocommit=True) as c:
        # The rows need no parents here, so foreign keys are not checked while loading.
        c.execute("SET session_replication_role = replica")
        for actor in actors.values():
            insert(c, "project", id=actor.project_id, owner_id=owner)
        for _ in range(60):
            at = NOW - timedelta(minutes=chance.randrange(12))
            shared = str(uuid4())
            for name in ("first", "second", "only requests"):
                add_ask(c, chance, actors[name], shared, at)
            add_goal(c, chance, actors["first"], shared if chance.random() < 0.3 else str(uuid4()), at)
            for name in ("second", "only goals"):
                add_goal(c, chance, actors[name], str(uuid4()), at)
    return url, actors


def every_page(url: str, actor: Actor, limit: int) -> list[tuple[object, ...]]:
    """All rows, page by page. Checks each page against the old query with the same cursor."""
    found: list[tuple[object, ...]] = []
    cursor, anchor = None, (None, None, None)
    while True:
        with open_database(url) as c:
            c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            view = project_activity(UnitOfWork(c), actor, before=cursor, limit=limit)
            scope = (actor.owner_id, actor.project_id)
            old = c.execute(EVERYTHING_FIRST, (*scope, *scope, anchor[0], *anchor, limit + 1)).fetchall()
        rows = [
            (
                e.id,
                e.created_at,
                e.source,
                e.workflow,
                e.canonical_state,
                e.active_tasks,
                e.waiting_reviews,
                e.held_build_claims,
                e.needs_attention,
            )
            for e in view.entries
        ]
        # Only a Build shows its held claims.
        assert rows == [(*r[:7], r[7] if r[3] == "BUILD" else None, r[8]) for r in old[:limit]]
        assert (view.next_cursor is None) == (len(old) <= limit)
        found += rows
        if view.next_cursor is None:
            return found
        cursor, anchor = view.next_cursor, (rows[-1][1], str(rows[-1][0]), rows[-1][2])


@pytest.mark.parametrize("limit", (1, 7, 16, 32))
def test_every_page_equals_the_query_that_read_everything(history: tuple[str, dict[str, Actor]], limit: int) -> None:
    url, actors = history
    rows = every_page(url, actors["first"], limit)
    assert len(rows) == len({(row[2], row[0]) for row in rows}) == 120
    # The data has every kind of row, or the comparison would prove little.
    assert {row[3] for row in rows} == {"ASK", "DELEGATE", "BUILD", "KERNEL"}
    assert {bool(row[7]) for row in rows if row[3] == "BUILD"} == {True, False}
    assert {row[8] for row in rows} == {True, False} and any(row[5] for row in rows) and any(row[6] for row in rows)
    assert len({row[0] for row in rows}) < 120, "No goal has the ID of a request"
    assert len(every_page(url, actors["second"], limit)) == 120
    # With one kind of row only, nothing of the other kind hides that a page stops too early.
    assert len(every_page(url, actors["only requests"], limit)) == 60
    assert len(every_page(url, actors["only goals"], limit)) == 60
    assert every_page(url, actors["empty"], limit) == []


def test_requests_run_without_jit(r1_migration_task: dict[str, str]) -> None:
    with open_database(r1_migration_task["dsn"]) as c:
        assert c.execute("SHOW jit").fetchone() == ("off",)
