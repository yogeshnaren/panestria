"""Canonical memory surfaces reuse scoped transactions and exact owner review."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import asdict
from typing import TypeVar
from uuid import UUID

import psycopg
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError

from panestria.api.auth import LoopbackDenied, error_body, read_capped_body
from panestria.api.db import UNAVAILABLE, DatabaseUnavailable, open_database, unavailable
from panestria.api.routes.ask import _configured, _status, _transaction
from panestria.api.routes.memory import Correction, ReviewDecision, Suppression
from panestria.contracts.classification import resolve_classification
from panestria.contracts.memory import MemorySubmissionV2
from panestria.kernel.errors import KernelDenied
from panestria.kernel.goals import Actor
from panestria.kernel.uow import UnitOfWork
from panestria.memory.canonical import CanonicalMemoryView
from panestria.memory.purge import PATIENCE_SECONDS, MemoryPurge, remove_old_copies
from panestria.memory.reclassification import ReclassificationService
from panestria.memory.service import MemoryService

router = APIRouter(prefix="/v2")
_SERVICE, _VIEW, _REVIEWS, _PURGE = MemoryService(), CanonicalMemoryView(), ReclassificationService(), MemoryPurge()
M = TypeVar("M", bound=BaseModel)


class CorrectionV2(Correction):
    document: MemorySubmissionV2


async def _read(request: Request, operation: Callable[[UnitOfWork, Actor], dict[str, object]]) -> JSONResponse:
    try:
        api, _ask, actor = await _configured(request)
        result = await asyncio.to_thread(_transaction, request, api, lambda u: operation(u, actor))
        return JSONResponse(status_code=200, content={"schema_version": 2, **result})
    except LoopbackDenied as exc:
        return JSONResponse(status_code=exc.status_code, content=error_body(exc.code))
    except KernelDenied as exc:
        return JSONResponse(status_code=_status(exc.code), content=error_body(exc.code))
    except DatabaseUnavailable:
        return JSONResponse(status_code=503, content=error_body("database_unavailable"))


async def _write(
    request: Request,
    model: type[M],
    operation: Callable[[UnitOfWork, Actor, M], dict[str, object]],
    *,
    status: int = 201,
    afterwards: Callable[[str, Actor, dict[str, object]], dict[str, object]] | None = None,
) -> JSONResponse:
    """``afterwards`` gets the address of the database and the result when that is saved, and gives the answer."""
    try:
        api, _ask, actor = await _configured(request)
        raw = await read_capped_body(request)
        if isinstance(raw, JSONResponse):
            return raw
        document = model.model_validate_json(raw)
        result = await asyncio.to_thread(_transaction, request, api, lambda u: operation(u, actor, document))
        if afterwards is not None:
            result = await asyncio.to_thread(afterwards, api.database_url, actor, result)
        return JSONResponse(status_code=status, content={"schema_version": 2, **result})
    except ValidationError:
        return JSONResponse(status_code=422, content=error_body("invalid_memory_v2"))
    except LoopbackDenied as exc:
        return JSONResponse(status_code=exc.status_code, content=error_body(exc.code))
    except KernelDenied as exc:
        return JSONResponse(status_code=_status(exc.code), content=error_body(exc.code))
    except DatabaseUnavailable:
        return JSONResponse(status_code=503, content=error_body("database_unavailable"))


@router.post("/memory")
async def add_memory(request: Request) -> JSONResponse:
    return await _write(request, MemorySubmissionV2, lambda u, a, d: asdict(_SERVICE.add(u, a, d)))


@router.get("/memory")
async def list_memory(request: Request, item_id: str = "", before: str | None = None, limit: int = 20) -> JSONResponse:
    """The newest texts first, forgotten ones included. ``item_id`` may be the beginning of one."""
    return await _read(
        request,
        lambda u, a: _VIEW.page(u, a, item_id=item_id, before=before, limit=limit).model_dump(mode="json"),
    )


@router.get("/memory/search")
async def search_memory(request: Request, q: str, limit: int = 10) -> JSONResponse:
    return await _read(request, lambda u, a: {"hits": _VIEW.search(u, a, q, limit=limit)})


@router.get("/memory/{item_id}")
async def memory_history(
    item_id: UUID, request: Request, after_revision: int = 0, include_text: bool = False
) -> JSONResponse:
    """The texts of a forgotten memory only with ``include_text``."""
    return await _read(
        request,
        lambda u, a: _VIEW.history(u, a, str(item_id), after_revision=after_revision, include_text=include_text),
    )


@router.post("/memory/{item_id}/correct")
async def correct_memory(item_id: UUID, request: Request) -> JSONResponse:
    return await _write(
        request,
        CorrectionV2,
        lambda u, a, d: asdict(
            _SERVICE.correct(u, a, str(item_id), d.expected_version, d.document, review_id=d.review_id)
        ),
    )


@router.post("/memory/{item_id}/privacy-review")
async def propose_review(item_id: UUID, request: Request) -> JSONResponse:
    def propose(uow: UnitOfWork, actor: Actor, document: CorrectionV2) -> dict[str, object]:
        if document.review_id is not None:
            raise KernelDenied("invalid_memory_review")
        result = _REVIEWS.propose(uow, actor, str(item_id), document.expected_version, document.document)
        original = result["old_label"]
        effective = resolve_classification(original).effective
        if effective is None:
            raise KernelDenied("classification_corrupt")
        return {**result, "old_label": effective, "original_label": original}

    return await _write(request, CorrectionV2, propose)


@router.post("/memory-reviews/{review_id}/decision")
async def decide_review(review_id: UUID, request: Request) -> JSONResponse:
    return await _write(
        request,
        ReviewDecision,
        lambda u, a, d: {
            "review_id": str(review_id),
            "state": _REVIEWS.decide(u, a, str(review_id), d.effect_digest, d.decision),
        },
        status=200,
    )


@router.post("/memory/{item_id}/suppress")
async def suppress_memory(item_id: UUID, request: Request) -> JSONResponse:
    return await _write(
        request,
        Suppression,
        lambda u, a, d: {
            "item_id": str(item_id),
            "row_version": _SERVICE.suppress(u, a, str(item_id), d.expected_version),
            "state": "SUPPRESSED",
        },
        status=200,
    )


@router.post("/memory/{item_id}/unsuppress")
async def unsuppress_memory(item_id: UUID, request: Request) -> JSONResponse:
    return await _write(
        request,
        Suppression,
        lambda u, a, d: {
            "item_id": str(item_id),
            "row_version": _SERVICE.unsuppress(u, a, str(item_id), d.expected_version),
            "state": "ACTIVE",
        },
        status=200,
    )


@router.get("/memory/{item_id}/purge")
async def preview_purge(item_id: UUID, request: Request) -> JSONResponse:
    """What a purge would delete with this memory. For one that is purged, what it has deleted."""
    return await _read(request, lambda u, a: _PURGE.preview(u, a, str(item_id)))


class Purge(Suppression):
    rewrite: bool = False


@router.post("/memory/{item_id}/purge")
async def purge_memory(item_id: UUID, request: Request) -> JSONResponse:
    """Irreversible. While the state is PURGING, a repetition goes on with the work. After it, it only tries again to
    remove old copies."""
    rewrite = False

    def begin(uow: UnitOfWork, actor: Actor, document: Purge) -> dict[str, object]:
        nonlocal rewrite
        rewrite = document.rewrite
        _PURGE.begin(uow, actor, str(item_id), document.expected_version)
        return {}

    return await _write(
        request,
        Purge,
        begin,
        status=200,
        afterwards=lambda url, actor, _: _purge(url, actor, str(item_id), rewrite=rewrite),
    )


def _purge(database_url: str, actor: Actor, item_id: str, *, rewrite: bool = False) -> dict[str, object]:
    try:
        with open_database(database_url, patience=PATIENCE_SECONDS) as connection:
            result = _PURGE.purge(connection, actor, item_id, 0)  # It has begun, so the version is checked.
    except UNAVAILABLE as exc:
        raise unavailable(exc) from None
    if result["state"] != "PURGED":
        return {**result, "old_copies_removed": False, "old_copies_reason": None}
    try:
        with open_database(database_url, patience=PATIENCE_SECONDS) as connection:
            left = remove_old_copies(connection, rewrite=rewrite)
    except (DatabaseUnavailable, psycopg.Error):
        left = "failed"  # The purge itself is saved, and has to be reported.
    return {**result, "old_copies_removed": left is None, "old_copies_reason": left}
