"""Agent threads: the overview, what waits for the owner, and the owner's orders and answers.

Only the owner's own session for the `agents` scope, or the command line's token, gets here. No agent has either.
A phone of the owner can have `reads`, never `changes`. It reads the database, and no program runs in its server.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal, TypeVar

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError

from panestria.api.auth import (
    LoopbackDenied,
    authorize,
    authorized,
    authorized_snapshot,
    error_body,
    no_input,
    read_capped_body,
    reauthorize_mutation,
)
from panestria.api.db import UNAVAILABLE, open_database, run_database, unavailable
from panestria.api.routes.goals import _api
from panestria.contracts.handover import Handover
from panestria.contracts.threads import (
    Changes,
    FleetView,
    NewOrder,
    NewThread,
    RequestDecision,
    StoredRequest,
    TakeChanges,
    TakenChanges,
    TakenThread,
    ThreadEntry,
    ThreadPage,
    ThreadSummary,
)
from panestria.execution.fleet import RUNNING, Fleet
from panestria.kernel import handover, threads
from panestria.kernel.errors import KernelDenied
from panestria.kernel.goals import Actor
from panestria.kernel.uow import UnitOfWork

reads, changes = APIRouter(), APIRouter()
Body = TypeVar("Body", bound=BaseModel)
THREADS = 200
WAITING = 100
ENTRIES = 50
PAGE_CHARS = 400_000  # Of JSON. One entry alone may have more.
_STATUS = {
    "not_found": 404,
    "unauthorized": 401,
    "csrf_denied": 403,
    "origin_denied": 403,
    "origin_required": 403,
    "invalid_thread_text": 422,
    "invalid_thread_order": 422,
    "agent_project_not_usable": 422,
}


def _fleet(request: Request) -> Fleet:
    fleet = getattr(request.app.state, "fleet", None)
    if not isinstance(fleet, Fleet):
        raise KernelDenied("not_found")
    return fleet


def _watched(request: Request) -> Fleet | None:
    """The fleet. None where the agents can only be looked at, and an error where there are none."""
    return None if getattr(request.app.state, "agents_watched", False) is True else _fleet(request)


def _takes(model: type[BaseModel]) -> dict[str, Any]:
    return {
        "requestBody": {"required": True, "content": {"application/json": {"schema": model.model_json_schema()}}},
    }


async def _answer(work: Callable[..., BaseModel], request: Request, *args: Any) -> JSONResponse:
    try:
        value = await run_database(work, request, *args)
        return JSONResponse(value.model_dump(mode="json"), headers={"Cache-Control": "no-store"})
    except LoopbackDenied as exc:
        return JSONResponse(status_code=exc.status_code, content=error_body(exc.code))
    except KernelDenied as exc:
        return JSONResponse(status_code=_STATUS.get(exc.code, 409), content=error_body(exc.code))
    except UNAVAILABLE as exc:
        unavailable(exc)
        return JSONResponse(status_code=503, content=error_body("database_unavailable", retryable=True))


class SlowFiles:
    """Reading or deleting a big folder can take minutes, all requests share a few threads, and the server refuses more
    than a few requests at once.

    So at most two of these run, and one for each agent's thread. The others wait without a thread of the server, and
    only as long as somebody waits for them. Otherwise nobody could stop an agent as long as they last.
    """

    def __init__(self) -> None:
        self._now: set[str] = set()

    async def answer(
        self, thread_id: str, request: Request, work: Callable[..., BaseModel], *args: Any
    ) -> JSONResponse:
        """Only for whoever is already known to be the owner."""
        thread_id = thread_id.lower()
        while len(self._now) == 2 or thread_id in self._now:
            await asyncio.sleep(0.1)
            if await request.is_disconnected():  # The page was closed, or asks again.
                return JSONResponse(status_code=499, content=None)
        self._now.add(thread_id)
        try:
            return await _answer(work, request, *args)
        finally:
            self._now.remove(thread_id)


async def _change(
    work: Callable[..., BaseModel], request: Request, model: type[Body], *args: Any, slowly: bool = False
) -> JSONResponse:
    try:
        await authorized(request, _api(request))  # A stranger is refused before the body arrives.
    except LoopbackDenied as exc:
        return JSONResponse(status_code=exc.status_code, content=error_body(exc.code))
    raw = await read_capped_body(request)
    if isinstance(raw, JSONResponse):
        return raw
    try:
        body = model.model_validate_json(raw)
    except ValidationError:
        return JSONResponse(status_code=422, content=error_body("invalid_request"))
    if slowly:
        slow: SlowFiles = request.app.state.slow_files
        return await slow.answer(args[0], request, work, body, *args)
    return await _answer(work, request, body, *args)


def _write(request: Request, work: Callable[[UnitOfWork, Actor], Any]) -> Any:
    """One change. The session is checked in the same transaction, so a logout before it wins."""
    api = _api(request)
    with open_database(api.database_url) as connection:
        found = work(UnitOfWork(connection), Actor(api.owner_id, api.project_id))
        reauthorize_mutation(request, api, connection)
    return found


@reads.get("/v1/agents", responses={200: {"model": FleetView}})
async def overview(request: Request) -> JSONResponse:
    return await _answer(_overview, request)


def _overview(request: Request) -> FleetView:
    with authorized_snapshot(request, _api(request)) as (connection, actor):
        fleet, uow = _watched(request), UnitOfWork(connection)
        found = threads.threads(uow, actor, limit=THREADS + 1)
        waiting = threads.waiting_requests(uow, actor, limit=WAITING + 1)
        running, may_run = threads.programs(uow, actor)
        handed_over = handover.waiting(uow, actor) if fleet is not None else []
    said = {} if fleet is None else fleet.said()
    return FleetView(
        owner_id=actor.owner_id,
        project_id=actor.project_id,
        observed_at=datetime.now(UTC),
        running=running,
        may_run=may_run,
        running_limit=RUNNING if fleet is None else fleet.limit,
        agents=() if fleet is None else fleet.agents(),
        threads=tuple(found[:THREADS]),
        more_threads=len(found) > THREADS,
        said=tuple(said[thread.id] for thread in found[:THREADS] if thread.id in said),
        waiting=tuple(waiting[:WAITING]),
        more_waiting=len(waiting) > WAITING,
        handed_over=tuple(handed_over),
    )


@reads.get("/v1/agents/threads/{thread_id}", responses={200: {"model": ThreadPage}})
async def thread(
    thread_id: str, request: Request, before: int | None = Query(None, ge=1, le=2**63 - 1)
) -> JSONResponse:
    return await _answer(_thread, request, thread_id, before)


def _thread(request: Request, thread_id: str, before: int | None = None) -> ThreadPage:
    with authorized_snapshot(request, _api(request)) as (connection, actor):
        fleet, uow = _watched(request), UnitOfWork(connection)
        summary = threads.thread(uow, actor, thread_id)
        begun = threads.has_begun(uow, actor, thread_id)
        end = summary.events if before is None else min(before - 1, summary.events)
        first = max(0, end - ENTRIES)
        entries = threads.history(uow, actor, thread_id, after=first, limit=end - first) if end else []
        waiting = threads.waiting_orders(uow, actor, thread_id)
    kept: list[ThreadEntry] = []
    size = 0
    for entry in reversed(entries):
        size += len(entry.model_dump_json())
        if kept and size > PAGE_CHARS:
            break
        kept.append(entry)
    files: Literal["HERE", "PART", "GONE"] | None = None if fleet is None else fleet.files(summary.id)
    if begun and fleet is not None:
        files = files or "GONE"
    elif files:
        files = "HERE"  # Without a conversation, a new start makes a new copy.
    return ThreadPage(
        owner_id=actor.owner_id,
        project_id=actor.project_id,
        thread=summary,
        entries=tuple(reversed(kept)),
        before=kept[-1].seq if kept and kept[-1].seq > 1 else None,
        waiting_orders=tuple(waiting),
        files=files,
    )


@reads.get("/v1/agents/requests/{request_id}", responses={200: {"model": StoredRequest}})
async def asked(request_id: str, request: Request) -> JSONResponse:
    return await _answer(_asked, request, request_id)


def _asked(request: Request, request_id: str) -> StoredRequest:
    with authorized_snapshot(request, _api(request)) as (connection, actor):
        _watched(request)
        return threads.request(UnitOfWork(connection), actor, request_id)


@changes.post("/v1/agents/threads", responses={200: {"model": TakenThread}}, openapi_extra=_takes(NewThread))
async def create(request: Request) -> JSONResponse:
    return await _change(_create, request, NewThread)


def _create(request: Request, body: NewThread) -> TakenThread:
    project = _fleet(request).project(body.folder)  # A thread for a wrong one would stay, and never start.

    def work(uow: UnitOfWork, actor: Actor) -> ThreadSummary:
        thread_id = threads.create(
            uow, actor, agent=body.agent, title=body.title, folder=project.folder, thread_id=body.thread_id
        )
        if body.handover_id is not None:
            handover.take(uow, actor, body.handover_id, thread_id)
        return threads.thread(uow, actor, thread_id)

    summary: ThreadSummary = _write(request, work)
    return TakenThread(**dict(summary), open_changes=project.open_changes, more_changes=project.more_changes)


# With the changes, because a phone does not see them.
@changes.get("/v1/agents/handovers/{handover_id}", responses={200: {"model": Handover}})
async def handed_over(handover_id: str, request: Request) -> JSONResponse:
    """Work that the Claude desktop app proposes, as the owner gets it into the field for new work."""
    return await _answer(_handed_over, request, handover_id)


def _handed_over(request: Request, handover_id: str) -> Handover:
    _fleet(request)
    with authorized_snapshot(request, _api(request)) as (connection, actor):
        return handover.read(UnitOfWork(connection), actor, handover_id)


@changes.post("/v1/agents/handovers/{handover_id}/remove", responses={200: {"model": FleetView}})
async def remove_handed_over(handover_id: str, request: Request) -> JSONResponse:
    try:
        await authorized(request, _api(request))
    except LoopbackDenied as exc:
        return JSONResponse(status_code=exc.status_code, content=error_body(exc.code))
    await no_input(request)
    return await _answer(_remove_handed_over, request, handover_id)


def _remove_handed_over(request: Request, handover_id: str) -> FleetView:
    _fleet(request)  # Only where work can be started too.
    _write(request, lambda uow, actor: handover.remove(uow, actor, handover_id))
    return _overview(request)


@changes.post("/v1/agents/threads/{thread_id}/run", responses={200: {"model": ThreadSummary}})
async def run(thread_id: str, request: Request) -> JSONResponse:
    """Start the agent's program for this thread, or a new one that continues it."""
    try:
        await authorized(request, _api(request))
    except LoopbackDenied as exc:
        return JSONResponse(status_code=exc.status_code, content=error_body(exc.code))
    await no_input(request)
    return await _answer(_run, request, thread_id)


