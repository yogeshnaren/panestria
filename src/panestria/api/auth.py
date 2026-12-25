"""Loopback bearer checks. A browser Origin is not a CLI call."""

from __future__ import annotations

import hmac
import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import psycopg
from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.types import Scope

from panestria.api.db import UNAVAILABLE, DatabaseUnavailable, open_database, run_database, unavailable
from panestria.api.sessions import BrowserAccess, holds_other_scope, selected_access
from panestria.kernel.errors import KernelDenied
from panestria.kernel.goals import Actor

MAX_BODY_BYTES = 65536
MAX_HEADER_LINE_BYTES = 8192
MAX_HEADER_BYTES = 32768
MAX_JSON_DEPTH = 64
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class LoopbackDenied(Exception):
    def __init__(self, code: str, status_code: int) -> None:
        self.code = code
        self.status_code = status_code
        super().__init__(code)


@dataclass(frozen=True)
class GoalApi:
    token: str
    owner_id: str
    project_id: str
    database_url: str

    def __post_init__(self) -> None:
        if len(self.token) < 16:
            raise ValueError("loopback token is too short")


def _admit(request: Request, api: GoalApi) -> BrowserAccess | None:
    """Every check that needs no database. Returns the browser access whose session is still to be checked."""
    try:
        host = urlsplit("http://" + request.headers.get("host", "")).hostname
    except ValueError:
        raise LoopbackDenied("invalid_host", 403) from None
    access = selected_access(request)
    phone = isinstance(access, BrowserAccess) and access.private_read_only
    if phone:
        assert isinstance(access, BrowserAccess)
        if request.url.scheme != "https" or request.headers.get("host", "").lower() != access.host:
            raise LoopbackDenied("invalid_host", 403)
    elif host not in _LOOPBACK_HOSTS:
        raise LoopbackDenied("invalid_host", 403)
    if isinstance(access, BrowserAccess) and request.cookies.get(access.cookie_name):
        try:
            access.validate_origin(request, mutation=request.method not in {"GET", "HEAD", "OPTIONS"})
        except KernelDenied as exc:
            raise LoopbackDenied(exc.code, 403) from None
        return access
    if phone:
        raise LoopbackDenied("unauthorized", 401)
    if holds_other_scope(request):
        # Paired, but for another scope: a stolen Ask or activity session cannot act on a Build.
        raise LoopbackDenied("session_scope_denied", 403)
    if "origin" in request.headers:
        raise LoopbackDenied("origin_denied", 403)
    if not holds_token(request.headers.get("authorization", ""), api):
        raise LoopbackDenied("unauthorized", 401)
    return None


def holds_token(header: str, api: GoalApi) -> bool:
    supplied = header.removeprefix("Bearer ") if header.startswith("Bearer ") else ""
    return len(supplied) == len(api.token) and hmac.compare_digest(supplied.encode(), api.token.encode())


def authorize(request: Request, api: GoalApi, connection: psycopg.Connection[Any] | None = None) -> Actor:
    """A browser session is checked in the database, on ``connection`` if there is one already."""
    access, actor = _admit(request, api), Actor(api.owner_id, api.project_id)
    if access is not None:
        try:
            access.authenticate(request, actor, connection)
        except KernelDenied as exc:
            raise LoopbackDenied(exc.code, 401 if exc.code == "unauthorized" else 403) from None
        except UNAVAILABLE as exc:
            unavailable(exc)
            raise LoopbackDenied("database_unavailable", 503) from None
        request.state.session = request.cookies[access.cookie_name]  # ``BrowserSecurity`` gives it its own budget.
    return actor


async def authorized(request: Request, api: GoalApi) -> Actor:
    """``authorize`` for an ``async`` handler. A check in the database runs off the request listener, which every
    other request needs too. All others are done at once, so a stranger is refused before the body arrives."""
    if _admit(request, api) is None:
        return Actor(api.owner_id, api.project_id)
    return await run_database(authorize, request, api)


def begin_snapshot(request: Request, api: GoalApi, connection: psycopg.Connection[Any]) -> Actor:
    """Check the session, then begin a read-only snapshot. The check locks the session's row, which
    PostgreSQL refuses in such a snapshot, so it has a transaction of its own."""
    actor = authorize(request, api, connection)
    connection.commit()
    connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    return actor


