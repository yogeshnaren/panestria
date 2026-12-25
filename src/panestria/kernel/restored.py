"""End what was open when a backup was made, before anybody works with the restored database.

The original database went on after its backup. An open approval may have been used since, a change may have been
dispatched, a browser may have been signed out. The restored database knows nothing of that, so nothing that was open
continues by itself. Each thing ends as it does after a crash or when its time is over, and the usual commands go on
from there.

Not ended here, because no command continues them without a new decision of the owner: the queue of background work,
approved memory reviews and connection reviews (these are valid for at most 15 minutes), and a plan that waits for the
owner after a conflict. The places that workers of a plan hold are only counted: a restore cannot prove that these
workers have stopped, and only such a proof frees a place (``plan_lifecycle.py``, ``plan_returns.py``).
"""

from __future__ import annotations

from panestria.kernel.ask import AskService
from panestria.kernel.effects import SideEffectService
from panestria.kernel.goals import Actor
from panestria.kernel.repositories.approvals import mark_expired
from panestria.kernel.repositories.tasks import append_event
from panestria.kernel.uow import UnitOfWork

CAUSE = "restored_from_backup"


def settle(uow: UnitOfWork) -> dict[str, int]:
    """End it for every owner and project, before anybody else can use the database. Returns how many of each."""
    # First the attempts: a held effect takes its task out of the states in which an attempt runs.
    attempts = _attempts(uow)
    return {
        "effects_to_reconcile": _effects(uow),
        "attempts_ended": attempts,
        **_held_places(uow),
        "approvals_closed": _approvals(uow),
        "approvals_still_valid": _approvals_that_cannot_be_revoked(uow),
        "reviews_denied": _reviews(uow),
        "questions_ended": _questions(uow),
        "sessions_ended": uow.execute(
            "UPDATE panestria.browser_session SET revoked_at=clock_timestamp() WHERE revoked_at IS NULL"
        ).rowcount,
        "pairing_codes_ended": uow.execute(
            "UPDATE panestria.pairing_challenge SET used_at=clock_timestamp() WHERE used_at IS NULL"
        ).rowcount,
        "background_still_queued": _background(uow),
    }


def _effects(uow: UnitOfWork) -> int:
    """Nobody knows whether they have happened since. Without an outbox row an effect is never dispatched."""
    rows = uow.execute(
        "SELECT e.id::text,g.owner_id::text,g.project_id::text FROM panestria.side_effect e"
        " JOIN panestria.effect_outbox o ON o.effect_id=e.id JOIN panestria.task t ON t.id=e.task_id"
        " JOIN panestria.goal g ON g.id=t.goal_id WHERE e.state IN ('PREPARED','EXECUTING') ORDER BY e.id"
    ).fetchall()
    for effect_id, owner_id, project_id in rows:
        SideEffectService().hold(uow, Actor(owner_id, project_id), effect_id)
    return len(rows)


def _attempts(uow: UnitOfWork) -> int:
    """Their workers belong to the original database. The new epoch also refuses a worker that still runs.

    In any other state of the task nothing runs, also if its attempt never ended: after a conflict between the workers
    of a plan, the owner releases that attempt and revises the plan. If it ended here, both would be refused for good.
    """
    rows = uow.execute(
        "UPDATE panestria.task_attempt a SET status='LOST',finished_at=clock_timestamp(),error_code=%s"
        " FROM panestria.task t JOIN panestria.goal g ON g.id=t.goal_id"
        " WHERE t.id=a.task_id AND a.status IN ('PENDING','RUNNING') AND t.state IN ('LEASED','RUNNING','VERIFYING')"
        " RETURNING a.id::text,a.lease_epoch,t.id::text,g.id::text,g.owner_id::text",
        (CAUSE,),
    ).fetchall()
    for attempt_id, epoch, task_id, goal_id, owner_id in sorted(rows):
        uow.execute(
            "UPDATE panestria.task SET lease_epoch=lease_epoch+1,row_version=row_version+1,state='RETRY_WAIT',"
            "updated_at=clock_timestamp() WHERE id=%s",
            (task_id,),
        )
        append_event(
            uow,
            goal_id=goal_id,
            task_id=task_id,
            kind="lease.released",
            actor=owner_id,
            payload={
                "attempt_id": attempt_id,
                "epoch": epoch,
                "external_cancellation_confirmed": False,
                "cause": CAUSE,
            },
        )
    return len(rows)


