"""What was open when a backup was made ends in the restored database, and the work can go on from there.

``test_backup_restore.py`` proves the dump and the files. Here the rows are settled where they are, once per state.
"""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from build_support import BuildFixture, _git, _publish
from build_support import build as build
from plan_support import PATHS, accepted, claim
from test_aos_027a import _approve, _target
from test_native_plan_execution import native_plan as native_plan
from test_native_plan_execution import owner_cli as owner_cli
from test_native_plan_execution import prepared_plan as prepared_plan
from test_plan_revisions import fresh, revise

from migration_harness import disposable_database
from panestria.contracts.effects import EffectIntent
from panestria.contracts.goal import contract_sha256, load_contract
from panestria.execution import build_plan
from panestria.execution.outbox import EffectExecutor
from panestria.execution.owner_build import OwnerBuild
from panestria.kernel.approvals import ApprovalService
from panestria.kernel.effects import SideEffectService
from panestria.kernel.errors import KernelDenied
from panestria.kernel.leases import LeaseService
from panestria.kernel.plan_lifecycle import PlanLifecycle
from panestria.kernel.plan_returns import ReturnedBuildRelease
from panestria.kernel.plan_store import PlanStore
from panestria.kernel.plan_submission import PlanSubmissionService
from panestria.kernel.policy import PolicyService
from panestria.kernel.repositories.tasks import append_event
from panestria.kernel.restored import settle
from panestria.kernel.scheduler import Scheduled, Scheduler
from panestria.kernel.uow import UnitOfWork
from panestria.ops import backup, postgres_client
from panestria.verification.merge import Conflict, IntegratedCandidate


@pytest.fixture
def r1_task(r1_migration_task: dict[str, str]) -> dict[str, str]:
    """A database of its own, because ``settle`` ends the work of every owner."""
    return r1_migration_task


def settled(build: BuildFixture) -> dict[str, int]:
    """Only what it ended. A second time there is nothing left to end."""
    return settled_in(build.task["dsn"])


def settled_in(dsn: str) -> dict[str, int]:
    with psycopg.connect(dsn) as c:
        first = settle(UnitOfWork(c))
        again = settle(UnitOfWork(c))
    only_counted = {"background_still_queued", "places_held", "places_lost"}
    assert not any(count for name, count in again.items() if name not in only_counted)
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
    # The epoch of the worker is 1.
    assert one(build, "SELECT state,lease_epoch FROM panestria.task WHERE id=%s") == ("RETRY_WAIT", 2)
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


def test_a_running_attempt_ends_also_if_a_change_is_prepared(build: BuildFixture) -> None:
    """No command of today prepares a change so early, but the kernel allows it."""
    policy = one(
        build,
        "SELECT c.body->>'autonomy_profile_ref' FROM panestria.task t"
        " JOIN panestria.goal_contract c ON c.id=t.contract_id WHERE t.id=%s",
    )
    intent = EffectIntent(
        task_id=build.task["task"], effect_key="early", target="synthetic", request_ref="synthetic",
        classification="read-only", policy_version=policy, effect_digest="ab" * 32,
    )  # fmt: skip
    with psycopg.connect(build.task["dsn"]) as c:
        SideEffectService().prepare(UnitOfWork(c), build.actor, intent, None)
    assert one(build, STATE) == "RUNNING"
    assert settled(build) == {"effects_to_reconcile": 1, "attempts_ended": 1}
    assert one(build, "SELECT status FROM panestria.task_attempt WHERE task_id=%s") == "LOST"
    # The change decides what comes next: nobody knows whether it has happened.
    assert one(build, "SELECT state,lease_epoch FROM panestria.task WHERE id=%s") == ("RECONCILING", 2)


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


@contextmanager
def restored(dsn: str) -> Iterator[str]:
    """What a backup of this moment brings back, before it is settled. The programs that use the database go on."""
    with disposable_database(dsn, None, label="restored") as empty, psycopg.connect(dsn) as source:
        source.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        row = source.execute("SELECT pg_export_snapshot()").fetchone()
        assert row is not None
        server = postgres_client.Server.of(source)
        with closing(postgres_client.dump(server, source.info.dbname, row[0])) as dumped:
            postgres_client.load(server, empty.dsn.rsplit("/", 1)[1], dumped)
        yield empty.dsn


def places(owner: OwnerBuild) -> list[str]:
    with owner.connect() as c:
        rows = c.execute("SELECT attempt_id::text FROM panestria.build_active_worker_claim ORDER BY 1").fetchall()
    return [row[0] for row in rows]


def running_at_the_backup(owner: OwnerBuild) -> int:
    with owner.connect() as c:
        return backup._running_plan_workers(c)


def release(owner: OwnerBuild, plan: Any, attempt: str) -> str:
    with owner.connect() as c:
        return ReturnedBuildRelease(owner.reports).release(UnitOfWork(c), owner.actor, plan.plan_id, attempt)


def waiting(owner: OwnerBuild, plan: Any, runner: Any) -> set[str]:
    with owner.connect() as c:
        return {q.reason for q in Scheduler().inspect(UnitOfWork(c), owner.actor, plan.plan_id, runner.evidence)}


