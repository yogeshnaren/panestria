"""The two addresses for the Claude desktop app's extension: hand over work, and see what became of it.

They take the extension's own key and nothing else, and no other address takes that key. So whoever has it can neither
start an agent nor answer one.
"""

from __future__ import annotations

import hmac
import re
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from panestria.api.auth import LoopbackDenied, error_body, read_capped_body
from panestria.api.db import UNAVAILABLE, open_database, run_database, unavailable
from panestria.api.routes.goals import _api
from panestria.config_local import LocalApplicationRejected, read_private
from panestria.contracts.handover import HandoverList, NewHandover
from panestria.kernel import handover
from panestria.kernel.errors import KernelDenied
from panestria.kernel.goals import Actor
from panestria.kernel.uow import UnitOfWork

router = APIRouter()
NEWEST = 20
_STATUS = {"not_found": 404, "invalid_thread_text": 422}


def _admit(request: Request) -> Actor:
    """The key is read each time, so that `panestria claude-desktop add` and `remove` count at once."""
    if "origin" in request.headers or "cookie" in request.headers:
        raise LoopbackDenied("origin_denied", 403)  # A browser has nothing to do here.
    place = getattr(request.app.state, "handover_key", None)
    try:
        key = read_private(place, 256).decode("ascii").strip() if isinstance(place, Path) else ""
    except (LocalApplicationRejected, UnicodeDecodeError):
        key = ""
    supplied = request.headers.get("authorization", "")
    if re.fullmatch(r"[A-Za-z0-9_-]{32,128}", key) is None or not hmac.compare_digest(
        supplied.encode(), f"Bearer {key}".encode()
    ):
        raise LoopbackDenied("unauthorized", 401)
    api = _api(request)
    return Actor(api.owner_id, api.project_id)


def _list(request: Request, new: NewHandover | None = None) -> HandoverList:
    actor = _admit(request)
    with open_database(_api(request).database_url) as connection:
        uow = UnitOfWork(connection)
        if new is not None:
            handover.offer(uow, actor, new)
        found = handover.newest(uow, actor, limit=NEWEST + 1)
    return HandoverList(handed_over=tuple(found[:NEWEST]), more=len(found) > NEWEST)


async def _answer(request: Request, new: NewHandover | None = None) -> JSONResponse:
    try:
        found = await run_database(_list, request, new)
        return JSONResponse(found.model_dump(mode="json"), headers={"Cache-Control": "no-store"})
    except LoopbackDenied as exc:
        return JSONResponse(status_code=exc.status_code, content=error_body(exc.code))
    except KernelDenied as exc:
        return JSONResponse(status_code=_STATUS.get(exc.code, 409), content=error_body(exc.code))
    except UNAVAILABLE as exc:
        unavailable(exc)
        return JSONResponse(status_code=503, content=error_body("database_unavailable", retryable=True))


@router.get("/v1/handover", responses={200: {"model": HandoverList}})
async def handed_over(request: Request) -> JSONResponse:
    return await _answer(request)


@router.post(
    "/v1/handover",
    responses={200: {"model": HandoverList}},
    openapi_extra={
        "requestBody": {"required": True, "content": {"application/json": {"schema": NewHandover.model_json_schema()}}}
    },
)
async def hand_over(request: Request) -> JSONResponse:
    """The work waits on the owner's page. The answer is the list, with this work in it."""
    try:
        _admit(request)  # A stranger is refused before the body arrives.
    except LoopbackDenied as exc:
        return JSONResponse(status_code=exc.status_code, content=error_body(exc.code))
    raw = await read_capped_body(request)
    if isinstance(raw, JSONResponse):
        return raw
    try:
        new = NewHandover.model_validate_json(raw)
    except ValidationError:
        return JSONResponse(status_code=422, content=error_body("invalid_request"))
    return await _answer(request, new)