@contextmanager
def authorized_snapshot(request: Request, api: GoalApi) -> Iterator[tuple[psycopg.Connection[Any], Actor]]:
    """One connection for a whole read. The session is checked before it and again after it, because it can be
    withdrawn or expire in between. Then ``LoopbackDenied`` leaves the block instead of what was read."""
    browser = _admit(request, api)
    try:
        connection = open_database(api.database_url)
    except DatabaseUnavailable:
        if browser is None:
            raise
        raise LoopbackDenied("database_unavailable", 503) from None
    with connection:
        actor = begin_snapshot(request, api, connection)
        try:
            yield connection, actor
        except KernelDenied:  # "Not found" is an answer too.
            connection.rollback()
            authorize(request, api, connection)
            raise
        connection.commit()
        authorize(request, api, connection)


# Each of these codes has one cause, and it passes. Of any other code the caller says it.
_PASSING = frozenset({"database_unavailable", "rate_limited", "server_busy"})

# On a refusal before anything was written, so the client need not ask what became of its request.
NOT_COMMITTED = {"x-panestria-mutation": "NOT_COMMITTED"}


def unseen(scope: Scope) -> dict[str, str]:
    """The headers of a refusal that no route has seen: ``NOT_COMMITTED`` if the request could have written."""
    return NOT_COMMITTED if scope.get("method") == "POST" else {}


def error_body(code: str, *, retryable: bool = False) -> dict[str, object]:
    """Stable denial shape. The correlation id is generated here and is not taken from the request.

    ``retryable`` says that the same request may succeed later although nobody changes anything (``db.may_pass``).
    """
    return {
        "code": code,
        "correlation_id": str(uuid4()),
        "message": code,
        "retryable": retryable or code in _PASSING,
    }


def _ambiguous(raw: bytes) -> bool:
    """JSON that two programs may read differently, or that a later step of this one cannot handle: a key twice, a
    number that is not finite, half a character, or very deep nesting. Plain broken JSON is not judged here,
    because each route has its own answer for it."""

    def once(pairs: list[tuple[str, object]]) -> dict[str, object]:
        found = dict(pairs)
        if len(found) != len(pairs):
            raise ValueError("duplicate_key")
        return found

    try:
        raw.decode()
        document = json.loads(raw, object_pairs_hook=once)
        json.dumps(document, ensure_ascii=False, allow_nan=False).encode()
    except json.JSONDecodeError:
        return False
    except (ValueError, RecursionError):  # Also invalid UTF-8, and a number of thousands of digits.
        return True
    level = [document]
    for _ in range(MAX_JSON_DEPTH):
        level = [v for item in level if isinstance(item, dict | list) for v in _children(item)]
        if not level:
            return False
    return True


def _children(item: dict[str, object] | list[object]) -> list[object]:
    return list(item.values()) if isinstance(item, dict) else item


async def read_capped_body(request: Request, invalid: str = "invalid_body") -> bytes | JSONResponse:
    """The body as unambiguous JSON text, or the refusal. It stops once the body exceeds the cap, and the extra
    bytes are not retained."""
    media = request.headers.get("content-type")  # A program may leave it out. ``BrowserSecurity`` needs it.
    if media is not None and media.split(";", 1)[0].strip().lower() != "application/json":
        return JSONResponse(status_code=415, content=error_body("unsupported_media_type"))
    total = 0
    parts: list[bytes] = []
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            return JSONResponse(status_code=413, content=error_body("body_too_large"))
        parts.append(chunk)
    raw = b"".join(parts)
    return JSONResponse(status_code=422, content=error_body(invalid)) if _ambiguous(raw) else raw


async def no_input(request: Request) -> None:
    """The dependency of a route that takes nothing from its body, which may be empty or ``{}``. Anything else is a
    mistake of the client, which the handler for invalid requests answers."""
    raw = await read_capped_body(request)
    try:
        empty = isinstance(raw, bytes) and (not raw or json.loads(raw) == {})
    except ValueError:
        empty = False
    if not empty:
        raise RequestValidationError([])


def reauthorize_mutation(request: Request, api: GoalApi, connection: psycopg.Connection[Any]) -> None:
    access = selected_access(request)
    if isinstance(access, BrowserAccess) and request.cookies.get(access.cookie_name):
        access.authenticate(request, Actor(api.owner_id, api.project_id), connection)
