"""Opt-in local plan staging; same-transaction session, project and policy fences."""

import asyncio
from typing import Any

import psycopg
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from panestria.api.auth import (
    NOT_COMMITTED,
    GoalApi,
    LoopbackDenied,
    authorize,
    error_body,
    read_capped_body,
    reauthorize_mutation,
)
from panestria.api.db import UNAVAILABLE, may_pass, open_database, unavailable
from panestria.contracts.acceptance import ContractRejected
from panestria.contracts.build_intake import BuildPlanAcceptance, BuildPlanStagingView, BuildPlanSubmission
from panestria.execution.build_intake import BuildIntakeService
from panestria.kernel.errors import KernelDenied
from panestria.kernel.repositories.policy import lock_project
from panestria.kernel.uow import UnitOfWork

router = APIRouter()
_REJECTION_HEADER = {
    "description": "Present only after confirmed pre-commit rejection/rollback; absence preserves uncertainty.",
    "schema": {"type": "string", "enum": ["NOT_COMMITTED"]},
}
_FAILURE_RESPONSES: dict[int | str, dict[str, Any]] = {
    409: {
        "description": "Canonical refusal; commit status is unknown unless explicitly marked.",
        "headers": {"X-Panestria-Mutation": _REJECTION_HEADER},
    },
    422: {
        "description": "Invalid document; only explicit NOT_COMMITTED permits correction without recovery.",
        "headers": {"X-Panestria-Mutation": _REJECTION_HEADER},
    },
}


def _failure(code: str, status: int, known_not_committed: bool = False, *, retryable: bool = False) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content=error_body(code, retryable=retryable),
        headers=NOT_COMMITTED if known_not_committed else {},
    )


@router.post(
    "/v1/mission/build/plans",
    responses={200: {"model": BuildPlanStagingView}, **_FAILURE_RESPONSES},
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": BuildPlanSubmission.model_json_schema()}},
        }
    },
)
async def stage_plan(request: Request) -> JSONResponse:
    raw = await read_capped_body(request)
    if isinstance(raw, JSONResponse):
        raw.headers.update(NOT_COMMITTED)
        return raw
    try:
        body = BuildPlanSubmission.model_validate_json(raw)
    except ValidationError:
        return _failure("invalid_public_plan", 422, True)
    return await asyncio.to_thread(_operation, request, None, body)


@router.get("/v1/mission/build/plans/{plan_id}", responses={200: {"model": BuildPlanStagingView}})
async def inspect_plan(plan_id: str, request: Request) -> JSONResponse:
    return await asyncio.to_thread(_operation, request, plan_id, None)


@router.post(
    "/v1/mission/build/plans/{plan_id}/accept",
    responses={200: {"model": BuildPlanStagingView}, **_FAILURE_RESPONSES},
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": BuildPlanAcceptance.model_json_schema()}},
        }
    },
)
async def accept_plan(plan_id: str, request: Request) -> JSONResponse:
    service = getattr(request.app.state, "build_intake", None)
    if not isinstance(service, BuildIntakeService) or not service.allow_acceptance:
        return _failure("not_found", 404, True)
    raw = await read_capped_body(request)
    if isinstance(raw, JSONResponse):
        raw.headers.update(NOT_COMMITTED)
        return raw
    try:
        body = BuildPlanAcceptance.model_validate_json(raw)
    except ValidationError:
        return _failure("invalid_plan_acceptance", 422, True)
    return await asyncio.to_thread(_operation, request, plan_id, None, body)


def _operation(
    request: Request,
    identifier: str | None,
    body: BuildPlanSubmission | None,
    acceptance: BuildPlanAcceptance | None = None,
) -> JSONResponse:
    # Whoever is refused before the transaction has written nothing. A request that only reads never does.
    known_not_committed = body is not None or acceptance is not None
    try:
        api, service = getattr(request.app.state, "goal_api", None), getattr(request.app.state, "build_intake", None)
        if not isinstance(api, GoalApi) or not isinstance(service, BuildIntakeService):
            raise KernelDenied("not_found")
        actor = authorize(request, api)
        if body is not None or acceptance is not None:
            with open_database(api.database_url) as connection:
                known_not_committed = False
                uow = UnitOfWork(connection)
                try:
                    lock_project(uow, actor)
                    reauthorize_mutation(request, api, connection)
                    if body is not None:
                        identifier = service.stage(uow, actor, body)
                    elif acceptance is not None and identifier is not None:
                        identifier = service.accept(uow, actor, identifier, acceptance)
                    else:
                        raise KernelDenied("not_found")
                    reauthorize_mutation(request, api, connection)
                except (KernelDenied, ValueError, ContractRejected, psycopg.DataError):
                    # Mark only an acknowledged rollback before COMMIT. Lost
                    # COMMIT acknowledgments and later inspection failures do
                    # not enter this block and must remain uncertain.
                    connection.rollback()
                    known_not_committed = True
                    raise
        if identifier is None:
            raise KernelDenied("not_found")
        with open_database(api.database_url) as connection:
            value = service.inspect(UnitOfWork(connection), actor, identifier)
            connection.rollback()  # Protected inspection never commits observation writes.
        if acceptance is not None:
            value = value.model_copy(update={"operation": "PLAN_ACCEPTED_NO_EXECUTION"})
        authorize(request, api)
        return JSONResponse(value.model_dump(mode="json"), headers={"Cache-Control": "no-store"})
    except LoopbackDenied as exc:
        return _failure(exc.code, exc.status_code, known_not_committed and exc.status_code < 500)
    except KernelDenied as exc:
        status = (
            401
            if exc.code == "unauthorized"
            else 403
            if exc.code in {"csrf_denied", "origin_denied", "origin_required"}
            else 404
            if exc.code == "not_found"
            else 409
        )
        return _failure(exc.code, status, known_not_committed)
    except (ValueError, ValidationError, ContractRejected, psycopg.DataError):
        return _failure("invalid_public_plan", 422, known_not_committed)
    except (*UNAVAILABLE, OSError) as exc:
        unavailable(exc, "build_intake_unavailable")
        return _failure("build_intake_unavailable", 503, retryable=may_pass(exc))
