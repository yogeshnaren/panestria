"""Caller-owned offline admission and receipts; only metadata survives a response."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from uuid import uuid4

from psycopg.types.json import Jsonb
from pydantic import ValidationError

from panestria.contracts.ask import AskSubmission, ProfileAskSubmission
from panestria.contracts.inference import InferenceRequest, InferenceResult
from panestria.contracts.learning import ExposureObservation, Observation, RouteCandidate
from panestria.contracts.model_manifest import ModelManifest
from panestria.contracts.policy import PolicyRequest
from panestria.contracts.style import PresentationObservation
from panestria.kernel.errors import KernelDenied
from panestria.kernel.goals import Actor
from panestria.kernel.repositories.policy import active_policy_ref, current_policy, require_current_policy
from panestria.kernel.uow import UnitOfWork
from panestria.learning.recorder import LearningRecorder
from panestria.memory.context import MEMORY_BUDGET, ContextCompiler, ContextPack
from panestria.memory.profile import ProfileContext, ProfileSelection
from panestria.memory.profile_ask import manifest, overlay, record_binding, require_binding
from panestria.policy.engine import PolicyEngine
from panestria.resources.catalog import STEWARD
from panestria.telemetry.tracing import current_trace_id


@dataclass(frozen=True)
class PreparedAsk:
    submission: AskSubmission
    context: ContextPack
    inference: InferenceRequest
    policy_ref: str
    profile: ProfileSelection | None = None
    model_manifest: ModelManifest | None = None


class AskService:
    def __init__(
        self,
        *,
        profile_context: ProfileContext | None = None,
        include_charter: bool = False,
        model_manifest: ModelManifest | None = None,
    ) -> None:
        self.compiler = ContextCompiler(include_charter=include_charter)
        # A profile Ask adds the profile to the prompt. It keeps the older versions, whose binding the database checks.
        self.profile_compiler = ContextCompiler(include_charter=include_charter, numbered=False)
        self.profile_context = profile_context
        self.model_manifest = (
            ModelManifest.model_validate_json(model_manifest.model_dump_json()) if model_manifest is not None else None
        )

    def prepare(self, uow: UnitOfWork, actor: Actor, submission: AskSubmission) -> PreparedAsk:
        if isinstance(submission, ProfileAskSubmission):
            if submission.offline is not True or submission.retain_response is not False:
                raise KernelDenied("invalid_profile_ask")
            try:
                submission = ProfileAskSubmission.model_validate(submission.model_dump())
            except ValidationError:
                raise KernelDenied("invalid_profile_ask") from None
        if submission.project_id != actor.project_id:
            raise KernelDenied("not_found")
        if self.model_manifest is not None and (
            self.model_manifest.model_ref != STEWARD.model_ref
            or submission.context_tokens > self.model_manifest.max_context_tokens
        ):
            raise KernelDenied("model_manifest_incompatible")
        ref = active_policy_ref(uow, actor.owner_id, actor.project_id)
        if ref is None:
            raise KernelDenied("policy_unconfigured")
        require_current_policy(uow, actor, ref)
        prior = uow.execute(
            "SELECT request_sha256 FROM panestria.ask_request WHERE id=%s AND owner_id=%s AND project_id=%s",
            (submission.request_id, actor.owner_id, actor.project_id),
        ).fetchone()
        if prior is not None:
            raise KernelDenied(
                "request_already_admitted" if prior[0] == submission.sha256() else "idempotency_conflict"
            )
        # Serialize matching request identities before insertion; other owner/projects use
        # different hashes. This is not the global event-order lock and involves no I/O.
        uow.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            (f"ask:{actor.owner_id}:{actor.project_id}:{submission.request_id}",),
        )
        prior = uow.execute(
            "SELECT request_sha256 FROM panestria.ask_request WHERE id=%s AND owner_id=%s AND project_id=%s",
            (submission.request_id, actor.owner_id, actor.project_id),
        ).fetchone()
        if prior is not None:
            raise KernelDenied(
                "request_already_admitted" if prior[0] == submission.sha256() else "idempotency_conflict"
            )
        selection = None
        reserve = 0
        if isinstance(submission, ProfileAskSubmission):
            if self.profile_context is None:
                raise KernelDenied("profile_disabled")
            selection = self.profile_context.select(uow, actor, submission.profile)
            if self.profile_compiler.include_charter:
                # Budget the overlay delta against the actual data-free renderer;
                # a shared charter appears once, not twice in a private prompt.
                seed = self.profile_compiler.render("", [])
                reserve = len(overlay(seed, selection).encode()) - len(seed.encode()) + 2
            else:
                reserve = len(overlay("{}", selection).encode()) + 2
        token_budget = submission.context_tokens - submission.max_output_tokens - 128 - reserve
        if selection is not None and token_budget < 512:
            raise KernelDenied("profile_context_budget_exceeded")
        pack = (self.compiler if selection is None else self.profile_compiler).compose(
            uow,
            actor,
            submission.request_id,
            submission.question,
            submission.privacy_label,
            token_budget=token_budget,
            memory_budget=MEMORY_BUDGET if selection is None else None,
            model_manifest=self.model_manifest,
        )
        policy = current_policy(uow, actor)  # It cannot change before this transaction ends: its project is locked.
        decision = PolicyEngine().authorize(
            PolicyRequest(
                owner_id=actor.owner_id,
                project_id=actor.project_id,
                action="read",
                label=pack.label,
                destination="local",
                effect_digest=submission.sha256(),
            ),
            policy,
        )
        if decision.outcome != "PERMIT":
            raise KernelDenied("ask_policy_denied")
        trace = current_trace_id() or uuid4().hex
        inference = InferenceRequest(
            owner_id=actor.owner_id,
            project_id=actor.project_id,
            request_id=submission.request_id,
            model_ref=STEWARD.model_ref,
            prompt=overlay(pack.prompt, selection) if selection is not None else pack.prompt,
            label=pack.label,
            offline=True,
            context_tokens=submission.context_tokens,
            max_output_tokens=submission.max_output_tokens,
            deadline_seconds=submission.deadline_seconds,
            trace_id=trace,
            model_manifest_sha256=self.model_manifest.sha256() if self.model_manifest is not None else None,
        )
        uow.execute(
            "INSERT INTO panestria.ask_request"
            " (id,owner_id,project_id,request_sha256,context_pack_id,model_ref,policy_ref,trace_id,deadline_at,"
            "response_digest_mode) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,clock_timestamp()+(%s * interval '1 second'),%s)",
            (
                submission.request_id,
                actor.owner_id,
                actor.project_id,
                submission.sha256(),
                pack.id,
                STEWARD.model_ref,
                ref,
                trace,
                submission.deadline_seconds,
                "OMITTED_RESTRICTED_PROFILE" if selection is not None else "SHA256",
            ),
        )
        if selection is not None:
            record_binding(uow, actor, submission.request_id, pack, selection)
        payload_manifest = manifest(pack, selection) if selection is not None else pack.sha256
        # Registry availability is a configured capability, not a prediction that
        # the model process will answer. The outcome records actual failure/success.
        candidates = tuple(
            RouteCandidate(
                provider=provider,
                model_ref=STEWARD.model_ref if provider == "local-ollama" else "not-enabled-for-ask",
                capability="chat",
                available=provider == "local-ollama",
                expected_cash=Observation(status="known", value=0, unit="cash_microusd")
                if provider == "local-ollama"
                else Observation(status="unknown", unit="cash_microusd"),
                quota_remaining=Observation(status="unknown", unit="requests"),
            )
            for provider in ("local-ollama", "openai-api", "claude-code")
        )
        LearningRecorder().route(
            uow,
            actor,
            submission.request_id,
            candidates,
            offline=True,
            label=pack.label,
            request_sha256=submission.sha256(),
        )
        evidence_prefix = {"authorized": "policy", "accessible": "context", "observed": "unobserved"}
        for dimension, value, source_kind, evidence in (
            ("authorized", "yes", "policy", policy.sha256()),
            ("accessible", "yes", "scope_manifest", payload_manifest),
            ("observed", "unknown", "os_network", payload_manifest),
        ):
            LearningRecorder().exposure(
                uow,
                actor,
                submission.request_id,
                ExposureObservation.model_validate(
                    {
                        "dimension": dimension,
                        "destination": "local",
                        "label": pack.label,
                        "payload_manifest_sha256": payload_manifest,
                        "value": value,
                        "source_kind": source_kind,
                        "content_visible": False,
                        "evidence_ref": f"{evidence_prefix[dimension]}:{evidence}",
                    }
                ),
            )
        return PreparedAsk(submission, pack, inference, ref, selection, self.model_manifest)

    def claim(self, uow: UnitOfWork, actor: Actor, prepared: PreparedAsk) -> InferenceRequest:
        require_current_policy(uow, actor, prepared.policy_ref)
        row = uow.execute(
            "SELECT state,request_sha256,deadline_at>clock_timestamp(),context_pack_id::text,trace_id,"
            " EXTRACT(EPOCH FROM deadline_at-clock_timestamp())"
            " FROM panestria.ask_request"
            " WHERE id=%s AND owner_id=%s AND project_id=%s FOR UPDATE",
            (prepared.submission.request_id, actor.owner_id, actor.project_id),
        ).fetchone()
        if row is None:
            raise KernelDenied("not_found")
        if row[0] != "PREPARED" or row[1] != prepared.submission.sha256() or not row[2]:
            raise KernelDenied("ask_not_admissible")
        if row[3] != prepared.context.id or row[4] != prepared.inference.trace_id:
            raise KernelDenied("context_integrity_failed")
        if prepared.inference.offline is not True:
            raise KernelDenied("context_integrity_failed")
        retained = self.compiler.model_manifest(uow, actor, prepared.context.id)
        expected = retained.sha256() if retained is not None else None
        if retained != prepared.model_manifest or prepared.inference.model_manifest_sha256 != expected:
            raise KernelDenied("model_manifest_mismatch")
        if (
            retained is not None
            and self.model_manifest is not None
            and not retained.context_compatible(self.model_manifest)
        ):
            raise KernelDenied("model_manifest_incompatible")
        if isinstance(prepared.submission, ProfileAskSubmission) != (prepared.profile is not None):
            raise KernelDenied("profile_context_integrity_failed")
        require_binding(uow, actor, prepared.submission.request_id, prepared.context, prepared.profile)
        prompt = prepared.context.prompt
        if prepared.profile is not None:
            if self.profile_context is None:
                raise KernelDenied("profile_disabled")
            selected = self.profile_context.revalidate(uow, actor, prepared.profile)
            prompt = overlay(prompt, selected)
        if (
            prepared.inference.prompt,
            prepared.inference.label,
            prepared.inference.offline,
            prepared.inference.owner_id,
            prepared.inference.project_id,
            prepared.inference.request_id,
            prepared.inference.model_ref,
            prepared.inference.context_tokens,
            prepared.inference.max_output_tokens,
            prepared.inference.deadline_seconds,
        ) != (
            prompt,
            prepared.context.label,
            True,
            actor.owner_id,
            actor.project_id,
            prepared.submission.request_id,
            STEWARD.model_ref,
            prepared.submission.context_tokens,
            prepared.submission.max_output_tokens,
            prepared.submission.deadline_seconds,
        ):
            raise KernelDenied("context_integrity_failed")
        self.compiler.revalidate(uow, actor, prepared.context)
        uow.execute(
            "UPDATE panestria.ask_request SET state='RUNNING' WHERE id=%s AND owner_id=%s AND project_id=%s",
            (prepared.submission.request_id, actor.owner_id, actor.project_id),
        )
        remaining = float(row[5])
        if remaining < 0.1:
            raise KernelDenied("ask_not_admissible")
        return prepared.inference.model_copy(
            update={
                "deadline_seconds": min(prepared.inference.deadline_seconds, remaining),
            }
        )

    def finish(
        self,
        uow: UnitOfWork,
        actor: Actor,
        request_id: str,
        result: InferenceResult,
        *,
        presentation: PresentationObservation | None = None,
    ) -> None:
        row = uow.execute(
            "SELECT state,model_ref,deadline_at>clock_timestamp(),response_digest_mode,context_pack_id::text"
            " FROM panestria.ask_request"
            " WHERE id=%s AND owner_id=%s AND project_id=%s FOR UPDATE",
            (request_id, actor.owner_id, actor.project_id),
        ).fetchone()
        if row is None:
            raise KernelDenied("not_found")
        if row[0] != "RUNNING" or row[1] != result.model_ref or not row[2]:
            raise KernelDenied("ask_not_admissible")
        retained = self.compiler.model_manifest(uow, actor, row[4])
        if result.model_manifest_sha256 != (retained.sha256() if retained is not None else None):
            raise KernelDenied("model_manifest_mismatch")
        metadata: dict[str, object] = {
            "input_tokens": result.usage.input_tokens,
            "output_tokens": result.usage.output_tokens,
            "elapsed_seconds": result.elapsed_seconds,
            "first_token_seconds": result.first_token_seconds,
            "decode_tokens_per_second": result.decode_tokens_per_second,
            "finish_reason": result.finish_reason,
            "cash_actual_microusd": result.usage.cash_actual_microusd,
        }
        if retained is not None:
            metadata["model_manifest_sha256"] = retained.sha256()
        if presentation is not None:
            purpose = uow.execute(
                "SELECT request_body->>'purpose' FROM panestria.ask_profile_context"
                " WHERE request_id=%s AND owner_id=%s AND project_id=%s",
                (request_id, actor.owner_id, actor.project_id),
            ).fetchone()
            if row[3] != "OMITTED_RESTRICTED_PROFILE" or purpose != ("STRUCTURED_RESPONSE_STYLE",):
                raise KernelDenied("profile_presentation_required")
            metadata["presentation"] = presentation.model_dump(mode="json")
        uow.execute(
            "UPDATE panestria.ask_request SET state='COMPLETED',response_sha256=%s,metadata=%s"
            " WHERE id=%s AND owner_id=%s AND project_id=%s",
            (
                hashlib.sha256(result.text.encode()).hexdigest() if row[3] == "SHA256" else None,
                Jsonb(metadata),
                request_id,
                actor.owner_id,
                actor.project_id,
            ),
        )

        LearningRecorder().outcome(uow, actor, request_id)

    def stop(self, uow: UnitOfWork, actor: Actor, request_id: str, *, cancelled: bool, code: str) -> str:
        if len(code) > 80 or not all(c.islower() or c.isdigit() or c == "_" for c in code):
            raise ValueError("diagnostic_code_invalid")
        row = uow.execute(
            "SELECT state FROM panestria.ask_request WHERE id=%s AND owner_id=%s AND project_id=%s FOR UPDATE",
            (request_id, actor.owner_id, actor.project_id),
        ).fetchone()
        if row is None:
            raise KernelDenied("not_found")
        if row[0] in {"COMPLETED", "UNAVAILABLE", "CANCELLED"}:
            return str(row[0])
        state = "CANCELLED" if cancelled else "UNAVAILABLE"
        uow.execute(
            "UPDATE panestria.ask_request SET state=%s,code=%s WHERE id=%s AND owner_id=%s AND project_id=%s",
            (state, code, request_id, actor.owner_id, actor.project_id),
        )
        LearningRecorder().outcome(uow, actor, request_id)
        return state

    def unfinished(self, uow: UnitOfWork, actor: Actor) -> dict[str, float]:
        """The requests without a final state, each with the seconds until its deadline."""
        rows = uow.execute(
            "SELECT id::text,EXTRACT(EPOCH FROM deadline_at-clock_timestamp()) FROM panestria.ask_request"
            " WHERE owner_id=%s AND project_id=%s AND state IN ('PREPARED','RUNNING')",
            (actor.owner_id, actor.project_id),
        )
        return {row[0]: float(row[1]) for row in rows}

    def receipt(self, uow: UnitOfWork, actor: Actor, request_id: str) -> dict[str, object]:
        row = uow.execute(
            "SELECT a.state,a.model_ref,a.context_pack_id::text,a.trace_id,a.metadata,a.code,a.response_sha256,"
            " c.privacy_label,c.metadata,a.response_digest_mode FROM panestria.ask_request a"
            " JOIN panestria.context_pack c ON c.id=a.context_pack_id"
            " WHERE a.id=%s AND a.owner_id=%s AND a.project_id=%s",
            (request_id, actor.owner_id, actor.project_id),
        ).fetchone()
        if row is None:
            raise KernelDenied("not_found")
        receipt = {
            "request_id": request_id,
            "state": row[0],
            "model_ref": row[1],
            "context_pack_id": row[2],
            "trace_id": row[3],
            "usage": row[4],
            "code": row[5],
            "response_sha256": row[6],
            "privacy_label": row[7],
            "sources": [s for s in row[8]["sources"] if s["included"]],
            "response_retained": False,
            "offline": True,
        }
        retained = self.compiler.model_manifest(uow, actor, row[2])
        if retained is not None:
            receipt["model_manifest"] = retained.model_dump(mode="json")
        if row[9] != "SHA256":
            receipt["response_digest_mode"] = row[9]
        if row[9] == "OMITTED_RESTRICTED_PROFILE":
            profile = uow.execute(
                "SELECT profile_id::text,source_revision_id::text,profile_version,row_version,"
                "ciphertext_sha256,request_body,manifest_sha256 FROM panestria.ask_profile_context"
                " WHERE request_id=%s AND owner_id=%s AND project_id=%s",
                (request_id, actor.owner_id, actor.project_id),
            ).fetchone()
            if profile is None:
                raise KernelDenied("profile_context_integrity_failed")
            receipt["profile_context"] = {
                "profile_id": profile[0],
                "revision_id": profile[1],
                "revision": profile[2],
                "row_version": profile[3],
                "ciphertext_sha256": profile[4],
                "selected_fields": profile[5]["fields"],
                "purpose": profile[5]["purpose"],
                "manifest_sha256": profile[6],
            }
        return receipt