def _held_places(uow: UnitOfWork) -> dict[str, int]:
    """``places_lost``: no command can free them, because a worker was called and nobody has its confirmed end."""
    row = uow.execute(
        "SELECT count(*),count(*) FILTER (WHERE EXISTS(SELECT 1 FROM panestria.worker_invocation i"
        " WHERE i.attempt_id=c.attempt_id AND i.state<>'PREPARED' AND (i.state<>'RETURNED' OR a.status='LOST')))"
        " FROM panestria.build_active_worker_claim c JOIN panestria.task_attempt a ON a.id=c.attempt_id"
    ).fetchone()
    assert row is not None
    return {"places_held": int(row[0]), "places_lost": int(row[1])}


_OPEN_APPROVALS = (
    "FROM panestria.approval_request a JOIN panestria.project p ON p.id=a.project_id"
    " WHERE (a.state='PENDING' OR (a.state='APPROVED' AND a.expires_at>clock_timestamp()"
    " AND NOT EXISTS(SELECT 1 FROM panestria.approval_consumption c WHERE c.approval_request_id=a.id)))"
)


def _approvals(uow: UnitOfWork) -> int:
    """An unanswered one expires, a given but unused one is revoked. The work can ask for a new one."""
    rows = uow.execute(
        "SELECT a.id::text,a.goal_id::text,a.task_id::text,a.owner_id::text,a.effect_digest,a.state,p.policy_version "
        + _OPEN_APPROVALS
        + " AND (a.state='PENDING' OR p.policy_version>0) ORDER BY a.id"
    ).fetchall()
    for request_id, goal_id, task_id, owner_id, digest, state, policy_version in rows:
        payload = {"approval_id": request_id, "effect_digest": str(digest).strip(), "cause": CAUSE}
        if state == "PENDING":
            mark_expired(uow, request_id)
        else:
            uow.execute(
                "UPDATE panestria.approval_request SET state='REVOKED',revoked_at=clock_timestamp(),revoked_by=%s,"
                "revocation_policy_version=%s WHERE id=%s",
                (owner_id, policy_version, request_id),
            )
            payload["state"] = "REVOKED"
        uow.execute(
            "UPDATE panestria.task SET row_version=row_version+1,updated_at=clock_timestamp() WHERE id=%s", (task_id,)
        )
        append_event(
            uow,
            goal_id=goal_id,
            task_id=task_id,
            kind="approval.expired" if state == "PENDING" else "approval.closed",
            actor=owner_id,
            payload=payload,
        )
    return len(rows)


def _approvals_that_cannot_be_revoked(uow: UnitOfWork) -> int:
    """The database records a revocation with the version of the project's policy, and this project has none."""
    row = uow.execute(
        "SELECT count(*) " + _OPEN_APPROVALS + " AND a.state='APPROVED' AND p.policy_version=0"
    ).fetchone()
    assert row is not None
    return int(row[0])


def _reviews(uow: UnitOfWork) -> int:
    return sum(
        uow.execute(
            f"UPDATE panestria.{table} SET state='DENIED',decided_at=COALESCE(decided_at,clock_timestamp()),"
            f"decided_by=COALESCE(decided_by,owner_id) WHERE state IN {states}"
        ).rowcount
        for table, states in (("policy_review", "('PENDING','APPROVED')"), ("memory_review", "('PENDING')"))
    )


def _questions(uow: UnitOfWork) -> int:
    """The answer went to a program that is gone. An unfinished one would also keep background work waiting."""
    rows = uow.execute(
        "SELECT id::text,owner_id::text,project_id::text FROM panestria.ask_request"
        " WHERE state IN ('PREPARED','RUNNING') ORDER BY id"
    ).fetchall()
    for request_id, owner_id, project_id in rows:
        AskService().stop(uow, Actor(owner_id, project_id), request_id, cancelled=False, code=CAUSE)
    return len(rows)


def _background(uow: UnitOfWork) -> int:
    """Only a command of the owner starts these. One may have run after the backup, so the owner has to know."""
    row = uow.execute(
        "SELECT count(*) FROM panestria.task_event e WHERE e.kind='background.queued' AND NOT EXISTS("
        "SELECT 1 FROM panestria.task_event w WHERE w.goal_id=e.goal_id AND w.kind='background.withdrawn'"
        " AND w.payload->>'item_id'=e.payload->'binding'->'request'->>'item_id')"
    ).fetchone()
    assert row is not None
    return int(row[0])
