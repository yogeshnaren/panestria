"""Authenticated content-free project activity, without model or mutation routes."""

import json
from uuid import UUID

import psycopg
from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse

from panestria.api.auth import GoalApi, LoopbackDenied, authorized, authorized_snapshot, error_body
from panestria.api.db import DatabaseUnavailable, run_database
from panestria.api.event_stream import stream_events
from panestria.api.routes.goals import _api
from panestria.api.sessions import browser_wired
from panestria.contracts.activity import ActivityTimeline, ProjectActivity
from panestria.contracts.review_inbox import ReviewInbox
from panestria.contracts.storage_status import StorageStatus
from panestria.kernel.activity import project_activity
from panestria.kernel.errors import KernelDenied
from panestria.kernel.event_replay import EventReplay, parse_cursor
from panestria.kernel.review_inbox import review_inbox
from panestria.kernel.uow import UnitOfWork

router = APIRouter()


@router.get("/v1/activity/reviews", responses={200: {"model": ReviewInbox}})
async def reviews(
    request: Request, after: str | None = Query(None, max_length=45), limit: int = Query(16, ge=1, le=32)
) -> JSONResponse:
    return await run_database(_reviews, request, after, limit)


def _reviews(request: Request, after: str | None, limit: int) -> JSONResponse:
    try:
        with authorized_snapshot(request, _api(request)) as (c, actor):
            value = review_inbox(UnitOfWork(c), actor, after=after, limit=limit)
        return JSONResponse(value.model_dump(mode="json"), headers={"Cache-Control": "no-store"})
    except LoopbackDenied as exc:
        return JSONResponse(status_code=exc.status_code, content=error_body(exc.code))
    except KernelDenied as exc:
        return JSONResponse(status_code=404 if exc.code == "not_found" else 422, content=error_body(exc.code))
    except Exception:
        return JSONResponse(status_code=503, content=error_body("review_inbox_unavailable"))


@router.get("/v1/activity", responses={200: {"model": ProjectActivity}})
async def activity(
    request: Request, before: str | None = Query(None, max_length=41), limit: int = Query(16, ge=1, le=32)
) -> JSONResponse:
    return await run_database(_page, request, before, limit)


def _page(request: Request, before: str | None, limit: int) -> JSONResponse:
    try:
        with authorized_snapshot(request, _api(request)) as (c, actor):
            view = project_activity(UnitOfWork(c), actor, before=before, limit=limit)
        if getattr(request.app.state, "storage_observer", None) is not None:
            view = view.model_copy(update={"storage_available": True})
        return JSONResponse(content=view.model_dump(mode="json"), headers={"Cache-Control": "no-store"})
    except LoopbackDenied as exc:
        return JSONResponse(status_code=exc.status_code, content=error_body(exc.code))
    except KernelDenied as exc:
        return JSONResponse(status_code=404 if exc.code == "not_found" else 422, content=error_body(exc.code))
    except Exception:
        return JSONResponse(status_code=503, content=error_body("activity_unavailable"))


@router.get("/v1/activity/storage", responses={200: {"model": StorageStatus}})
async def storage_status(request: Request) -> JSONResponse:
    from panestria.resources.storage_status import StorageObserver

    try:
        api = _api(request)
        actor = await authorized(request, api)
        browser = getattr(request.app.state, "browser_access", None)
        # Any browser wiring, scoped or not, refuses unless this is the storage dashboard mode.
        if browser_wired(request) and not (
            getattr(request.app.state, "mission_storage_mode", False) is True
            and getattr(browser, "namespace", None) == "mission-storage"
        ):
            raise LoopbackDenied("storage_terminal_mode_only", 403)
        observer = getattr(request.app.state, "storage_observer", None)
        if isinstance(observer, StorageObserver):
            view = observer.view(actor)  # Cached memory / coalesced daemon; no disk I/O here.
        else:
            view = StorageStatus.model_validate_json(
                json.dumps(
                    {
                        "owner_id": actor.owner_id,
                        "project_id": actor.project_id,
                        "state": "NOT_CONFIGURED",
                        "reason": "not_configured",
                    }
                )
            )
        await authorized(request, api)
        return JSONResponse(view.model_dump(mode="json"), headers={"Cache-Control": "no-store"})
    except LoopbackDenied as exc:
        return JSONResponse(status_code=exc.status_code, content=error_body(exc.code))
    except Exception:
        return JSONResponse(status_code=503, content=error_body("storage_status_unavailable"))


@router.get("/v1/activity/goals/{goal_id}/events", response_model=None, responses={200: {"model": ActivityTimeline}})
async def timeline(
    goal_id: str, request: Request, after: str = Query("0", max_length=19)
) -> JSONResponse | StreamingResponse:
    try:
        if str(UUID(goal_id)) != goal_id:
            raise KernelDenied("invalid_goal_id")
        api = _api(request)
        if request.headers.get("accept") == "text/event-stream":
            return await stream_events(request, api, goal_id, after, metadata_only=True)
        return await run_database(_timeline, request, api, goal_id, after)
    except LoopbackDenied as exc:
        return JSONResponse(status_code=exc.status_code, content=error_body(exc.code))
    except KernelDenied as exc:
        return JSONResponse(status_code=404 if exc.code == "not_found" else 422, content=error_body(exc.code))
    except (ValueError, TypeError):
        return JSONResponse(status_code=422, content=error_body("invalid_timeline_request"))
    except (DatabaseUnavailable, psycopg.Error):
        return JSONResponse(status_code=503, content=error_body("activity_unavailable"))


def _timeline(request: Request, api: GoalApi, goal_id: str, after: str) -> JSONResponse:
    with authorized_snapshot(request, api) as (c, actor):
        cursor = parse_cursor(after)
        page = EventReplay().read(UnitOfWork(c), actor, goal_id, cursor, metadata_only=True)
    next_cursor = str(page.events[-1]["seq"]) if page.events else str(cursor)
    if page.resync:
        next_cursor = str(page.snapshot["cursor"])
    body = ActivityTimeline.model_validate_json(
        json.dumps(
            {
                "owner_id": actor.owner_id,
                "project_id": actor.project_id,
                "events": page.events,
                "snapshot": page.snapshot,
                "resync": page.resync,
                "next_cursor": next_cursor,
            }
        )
    )
    return JSONResponse(content=body.model_dump(mode="json"), headers={"Cache-Control": "no-store"})