def _run(request: Request, thread_id: str) -> ThreadSummary:
    fleet = _fleet(request)
    _write(request, lambda uow, actor: threads.thread(uow, actor, thread_id))
    fleet.run(thread_id)
    return _summary(request, thread_id)


@changes.post("/v1/agents/threads/{thread_id}/delete-files", responses={200: {"model": ThreadSummary}})
async def delete_files(thread_id: str, request: Request) -> JSONResponse:
    """Delete the copy of the project that this thread worked in, and what its agent kept. The history stays."""
    try:
        await authorized(request, _api(request))
    except LoopbackDenied as exc:
        return JSONResponse(status_code=exc.status_code, content=error_body(exc.code))
    await no_input(request)
    slow: SlowFiles = request.app.state.slow_files
    return await slow.answer(thread_id, request, _delete_files, thread_id)


def _delete_files(request: Request, thread_id: str) -> ThreadSummary:
    fleet = _fleet(request)
    _write(request, lambda uow, actor: threads.thread(uow, actor, thread_id))
    fleet.delete_files(thread_id)
    return _summary(request, thread_id)


# With the changes, because only the server that has the copies can look at them. A phone cannot.
@changes.get("/v1/agents/threads/{thread_id}/changes", responses={200: {"model": Changes}})
async def look(thread_id: str, request: Request) -> JSONResponse:
    """What this agent changed in its copy of the project. It reads the copy now, which can take some seconds."""
    try:
        await authorized(request, _api(request))  # A stranger does not even wait with the others.
    except LoopbackDenied as exc:
        return JSONResponse(status_code=exc.status_code, content=error_body(exc.code))
    slow: SlowFiles = request.app.state.slow_files
    return await slow.answer(thread_id, request, _look, thread_id)


