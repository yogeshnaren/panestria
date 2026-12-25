"""What was open when a backup was made ends in the restored database, and the work can go on from there.

``test_backup_restore.py`` proves the dump and the files. Here the rows are settled where they are, once per state.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import psycopg
import pytest
from build_support import BuildFixture, _git, _publish
from build_support import build as build
from test_aos_027a import _approve, _target

from panestria.execution.outbox import EffectExecutor
from panestria.kernel.approvals import ApprovalService
from panestria.kernel.effects import SideEffectService
from panestria.kernel.errors import KernelDenied
from panestria.kernel.leases import LeaseService
from panestria.kernel.policy import PolicyService
from panestria.kernel.repositories.tasks import append_event
from panestria.kernel.restored import settle
from panestria.kernel.uow import UnitOfWork


@pytest.fixture
def r1_task(r1_migration_task: dict[str, str]) -> dict[str, str]:
    """A database of its own, because ``settle`` ends the work of every owner."""
    return r1_migration_task


def settled(build: BuildFixture) -> dict[str, int]:
    """Only what it ended. A second time there is nothing left to end."""
    with psycopg.connect(build.task["dsn"]) as c:
        first = settle(UnitOfWork(c))
        again = settle(UnitOfWork(c))
    assert not any(count for name, count in again.items() if name != "background_still_queued")
    return {name: count for name, count in first.items() if count}


def one(build: BuildFixture, query: str) -> Any:
    with psycopg.connect(build.task["dsn"]) as c:
        row = c.execute(query, (build.task["task"],)).fetchone()
    assert row is not None
    return row[0] if len(row) == 1 else row


STATE = "SELECT state FROM panestria.task WHERE id=%s"
APPROVAL = "SELECT state FROM panestria.approval_request WHERE task_id=%s"
LAST_EVENT = "SELECT kind,payload->>'cause' FROM panestria.task_event WHERE task_id=%s ORDER BY seq DESC LIMIT 1"


@pytest.mark.parametrize("claimed", [False, True])
def test_a_prepared_change_is_never_dispatched_and_can_be_reconciled(build: BuildFixture, claimed: bool) -> None:
    effect = _approve(build, _publish(build))
    executor = EffectExecutor(lambda: psycopg.connect(build.task["dsn"]), _target(build))
    claim = None
    if claimed:
        with psycopg.connect(build.task["dsn"]) as c:
            claim = SideEffectService().claim(UnitOfWork(c), build.actor, effect)
    assert settled(build) == {"effects_to_reconcile": 1}
    assert one(build, STATE) == "RECONCILING"
    with pytest.raises(KernelDenied, match="^effect_not_dispatchable$"):
        executor.dispatch(build.actor, effect)
    if claim is not None:  # Its program may still run. What it reports belongs to the other database.
        with psycopg.connect(build.task["dsn"]) as c, pytest.raises(KernelDenied, match="^stale_dispatch$"):
            SideEffectService().finish(UnitOfWork(c), build.actor, claim, "receipt")
    assert _git(build.bare, "rev-parse", "refs/heads/main") == build.base
    # Whether it has happened is asked, not assumed.
    assert executor.reconcile(build.actor, effect).state == "RECONCILING"


def test_a_running_attempt_ends_and_its_worker_is_refused(build: BuildFixture) -> None:
    assert one(build, STATE) == "RUNNING"
    assert settled(build) == {"attempts_ended": 1}
    assert one(build, "SELECT status,error_code FROM panestria.task_attempt WHERE task_id=%s") == (
        "LOST",
        "restored_from_backup",
    )
    assert one(build, STATE) == "RETRY_WAIT"
    assert one(build, LAST_EVENT) == ("lease.released", "restored_from_backup")
    with pytest.raises(KernelDenied):
        _publish(build)
    with psycopg.connect(build.task["dsn"]) as c:
        with pytest.raises(KernelDenied, match="^stale_lease$"):
            LeaseService().heartbeat(UnitOfWork(c), build.actor, build.attempt, 1)
        version = c.execute("SELECT row_version FROM panestria.task WHERE id=%s", (build.task["task"],)).fetchone()
        assert version is not None
        again = LeaseService().acquire(UnitOfWork(c), build.actor, build.task["task"], "synthetic", version[0])
        assert again.attempt_number == 2


@pytest.mark.parametrize("approved", [False, True])
def test_an_open_approval_ends_and_can_be_asked_again(build: BuildFixture, approved: bool) -> None:
    digest = _publish(build)
    with psycopg.connect(build.task["dsn"]) as c:
        uow = UnitOfWork(c)
        view = build.service.request_merge(uow, build.actor, build.task["task"], digest, "refs/heads/main")
        c.commit()
        decision = (view.approval_id, view.effect_digest, view.expected_version, "approve", str(uuid4()))
        if approved:
            ApprovalService().decide(uow, build.actor, *decision)
    assert settled(build) == {"approvals_closed": 1}
    assert one(build, APPROVAL) == ("REVOKED" if approved else "EXPIRED")
    assert one(build, LAST_EVENT) == (
        "approval.closed" if approved else "approval.expired",
        "restored_from_backup",
    )
    with psycopg.connect(build.task["dsn"]) as c, pytest.raises(KernelDenied):
        ApprovalService().decide(UnitOfWork(c), build.actor, *decision[:-1], str(uuid4()))
    effect = _approve(build, digest)
    EffectExecutor(lambda: psycopg.connect(build.task["dsn"]), _target(build)).dispatch(build.actor, effect)
    assert _git(build.bare, "rev-parse", "refs/heads/main") == build.candidate


def test_an_approval_without_a_policy_is_counted(build: BuildFixture) -> None:
    """The database cannot record its revocation, so the owner is told."""
    with psycopg.connect(build.task["dsn"]) as c:
        ids = {"owner": str(uuid4()), "project": str(uuid4()), "goal": str(uuid4())}
        c.execute("INSERT INTO panestria.principal(id,display_name) VALUES (%(owner)s,'synthetic')", ids)
        c.execute("INSERT INTO panestria.project(id,owner_id) VALUES (%(project)s,%(owner)s)", ids)
        c.execute(
            "INSERT INTO panestria.goal(id,owner_id,project_id,intent,status)"
            " VALUES (%(goal)s,%(owner)s,%(project)s,'synthetic','ACTIVE')",
            ids,
        )
        for state, expiry in (("APPROVED", "1 hour"), ("APPROVED", "-1 hour"), ("DENIED", "1 hour")):
            c.execute(
                "INSERT INTO panestria.approval_request(id,goal_id,owner_id,project_id,minimum_actor_id,action_kind,"
                "effect_digest,policy_version,state,expires_at,decided_at,decided_by,preview) VALUES "
                "(gen_random_uuid(),%(goal)s,%(owner)s,%(project)s,%(owner)s,'merge',repeat('ab',32),'none',"
                "%(state)s,now()+%(expiry)s::interval,now(),%(owner)s,'{}')",
                {**ids, "state": state, "expiry": expiry},
            )
        ended = settle(UnitOfWork(c))
        c.rollback()
    assert (ended["approvals_still_valid"], ended["approvals_closed"]) == (1, 0)


def test_an_approved_policy_is_not_applied_after_a_restore(build: BuildFixture) -> None:
    policies = PolicyService(build.certificates)
    autonomy = build.policy.autonomy.model_copy(
        update={"version": 2, "actions": {**build.policy.autonomy.actions, "edit": "act-and-report"}}
    )
    proposed = build.policy.model_copy(update={"version": 2, "autonomy": autonomy})
    with psycopg.connect(build.task["dsn"]) as c:
        uow = UnitOfWork(c)
        review = policies.propose(uow, build.actor, build.task["task"], proposed)
        policies.decide(uow, build.actor, review.review_id, review.effect_digest, "approve")
    assert settled(build) == {"attempts_ended": 1, "reviews_denied": 1}
    with psycopg.connect(build.task["dsn"]) as c, pytest.raises(KernelDenied, match="^review_mismatch$"):
        policies.apply(UnitOfWork(c), build.actor, review.review_id, review.effect_digest)


def test_background_work_stays_in_its_queue_and_is_counted(build: BuildFixture) -> None:
    with psycopg.connect(build.task["dsn"]) as c:
        for item, kinds in (("one", ["queued"]), ("two", ["queued", "withdrawn"])):
            for kind in kinds:
                body = {"binding": {"request": {"item_id": item}}} if kind == "queued" else {"item_id": item}
                append_event(
                    UnitOfWork(c),
                    goal_id=build.task["goal"],
                    task_id=None,
                    kind=f"background.{kind}",
                    actor=build.actor.owner_id,
                    payload=body,
                )
    assert settled(build) == {"attempts_ended": 1, "background_still_queued": 1}