@pytest.mark.parametrize("prepared_plan", [{"wall_seconds": 900}], indirect=True)
def test_a_plan_that_waits_after_a_conflict_can_be_revised(native_plan: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing runs then, although its last attempt never ended. ``settle`` must not end it either."""
    owner, runner, plan, _state = native_plan
    conflict = Conflict("calculator.py", tuple(node.task_id for node in plan.nodes[:2]))
    monkeypatch.setattr(build_plan, "integrate", lambda *_, **__: IntegratedCandidate(None, (conflict,)))
    assert runner.run(plan.plan_id, public_subscription_run=True)["status"] == "CONFLICT"
    before = owner.status(plan.goal_id)
    assert before["task_state"] == "RECONCILING" and before["integration_conflict"]

    assert running_at_the_backup(owner) == 0
    with owner.connect() as c:  # The rows of a real plan name the files that a backup looks for.
        named = backup.named_files(c)[backup.BUILD_ROOT]
    assert named and all((owner.settings.root / Path(n).relative_to(backup.BUILD_ROOT)).is_file() for n in named)
    assert settled_in(owner.dsn) == {"places_held": 1}
    assert owner.status(plan.goal_id) == before
    (attempt,) = places(owner)
    proof = release(owner, plan, attempt)
    assert places(owner) == []
    with owner.connect() as c:
        parent = PlanStore().get(UnitOfWork(c), owner.actor, plan.plan_id)
    assert revise(owner, parent, fresh(plan), proof).version == 2


def test_workers_of_a_plan_that_ran_keep_their_places(native_plan: Any) -> None:
    """Nobody can prove that they have stopped. The owner is told, because then no plan can run any more."""
    owner, runner, plan, state = native_plan
    state["block"] = True
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(runner.run, plan.plan_id, public_subscription_run=True)
        assert state["started"].wait(10)
        assert running_at_the_backup(owner) == 2  # So `panestria backup` already says that this is a bad moment.
        with restored(owner.dsn) as dsn:
            runner.cancel.set()  # What becomes of the original does not matter here.
            wait([running], 60)
            after_restore(OwnerBuild(owner.settings, dsn), runner, plan)


def after_restore(owner: OwnerBuild, runner: Any, plan: Any) -> None:
    assert settled_in(owner.dsn) == {"attempts_ended": 2, "places_held": 2, "places_lost": 2}
    assert "ready" not in waiting(owner, plan, runner)
    with owner.connect() as c:
        stopped = PlanLifecycle().cancel(UnitOfWork(c), owner.actor, plan.plan_id, plan.sha256())
    assert (stopped.status, stopped.held_claims) == ("CANCEL_REQUESTED", 2)
    for attempt in places(owner):
        with pytest.raises(KernelDenied):
            release(owner, plan, attempt)
    assert len(places(owner)) == 2
    assert waiting(owner, another(owner, plan), runner) == {"fleet_limit", "dependency_not_verified"}


def another(owner: OwnerBuild, plan: Any) -> Any:
    """The same work as a new goal and a new plan."""
    with owner.connect() as c:
        row = c.execute("SELECT body FROM panestria.goal_contract WHERE goal_id=%s", (plan.goal_id,)).fetchone()
        assert row is not None
        document = {**row[0], "goal_id": str(uuid4())}
        inventory = PlanStore().get(UnitOfWork(c), owner.actor, plan.plan_id).inventory
        digest = contract_sha256(load_contract(document))
        proposal = fresh(plan).model_copy(update={"goal_id": document["goal_id"], "contract_sha256": digest})
        staged = PlanSubmissionService().stage(UnitOfWork(c), owner.actor, document, proposal, inventory, "another")
    with owner.connect() as c:
        PlanStore().accept(UnitOfWork(c), owner.actor, proposal.plan_id, staged.effect_digest, accept_plan=True)
    return proposal


@pytest.mark.parametrize("build", [PATHS], indirect=True)
def test_a_place_that_no_worker_used_is_free_again_after_a_cancel(build: BuildFixture) -> None:
    plan = accepted(build)
    started = claim(build, plan)
    assert isinstance(started, Scheduled)
    with psycopg.connect(build.task["dsn"]) as c:
        c.execute(  # It was about to call its worker.
            "INSERT INTO panestria.worker_invocation(id,task_id,attempt_id,invocation_key,binding,binding_sha256,"
            "expires_at) SELECT gen_random_uuid(),task_id,id,'first','{}',repeat('ab',32),now()+interval '1 minute'"
            " FROM panestria.task_attempt WHERE id=%s",
            (started.lease.attempt_id,),
        )
    # The fixture's own task runs too, outside the plan.
    assert settled(build) == {"attempts_ended": 2, "places_held": 1}
    with psycopg.connect(build.task["dsn"]) as c:
        PlanLifecycle().cancel(UnitOfWork(c), build.actor, plan.plan_id, plan.sha256())
        assert c.execute("SELECT count(*) FROM panestria.build_active_worker_claim").fetchone() == (0,)