def _look(request: Request, thread_id: str) -> Changes:
    with authorized_snapshot(request, _api(request)) as (connection, actor):
        thread = threads.thread(UnitOfWork(connection), actor, thread_id)
    found = _fleet(request).changes(thread.id)
    authorize(request, _api(request))  # The session can have ended while it read.
    return found


@changes.post(
    "/v1/agents/threads/{thread_id}/take-changes",
    responses={200: {"model": TakenChanges}},
    openapi_extra=_takes(TakeChanges),
)
async def take_changes(thread_id: str, request: Request) -> JSONResponse:
    """A new branch in the owner's project with exactly these changes. No file in the owner's folder changes."""
    return await _change(_take_changes, request, TakeChanges, thread_id, slowly=True)


def _take_changes(request: Request, body: TakeChanges, thread_id: str) -> TakenChanges:
    fleet = _fleet(request)
    thread: ThreadSummary = _write(request, lambda uow, actor: threads.thread(uow, actor, thread_id))
    return fleet.take_changes(thread.id, body.tree)


@changes.post(
    "/v1/agents/threads/{thread_id}/orders", responses={200: {"model": ThreadSummary}}, openapi_extra=_takes(NewOrder)
)
async def order(thread_id: str, request: Request) -> JSONResponse:
    return await _change(_order, request, NewOrder, thread_id)


def _order(request: Request, body: NewOrder, thread_id: str) -> ThreadSummary:
    fleet = _fleet(request)
    _write(
        request,
        lambda uow, actor: threads.order(uow, actor, thread_id, order_id=body.order_id, kind=body.kind, text=body.text),
    )
    fleet.wake(thread_id)
    return _summary(request, thread_id)


@changes.post(
    "/v1/agents/requests/{request_id}/decision",
    responses={200: {"model": ThreadSummary}},
    openapi_extra=_takes(RequestDecision),
)
async def decide(request_id: str, request: Request) -> JSONResponse:
    return await _change(_decide, request, RequestDecision, request_id)


def _decide(request: Request, body: RequestDecision, request_id: str) -> ThreadSummary:
    fleet = _fleet(request)
    thread_id: str = _write(
        request, lambda uow, actor: threads.decide(uow, actor, request_id, sha256=body.sha256, allow=body.allow)
    )
    fleet.wake(thread_id)
    return _summary(request, thread_id)


def _summary(request: Request, thread_id: str) -> ThreadSummary:
    with authorized_snapshot(request, _api(request)) as (connection, actor):
        return threads.thread(UnitOfWork(connection), actor, thread_id)
