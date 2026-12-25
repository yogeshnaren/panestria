"""Record that the process of an attempt ended before its work did. Never a retry, a PASS or a new permission.

The caller has proof that no process works on these attempts any more, and that their containers are gone.
"""

from __future__ import annotations

from typing import Any

from panestria.kernel.goals import Actor
from panestria.kernel.plan_lifecycle import PlanLifecycle
from panestria.kernel.repositories.tasks import append_event, lock_task
from panestria.kernel.uow import UnitOfWork

BUILD_INTERRUPTED = "build_interrupted"


def interrupted_attempts(
    uow: UnitOfWork, actor: Actor, started: list[str], recorded: list[str], returned: list[str]
) -> list[str]:
    """Which of the attempts ``started`` here look as if they still ran, or may have a container.

    ``recorded`` ones may have a container of a check. With ``returned`` ones, only the owner goes on.
    """
    rows = uow.execute(
        "SELECT a.id::text FROM panestria.task_attempt a JOIN panestria.task t ON t.id=a.task_id "
        "JOIN panestria.goal g ON g.id=t.goal_id "
        "WHERE a.id=ANY(%s::uuid[]) AND g.owner_id=%s AND g.project_id=%s AND ("
        "(t.state IN ('RUNNING','VERIFYING') AND a.status='RUNNING' AND a.id<>ALL(%s::uuid[])) "
        # The checks have passed, but nobody asked the owner or handed the work on. After an approval, a task is
        # VERIFYING too. Or the owner had cancelled the plan by then.
        "OR ((t.state='VERIFYING' AND a.id<>ALL(%s::uuid[]) OR t.state='CANCELLING') AND a.status='SUCCEEDED' "
        "AND NOT EXISTS(SELECT 1 FROM panestria.approval_request r WHERE r.task_id=t.id)) "
        # The owner had cancelled the plan, or stopped it, and its process did not see how its workers ended.
        "OR (t.state='CANCELLING' AND a.status IN ('RUNNING','CANCELLING')) "
        "OR (t.state IN ('CANCELLED','FAILED') AND (a.id=ANY(%s::uuid[]) OR EXISTS("
        "SELECT 1 FROM panestria.worker_invocation i WHERE i.attempt_id=a.id AND i.state='CLAIMED')))) ORDER BY a.id",
        (started, actor.owner_id, actor.project_id, returned, returned, recorded),
    ).fetchall()
    return [row[0] for row in rows]


def open_attempts(uow: UnitOfWork, tasks: list[str]) -> list[str]:
    rows = uow.execute(
        "SELECT a.id::text FROM panestria.task_attempt a JOIN panestria.task t ON t.id=a.task_id "
        "WHERE t.id=ANY(%s::uuid[]) AND t.state NOT IN ('WAITING_APPROVAL','COMPLETED') ORDER BY a.id",
        (tasks,),
    ).fetchall()
    return [row[0] for row in rows]


def was_interrupted(uow: UnitOfWork, tasks: list[str]) -> bool:
    row = uow.execute(
        "SELECT 1 FROM panestria.task_attempt WHERE task_id=ANY(%s::uuid[]) AND error_code=%s LIMIT 1",
        (tasks, BUILD_INTERRUPTED),
    ).fetchone()
    return row is not None


def end_attempt(uow: UnitOfWork, actor: Actor, attempt_id: str, containers: list[dict[str, Any]]) -> None:
    row = uow.execute(
        "SELECT a.task_id::text,c.plan_id::text,c.lease_epoch,a.finished_at IS NOT NULL FROM panestria.task_attempt a "
        "LEFT JOIN panestria.build_active_worker_claim c ON c.attempt_id=a.id WHERE a.id=%s",
        (attempt_id,),
    ).fetchone()
    assert row is not None
    task_id, plan_id, epoch, finished = row
    plan = PlanLifecycle()._locked(uow, actor, plan_id) if plan_id is not None else None
    locked = lock_task(uow, actor.owner_id, actor.project_id, task_id)
    assert locked is not None
    goal_id, state, _version, _epoch = locked
    # A native worker, or a command without a container. Nobody will ever know how it ended.
    unknown = uow.execute(
        "UPDATE panestria.worker_invocation SET state='UNKNOWN',finished_at=clock_timestamp() "
        "WHERE attempt_id=%s AND state='CLAIMED' RETURNING id::text",
        (attempt_id,),
    ).fetchall()
    if finished and plan is None and state in {"FAILED", "CANCELLED"}:
        return  # Its own process has recorded how it ended. Only a container was left.
    # The lease epoch stays, so that evidence that was already published can still be read.
    ended = {"RUNNING": "FAILED", "VERIFYING": "FAILED", "CANCELLING": "CANCELLED"}.get(state, state)
    if ended != state:
        uow.execute("UPDATE panestria.task SET state=%s,row_version=row_version+1 WHERE id=%s", (ended, task_id))
    uow.execute(
        "UPDATE panestria.task_attempt SET error_code=COALESCE(error_code,%s),"
        "finished_at=COALESCE(finished_at,clock_timestamp()),"
        "status=CASE WHEN status NOT IN ('RUNNING','CANCELLING') THEN status WHEN %s THEN 'CANCELLED' ELSE 'LOST' END "
        "WHERE id=%s",
        (BUILD_INTERRUPTED, ended == "CANCELLED", attempt_id),
    )
    proof = None
    if plan is not None:
        invocations = uow.execute(
            "SELECT id::text,state FROM panestria.worker_invocation WHERE attempt_id=%s ORDER BY id", (attempt_id,)
        ).fetchall()
        # The next worker can have this place: nobody works for this attempt any more.
        proof = PlanLifecycle()._release(
            uow,
            attempt_id,
            "VERIFIED_RETURN",
            {
                "plan_id": plan_id,
                "plan_sha256": plan.proposal.sha256(),
                "task_id": task_id,
                "attempt_id": attempt_id,
                "lease_epoch": epoch,
                "reason": "VERIFIED_RETURN",
                "ended_by": BUILD_INTERRUPTED,
                "invocations": [{"invocation_id": identity, "state": status} for identity, status in invocations],
                "containers": containers,
                "task_state_before_release": state,
                "execution_authority": "NONE",
            },
        )
    append_event(
        uow,
        goal_id=goal_id,
        task_id=task_id,
        actor=actor.owner_id,
        kind="build.interrupted",
        payload={
            "attempt_id": attempt_id,
            "from": state,
            "to": ended,
            "containers": containers,
            "unknown_invocations": sorted(row[0] for row in unknown),
            "release_proof_sha256": proof,
        },
    )
