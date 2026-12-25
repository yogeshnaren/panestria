"""One explicit PUBLIC bounded fork/join run; no provider fallback or merge.

Claims/attempts, tool scopes, independent evidence and completion remain canonical.
This foreground driver never adopts an old claim or replays an uncertain call.
"""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from functools import lru_cache
from pathlib import Path
from typing import IO, Any
from uuid import UUID, uuid4, uuid5

from panestria.brokers.harness.claude_build import ClaudeScopedBashAdapter
from panestria.brokers.harness.claude_proposal import PINNED_BINARY_SHA256, ClaudeProposalAdapter
from panestria.brokers.harness.cli_profile import BinaryPin
from panestria.contracts.build import canonical_sha256
from panestria.contracts.goal import contract_sha256, load_contract
from panestria.contracts.native_model import NativeModel
from panestria.contracts.native_tools import ToolScope
from panestria.contracts.plan import HandoffSubmission, ProjectInventory, StoredPlan, WorkerInventory
from panestria.contracts.policy import PolicyRequest
from panestria.execution.build_files import attempt_folder, base_copies, begin_attempt, build_files
from panestria.execution.build_plan import BuildIntegrator
from panestria.execution.build_storage import build_storage_admission
from panestria.execution.interrupted_builds import LOCK_REPLACED, leave_to_owner
from panestria.execution.native_build import AdmittedNativeBuild, NativeBuildOutcome, runtime_versions
from panestria.execution.native_connection import preflight_connection, selected_authority
from panestria.execution.owner_build import OwnerBuild
from panestria.execution.scoped_bash import ScopedBashController
from panestria.execution.worker_authority import WorkerAuthority, intersect_authorities, worker_failure_code
from panestria.fsutil import exclusive_lock
from panestria.kernel.build import BuildEvidenceService
from panestria.kernel.errors import KernelDenied
from panestria.kernel.plan_lifecycle import PlanLifecycle
from panestria.kernel.plan_scope import task_plan_scope
from panestria.kernel.plan_store import PlanStore
from panestria.kernel.policy import PolicyService
from panestria.kernel.scheduler import Scheduled, Scheduler
from panestria.kernel.uow import UnitOfWork
from panestria.policy.engine import PolicyEngine
from panestria.resources.hardware import HardwareProbe
from panestria.sandbox.compiled import prepare_in_background
from panestria.verification.git_snapshot import protected_git, shared_base
from panestria.verification.repository import tidy_afterwards


@lru_cache(maxsize=1)
def controller_binary_sha256() -> str:
    running = Path("/proc/self/exe")
    if not 0 < running.stat().st_size <= 512 * 1024**2:
        raise KernelDenied("controller_executable_unavailable")
    return hashlib.sha256(running.read_bytes()).hexdigest()


def worker_declarations(native_model: NativeModel | None = None) -> tuple[WorkerInventory, ...]:
    versions = runtime_versions(native_model)
    return tuple(
        WorkerInventory(
            worker_ref=role,
            binary_sha256=binary,
            profile_sha256=canonical_sha256({"role": role, "runtime_versions": versions}),
            capabilities=(capability,),
            maximum_parallel=parallel,
        )
        for role, binary, capability, parallel in (
            ("claude-public-bash", PINNED_BINARY_SHA256, "scoped-bash", 2),
            ("trusted-integrator", controller_binary_sha256(), "trusted-test-runner", 1),
        )
    )


