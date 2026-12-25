"""The answers for what no route answers itself: always the shared error envelope, never a framework's own text.

- An address or a method that does not exist: 404 or 405.
- A value that PostgreSQL refuses, such as an identifier that is not one: 422.
- A database that is down, full or too slow: 503, and the same request may succeed later (``retryable``).
- Anything else is a fault of this program: 500 without details, and one line in the log with the same
  ``correlation_id`` (``failure_log.py``).
"""

from __future__ import annotations

import psycopg
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect

from panestria.api.auth import error_body
from panestria.api.db import UNAVAILABLE, DatabaseUnavailable, unavailable
from panestria.api.failure_log import report, report_repeated
from panestria.api.security import _SECURITY_HEADERS

_HTTP_CODES = {404: "not_found", 405: "method_not_allowed"}


async def _refused(request: Request, exc: Exception) -> JSONResponse:
    del request
    assert isinstance(exc, HTTPException)
    code = _HTTP_CODES.get(exc.status_code, "invalid_request" if exc.status_code < 500 else "internal_error")
    return JSONResponse(status_code=exc.status_code, content=error_body(code), headers=exc.headers)


async def _gone(request: Request, exc: Exception) -> JSONResponse:
    del request, exc  # The client left before its body was complete. Nobody reads this, and nothing is wrong here.
    return JSONResponse(status_code=400, content=error_body("invalid_request"))


async def _database(request: Request, exc: Exception) -> JSONResponse:
    if isinstance(exc, UNAVAILABLE):
        unavailable(exc)
        return JSONResponse(status_code=503, content=error_body("database_unavailable"))
    if isinstance(exc, psycopg.DataError):
        report_repeated("database_refused_value", exc)
        return JSONResponse(status_code=422, content=error_body("invalid_request"))
    return await _unexpected(request, exc)


def _route(request: Request) -> str | None:
    """The address with names in place of its identifiers, as the route declares it. None if no route was reached."""
    if "route" not in request.scope:
        return None
    path = str(request.scope["path"])
    for name, value in request.path_params.items():
        path = path.replace(str(value), f"{{{name}}}")
    return path


async def _unexpected(request: Request, exc: Exception) -> JSONResponse:
    body = error_body("internal_error")
    report("internal_error", exc, correlation_id=body["correlation_id"], method=request.method, route=_route(request))
    # This answer is given outside every middleware, so it brings the headers that they add to all others.
    return JSONResponse(status_code=500, content=body, headers=_SECURITY_HEADERS)


def answer_errors(app: FastAPI) -> None:
    app.add_exception_handler(HTTPException, _refused)
    app.add_exception_handler(ClientDisconnect, _gone)
    app.add_exception_handler(DatabaseUnavailable, _database)
    app.add_exception_handler(psycopg.Error, _database)
    app.add_exception_handler(Exception, _unexpected)
