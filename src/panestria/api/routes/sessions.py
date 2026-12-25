"""CLI issues a one-use code; same-origin browser receives an HttpOnly cookie."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from panestria.api.auth import LoopbackDenied, authorize, error_body, no_input, read_capped_body
from panestria.api.db import UNAVAILABLE, open_database, run_database, unavailable
from panestria.api.routes.goals import _api
from panestria.api.sessions import BrowserAccess, selected_access
from panestria.kernel.errors import KernelDenied
from panestria.kernel.goals import Actor
from panestria.kernel.uow import UnitOfWork

router = APIRouter()


class PairBody(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    code: str = Field(pattern=r"^([0-9A-F]{8}|[0-9A-F]{32})$")


def _access(request: Request) -> BrowserAccess:
    access = selected_access(request)
    if not isinstance(access, BrowserAccess):
        raise LoopbackDenied("not_configured", 503)
    return access


@router.post("/v1/session/code", dependencies=[Depends(no_input)])
def issue_code(request: Request) -> JSONResponse:
    try:
        api, access = _api(request), _access(request)
        if "origin" in request.headers or request.cookies.get(access.cookie_name):
            raise LoopbackDenied("cli_auth_required", 403)
        actor = authorize(request, api)
        with open_database(api.database_url) as connection:
            code = access.service.issue_pairing_code(UnitOfWork(connection), actor)
        return JSONResponse(content={"code": code, "expires_in_seconds": 120})
    except LoopbackDenied as exc:
        return JSONResponse(status_code=exc.status_code, content=error_body(exc.code))
    except UNAVAILABLE as exc:
        unavailable(exc)
        return JSONResponse(status_code=503, content=error_body("database_unavailable"))
    except KernelDenied as exc:
        return JSONResponse(status_code=403, content=error_body(exc.code))


@router.post("/v1/session/pair")
async def pair(request: Request) -> JSONResponse:
    try:
        api, access = _api(request), _access(request)
        access.validate_origin(request, mutation=True)
        raw = await read_capped_body(request)
        if isinstance(raw, JSONResponse):
            return raw
        document = PairBody.model_validate_json(raw)
    except (ValidationError, json.JSONDecodeError):
        return JSONResponse(status_code=422, content=error_body("invalid_pairing_request"))
    except LoopbackDenied as exc:
        return JSONResponse(status_code=exc.status_code, content=error_body(exc.code))
    except KernelDenied as exc:
        return JSONResponse(status_code=403, content=error_body(exc.code))
    return await run_database(_pair, request, access, Actor(api.owner_id, api.project_id), document.code)


def _pair(request: Request, access: BrowserAccess, actor: Actor, code: str) -> JSONResponse:
    try:
        with open_database(access.database_url) as connection:
            tokens = access.service.pair(UnitOfWork(connection), actor, code, session_seconds=access.session_seconds)
    except KernelDenied as exc:
        return JSONResponse(status_code=401, content=error_body(exc.code))
    except UNAVAILABLE as exc:
        unavailable(exc)
        return JSONResponse(status_code=503, content=error_body("database_unavailable"))
    request.state.session = tokens.token  # ``BrowserSecurity`` gives it its own budget from its first request on.
    response = JSONResponse(
        content={
            "session_id": tokens.session_id,
            "csrf_token": tokens.csrf,
            "expires_at": tokens.expires_at.isoformat(),
        }
    )
    # Remove the legacy path to avoid two same-name cookies on /v1 requests.
    response.delete_cookie(access.cookie_name, path="/v1", httponly=True, secure=access.secure, samesite="strict")
    response.set_cookie(
        access.cookie_name,
        tokens.token,
        max_age=access.session_seconds,
        httponly=True,
        secure=access.secure,
        samesite="strict",
        path="/",
    )
    return response


@router.post("/v1/session/logout", dependencies=[Depends(no_input)])
def logout(request: Request) -> JSONResponse:
    try:
        api, access = _api(request), _access(request)
        access.validate_origin(request, mutation=True)
        with open_database(api.database_url) as connection:
            access.service.revoke(
                UnitOfWork(connection),
                Actor(api.owner_id, api.project_id),
                request.cookies.get(access.cookie_name, ""),
                request.headers.get("x-panestria-csrf", ""),
            )
    except LoopbackDenied as exc:
        return JSONResponse(status_code=exc.status_code, content=error_body(exc.code))
    except KernelDenied as exc:
        return JSONResponse(status_code=403, content=error_body(exc.code))
    except UNAVAILABLE as exc:
        unavailable(exc)
        return JSONResponse(status_code=503, content=error_body("database_unavailable"))
    response = JSONResponse(content={"state": "REVOKED"})
    response.delete_cookie(access.cookie_name, path="/", httponly=True, secure=access.secure, samesite="strict")
    response.delete_cookie(access.cookie_name, path="/v1", httponly=True, secure=access.secure, samesite="strict")
    return response


# The same three routes under /v1/session/{scope} on an app with several session
# scopes; each copy is mounted with that scope's AcceptScopes dependency.
scoped_router = APIRouter()
scoped_router.add_api_route("/code", issue_code, methods=["POST"], dependencies=[Depends(no_input)])
scoped_router.add_api_route("/pair", pair, methods=["POST"])
scoped_router.add_api_route("/logout", logout, methods=["POST"], dependencies=[Depends(no_input)])