class NativePlanRunner:
    maximum_parallel = 2
    files_lock: IO[str]  # The one of ``build_files``, while the plan runs.

    def __init__(
        self, owner: OwnerBuild, *, on_storage_observation: Callable[[dict[str, Any]], None] | None = None
    ) -> None:
        self.on_storage_observation = on_storage_observation
        self.storage_observation: dict[str, Any] | None = None
        self.storage_notice_key: object = None
        self.owner = owner
        self.evidence = BuildEvidenceService(owner.reports)
        self.cancel = threading.Event()

    def _operation_lock(self) -> Any:
        return exclusive_lock(self.owner.settings.root / "operation.lock")

    def _claim(self, plan: StoredPlan, capacity: Any) -> Any:
        with self.owner.connect() as c:
            job = Scheduler().claim_ready(
                UnitOfWork(c), self.owner.actor, plan.proposal.plan_id, capacity, self.evidence
            )
            if isinstance(job, Scheduled):
                begin_attempt(self.owner.settings.root, job.lease.attempt_id, self.files_lock)
            return job

    def _worker_authority(self, job: Scheduled, scope: ToolScope) -> WorkerAuthority | None:
        return None

    def _integration_authority(self, job: Scheduled) -> WorkerAuthority | None:
        if self.owner.settings.native_connection is None:
            return None
        with self.owner.connect() as c:
            row = c.execute(
                "SELECT c.body FROM panestria.task t JOIN panestria.goal_contract c ON c.id=t.contract_id"
                " WHERE t.id=%s",
                (job.lease.task_id,),
            ).fetchone()
            assert row is not None
            contract = load_contract(row[0])
        return selected_authority(
            self.owner,
            ToolScope(
                owner_id=self.owner.settings.owner_id,
                project_id=self.owner.settings.project_id,
                task_id=UUID(job.lease.task_id),
                attempt_id=UUID(job.lease.attempt_id),
                lease_epoch=job.lease.epoch,
                contract_sha256=contract_sha256(contract),
                policy_ref=contract.autonomy_profile_ref,
            ),
            None,
        )

    def _storage_allows_new_work(self) -> bool:
        observation = build_storage_admission(self.owner.settings)
        self.storage_observation = observation
        if observation is None:
            self.storage_notice_key = None
            return True
        key = (
            observation.get("anticipated_write_bytes"),
            observation["decision"],
            observation["reason"],
            tuple(w["code"] for w in observation.get("report", {}).get("warnings", ())),
        )
        if self.on_storage_observation is not None and key != self.storage_notice_key:
            try:
                self.on_storage_observation(observation)
            except Exception:
                self.storage_observation = {"decision": "DEFER", "reason": "storage_notification_unconfirmed"}
                return False
            self.storage_notice_key = key
        return bool(observation["decision"] == "ALLOW")

    def inventory(self, base: str) -> ProjectInventory:
        s = self.owner.settings
        if protected_git(s.repository, ("rev-parse", "refs/heads/main")).decode().strip() != base:
            raise KernelDenied("build_base_changed")
        if not self._storage_allows_new_work():
            assert self.storage_observation is not None
            raise KernelDenied(str(self.storage_observation["reason"]))
        with build_files(s, self.owner.connect):
            snapshot = shared_base(s.repository, base, base_copies(s.root))
        return ProjectInventory(
            owner_id=self.owner.actor.owner_id,
            project_id=self.owner.actor.project_id,
            base_commit=base,
            snapshot_sha256=snapshot.manifest_sha256,
            workers=worker_declarations(s.native_model),
            maximum_nodes=3,
            maximum_depth=2,
        )

    def _preflight(self, plan_id: str) -> StoredPlan:
        owner = self.owner
        preflight_connection(owner)
        with owner.connect() as c:
            uow = UnitOfWork(c)
            plan = PlanStore().get(uow, owner.actor, plan_id)
            if plan.state != "ACCEPTED":
                raise KernelDenied("plan_not_accepted")
            scope = task_plan_scope(uow, owner.actor, plan.proposal.nodes[0].task_id)
            assert scope is not None
            policy = PolicyService(owner.certificates).get(uow, owner.actor)
            document = c.execute(
                "SELECT body FROM panestria.goal_contract WHERE goal_id=%s ORDER BY version DESC LIMIT 1",
                (plan.proposal.goal_id,),
            ).fetchone()
            assert document is not None
            contract = load_contract(document[0])
            if (
                plan.state != "ACCEPTED"
                or contract.privacy_class != "PUBLIC"
                or contract.constraints.cloud_egress != "allow"
                or contract.budget.max_api_usd != "0"
                or policy.trust.profile != "PERSONAL_SANDBOX"
                or owner.certificates.runtime_versions != runtime_versions(owner.settings.native_model)
            ):
                raise KernelDenied("public_native_plan_not_eligible")
            decision = PolicyEngine().authorize(
                PolicyRequest(
                    owner_id=owner.actor.owner_id,
                    project_id=owner.actor.project_id,
                    action="external-send",
                    label="PUBLIC",
                    destination="claude-subscription",
                    effect_digest=plan.proposal.sha256(),
                ),
                policy,
            )
            if decision.outcome != "PERMIT":
                raise KernelDenied("native_plan_disclosure_not_permitted")
        expected = {w.worker_ref: w for w in worker_declarations(owner.settings.native_model)}
        if set(w.worker_ref for w in plan.inventory.workers) != set(expected):
            raise KernelDenied("native_plan_worker_unavailable")
        for declared in plan.inventory.workers:
            supported = expected[declared.worker_ref]
            if (
                declared.model_dump(exclude={"maximum_parallel"}) != supported.model_dump(exclude={"maximum_parallel"})
                or declared.maximum_parallel > supported.maximum_parallel
            ):
                raise KernelDenied("native_plan_inventory_changed")
        final = next(n for n in plan.proposal.nodes if n.task_id == scope.integration_task_id)
        workers = [n for n in plan.proposal.nodes if n.task_id != final.task_id]
        if (
            not 1 <= len(workers) <= 2
            or any(n.depends_on or n.worker_ref != "claude-public-bash" for n in workers)
            or final.worker_ref != "trusted-integrator"
            or set(final.depends_on) != {n.task_id for n in workers}
            or any(not 30 <= n.wall_seconds_per_attempt <= 120 for n in plan.proposal.nodes)
        ):
            raise KernelDenied("supported_bounded_fork_join_required")
        s = owner.settings
        if protected_git(s.repository, ("rev-parse", "refs/heads/main")).decode().strip() != plan.inventory.base_commit:
            raise KernelDenied("build_base_changed")
        # Official redacted metadata verifies the expected binary/private profile
        # before capacity is reserved. It is not inference or quota precision.
        ClaudeProposalAdapter(
            BinaryPin(s.native_binary, PINNED_BINARY_SHA256), s.native_config, s.skills_archive
        ).inspect()
        return plan

    def _one(self, plan: StoredPlan, job: Scheduled) -> NativeBuildOutcome:
        owner, s = self.owner, self.owner.settings
        node = next(n for n in plan.proposal.nodes if n.task_id == job.lease.task_id)
        with owner.connect() as c:
            row = c.execute(
                "SELECT c.body FROM panestria.task t JOIN panestria.goal_contract c ON c.id=t.contract_id "
                "WHERE t.id=%s",
                (node.task_id,),
            ).fetchone()
            assert row is not None
            contract = load_contract(row[0])
        scope = ToolScope(
            owner_id=s.owner_id,
            project_id=s.project_id,
            task_id=UUID(node.task_id),
            attempt_id=UUID(job.lease.attempt_id),
            lease_epoch=job.lease.epoch,
            contract_sha256=contract_sha256(contract),
            policy_ref=contract.autonomy_profile_ref,
        )
        parent = attempt_folder(s.root, job.lease.attempt_id)
        prepare_in_background()
        source = shared_base(s.repository, plan.inventory.base_commit, base_copies(s.root))
        if source.manifest_sha256 != plan.inventory.snapshot_sha256:
            raise KernelDenied("native_plan_base_snapshot_changed")
        controller = ScopedBashController(
            owner.dsn,
            owner.actor,
            scope,
            contract,
            uuid5(UUID(job.lease.attempt_id), "native-plan-session"),
            source,
            parent / "work",
            owner.certificates,
            owner.reports,
            authority=self._worker_authority(job, scope),
        )
        selected = tuple(path for path in node.paths if path in {entry[0] for entry in source.files})
        adapter = ClaudeScopedBashAdapter(
            ClaudeProposalAdapter(BinaryPin(s.native_binary, PINNED_BINARY_SHA256), s.native_config, s.skills_archive),
            native_model=s.native_model,
            files_lock=self.files_lock,
        )
        admitted = AdmittedNativeBuild(controller, selected, native_model=s.native_model)
        try:
            controller.authority = intersect_authorities(
                controller.authority, selected_authority(owner, scope, admitted.context)
            )
        except KernelDenied:
            admitted._stop_attempt()
            return NativeBuildOutcome("UNAVAILABLE", "native_connection_unavailable", admitted.context_sha256, None)
        outcome = admitted.run(
            adapter,
            s.protected,
            s.repository,
            plan.inventory.base_commit,
            parent / "verified",
            owner.registry,
            cancel=self.cancel,
        )
        if outcome.status == "NODE_VERIFIED" and outcome.review is not None:
            try:
                self._complete(plan, node.task_id, outcome.review.evidence_sha256, controller.authority)
            except Exception:
                leave_to_owner(parent)  # ``plan handoff`` and ``plan complete-node`` do the same.
                raise
        return outcome

    def _complete(
        self, plan: StoredPlan, task_id: str, evidence_sha256: str, authority: WorkerAuthority | None
    ) -> None:
        owner = self.owner
        with owner.connect() as c:
            if authority is not None:
                authority.authorize(c)
            version = c.execute("SELECT row_version FROM panestria.task WHERE id=%s", (task_id,)).fetchone()
            assert version is not None
            handoff = PlanStore().handoff(
                UnitOfWork(c),
                owner.actor,
                HandoffSubmission(
                    handoff_id=str(uuid4()),
                    plan_id=plan.proposal.plan_id,
                    task_id=task_id,
                    expected_task_version=version[0],
                    evidence_sha256=evidence_sha256,
                ),
                self.evidence,
            )
        with owner.connect() as c:
            if authority is not None:
                authority.authorize(c)
            Scheduler().complete_node(
                UnitOfWork(c), owner.actor, plan.proposal.plan_id, handoff.submission.handoff_id, self.evidence
            )

    def _summary(self, plan: StoredPlan) -> list[dict[str, object]]:
        with self.owner.connect() as c:
            rows = c.execute(
                "SELECT t.id::text,t.state,t.lease_epoch FROM panestria.task t "
                "JOIN panestria.build_plan_task p ON p.task_id=t.id WHERE p.plan_id=%s ORDER BY t.id",
                (plan.proposal.plan_id,),
            ).fetchall()
        return [{"task_id": identity, "task_state": state, "lease_epoch": epoch} for identity, state, epoch in rows]

    def run(self, plan_id: str, *, public_subscription_run: bool) -> dict[str, object]:
        result = self._run(plan_id, public_subscription_run=public_subscription_run)
        if self.owner.settings.record_runtime_metrics:
            try:
                result["metrics"] = self.owner.capture_metrics(str(result["goal_id"]))
            except Exception:
                # A metrics error never changes the canonical outcome, grants a
                # retry or starts another model. Manual capture remains explicit.
                result["metrics"] = {"status": "UNAVAILABLE", "reason": "runtime_metrics_not_saved"}
        return result

    def _run(self, plan_id: str, *, public_subscription_run: bool) -> dict[str, object]:
        if public_subscription_run is not True:
            raise KernelDenied("explicit_public_build_intent_required")
        owner = self.owner
        results: list[dict[str, str]] = []
        with (
            self._operation_lock(),
            tidy_afterwards(owner.settings.repository),
            build_files(owner.settings, owner.connect) as self.files_lock,
        ):
            plan = self._preflight(plan_id)
            probe = HardwareProbe(owner.settings.skills_archive)
            active: dict[Future[NativeBuildOutcome], Scheduled] = {}
            stop_new, storage_deferred, lock_replaced = False, False, False
            with ThreadPoolExecutor(
                max_workers=self.maximum_parallel, thread_name_prefix="panestria-native-plan"
            ) as pool:
                try:
                    while True:
                        while len(active) < self.maximum_parallel and not stop_new and not self.cancel.is_set():
                            if not self._storage_allows_new_work():
                                stop_new, storage_deferred = True, True
                                break
                            capacity = probe.collect_cpu()
                            try:
                                job = self._claim(plan, capacity)
                            except KernelDenied as error:
                                if error.code != LOCK_REPLACED:
                                    raise
                                # What runs goes on. The owner can run the plan again, for the rest of it.
                                stop_new, lock_replaced = True, True
                                break
                            if not isinstance(job, Scheduled):
                                break
                            node = next(n for n in plan.proposal.nodes if n.task_id == job.lease.task_id)
                            if node.worker_ref == "trusted-integrator":
                                outcome = BuildIntegrator(
                                    owner.connect,
                                    owner.actor,
                                    self.evidence,
                                    owner.certificates,
                                    authority=self._integration_authority(job),
                                ).verify_for_review(
                                    plan_id,
                                    job.lease.attempt_id,
                                    job.lease.epoch,
                                    owner.settings.protected,
                                    owner.settings.repository,
                                    attempt_folder(owner.settings.root, job.lease.attempt_id) / "integration",
                                    owner.registry,
                                    bases=base_copies(owner.settings.root),
                                )
                                return {
                                    "status": outcome.status,
                                    "plan_id": plan_id,
                                    "report_sha256": outcome.report_sha256,
                                    "worker_observations": results,
                                    "tasks": self._summary(plan),
                                    "goal_id": plan.proposal.goal_id,
                                    "storage_admission": self.storage_observation,
                                }
                            active[pool.submit(self._one, plan, job)] = job
                        if not active:
                            return {
                                "status": "STOPPED"
                                if stop_new
                                and (not storage_deferred or any(r["status"] != "NODE_VERIFIED" for r in results))
                                else "WAIT",
                                "plan_id": plan_id,
                                "worker_observations": results,
                                "tasks": self._summary(plan),
                                "goal_id": plan.proposal.goal_id,
                                "reason": "storage_admission_deferred"
                                if storage_deferred
                                else LOCK_REPLACED
                                if lock_replaced
                                else "inspect_canonical_queue_and_claims",
                                "storage_admission": self.storage_observation,
                            }
                        finished, _ = wait(active, timeout=0.2, return_when=FIRST_COMPLETED)
                        for future in finished:
                            job = active.pop(future)
                            try:
                                result = future.result()
                                results.append(
                                    {"task_id": job.lease.task_id, "status": result.status, "reason": result.reason}
                                )
                                stop_new |= result.status != "NODE_VERIFIED"
                            except Exception as error:
                                # A claimed slot is deliberately retained until
                                # a real outcome/reconciliation proves release safe.
                                results.append(
                                    {
                                        "task_id": job.lease.task_id,
                                        "status": "UNCONFIRMED",
                                        "reason": worker_failure_code(error),
                                    }
                                )
                                stop_new = True
                except BaseException:
                    self.cancel.set()
                    with owner.connect() as c:
                        PlanLifecycle().cancel(UnitOfWork(c), owner.actor, plan_id, plan.proposal.sha256())
                    raise
