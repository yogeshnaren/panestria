"""Prepare immutable request metadata in the caller transaction, never authorize fetch."""

from dataclasses import dataclass

from psycopg.errors import ForeignKeyViolation
from psycopg.pq import TransactionStatus
from pydantic import ValidationError

from panestria.contracts.build import canonical_sha256
from panestria.contracts.research import ResearchRequestRecord
from panestria.kernel.errors import KernelDenied
from panestria.kernel.goals import Actor
from panestria.kernel.repositories.tasks import append_event, lock_event_sequence
from panestria.kernel.uow import UnitOfWork


@dataclass(frozen=True)
class ResearchRequestReceipt:
    request_id: str
    request_sha256: str
    seq: int
    replayed: bool


class ResearchRequestService:
    def prepare(self, uow: UnitOfWork, actor: Actor, request: ResearchRequestRecord) -> ResearchRequestReceipt:
        if uow.connection.autocommit and uow.connection.info.transaction_status != TransactionStatus.INTRANS:
            raise KernelDenied("research_caller_transaction_required")
        try:
            request = ResearchRequestRecord.model_validate(request)
        except ValidationError:
            raise KernelDenied("invalid_research_request") from None
        scope, question, limits = request.scope, request.question, request.limits
        if (scope.owner_id, scope.project_id) != (actor.owner_id, actor.project_id):
            raise KernelDenied("not_found")
        # KEY SHARE before the event lock: the row references this goal and task, and waiting for a
        # row under that lock would hold up every other event writer. Rows lock in FROM order, so
        # the goal comes first, as in the commands that lock the goal and then the task.
        found = uow.execute(
            "SELECT 1 FROM panestria.goal g JOIN panestria.task t ON t.goal_id=g.id "
            "WHERE g.id=%s AND t.id=%s AND g.owner_id=%s AND g.project_id=%s FOR KEY SHARE",
            (scope.goal_id, scope.task_id, actor.owner_id, actor.project_id),
        ).fetchone()
        if found is None:
            raise KernelDenied("not_found")
        digest = canonical_sha256(request.model_dump(mode="json"))
        # The row stores its event's seq (ADR 0002). Every writer checks under the event lock, so
        # a concurrent first attempt has either committed (a replay) or not begun.
        lock_event_sequence(uow)
        old = uow.execute(
            "SELECT request_sha256,seq,(owner_id=%s AND project_id=%s AND task_id=%s) "
            "FROM panestria.research_request WHERE id=%s",
            (actor.owner_id, actor.project_id, scope.task_id, request.request_id),
        ).fetchone()
        if old is not None:
            if old[2] is not True:
                raise KernelDenied("not_found")
            if str(old[0]).strip() != digest:
                raise KernelDenied("research_request_conflict")
            return ResearchRequestReceipt(request.request_id, digest, int(old[1]), True)
        seq = append_event(
            uow,
            goal_id=scope.goal_id,
            task_id=scope.task_id,
            kind="research.request.prepared",
            actor=actor.owner_id,
            payload={"request_id": request.request_id, "request_sha256": digest},
        )
        try:
            uow.execute(
                "INSERT INTO panestria.research_request (id,schema_version,owner_id,project_id,goal_id,task_id,"
                "question_artifact_id,question_sha256,question_size_bytes,privacy_class,max_sources,"
                "max_source_bytes,max_total_bytes,max_redirects,deadline_seconds,request_sha256,seq) "
                "VALUES (%s,1,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    request.request_id,
                    scope.owner_id,
                    scope.project_id,
                    scope.goal_id,
                    scope.task_id,
                    question.artifact_id,
                    question.sha256,
                    question.size_bytes,
                    question.privacy_label,
                    limits.max_sources,
                    limits.max_source_bytes,
                    limits.max_total_bytes,
                    limits.max_redirects,
                    limits.deadline_seconds,
                    digest,
                    seq,
                ),
            )
        except ForeignKeyViolation:
            # Caller must roll back, discarding the event; never continue an aborted transaction.
            raise KernelDenied("research_artifact_or_scope_mismatch") from None
        return ResearchRequestReceipt(request.request_id, digest, seq, False)
