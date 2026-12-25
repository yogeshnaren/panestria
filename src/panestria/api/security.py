"""Bounded same-origin HTTP envelope; no wildcard CORS or credential URLs."""

from __future__ import annotations

import asyncio
import hashlib
import math
import threading
import time
from collections import OrderedDict
from urllib.parse import parse_qsl

from fastapi.responses import JSONResponse
from starlette.requests import cookie_parser
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from panestria.api.auth import (
    MAX_BODY_BYTES,
    MAX_HEADER_BYTES,
    MAX_HEADER_LINE_BYTES,
    GoalApi,
    error_body,
    holds_token,
    unseen,
)
from panestria.api.sessions import SESSION_SCOPES, BrowserAccess

_SECURITY_HEADERS = {
    "cache-control": "no-store",
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "cross-origin-resource-policy": "same-origin",
    "x-frame-options": "DENY",
    "content-security-policy": "default-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
    "base-uri 'none'; object-src 'none'; form-action 'self'",
}

# The dashboard's script and stylesheet hold no data of the owner. A browser may keep one of them, but only under an
# address that names its content (api/mission_web.py). Everything else, and these files under another address, stays
# "no-store".
KEPT_FILES = frozenset({"/ui/mission.js", "/ui/mission.css"})
KEEP_FILE = "private, max-age=31536000, immutable"

_BODY_SECONDS = 10  # For the whole body, however small its pieces are.
_PAIRING_PATHS = frozenset({"/v1/session/pair", *(f"/v1/session/{scope}/pair" for scope in SESSION_SCOPES)})

# Requests per minute, for each of ``BrowserSecurity._payer``. docs/testing/RATE_LIMITS.md shows how the first follows
# from what an open dashboard reads.
OWNER_REQUESTS = 600
STRANGER_REQUESTS = 60
OPEN_REQUESTS = 120
PAIRINGS = 5


class RequestLimits:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: OrderedDict[str, tuple[float, int]] = OrderedDict()

    def admit(self, key: str, maximum: int) -> bool:
        now = time.monotonic()
        with self._lock:
            began, count = self._buckets.pop(key, (now, 0))
            if now - began >= 60:
                began, count = now, 0
            self._buckets[key] = began, count + 1
            while len(self._buckets) > 128:
                self._buckets.popitem(last=False)
            return count < maximum

    def wait(self, key: str) -> int:
        """Seconds until ``key`` has a new budget."""
        with self._lock:
            began, _ = self._buckets.get(key, (0.0, 0))
        return max(1, math.ceil(began + 60 - time.monotonic()))


def _hash(session: str) -> str:
    return hashlib.sha256(session.encode()).hexdigest()


class BrowserSecurity:
    def __init__(self, app: ASGIApp, access: BrowserAccess) -> None:
        self.app, self.access, self.limits = app, access, RequestLimits()
        self._sessions: OrderedDict[str, None] = OrderedDict()  # Hashes of those accepted last.

    def _payer(self, scope: Scope, values: dict[bytes, str]) -> tuple[str, int]:
        """Whose budget this request uses, and its size. Only a credential that is known to be good has one of its
        own. Everybody else on the same address shares one, so guessing does not buy more requests."""
        path, client = str(scope.get("path", "")), str(scope.get("client", ("local",))[0])
        cookies = cookie_parser(values.get(b"cookie", "")).items()
        sessions = [_hash(value) for name, value in cookies if name.startswith("panestria_")]
        known = next((session for session in sessions if session in self._sessions), None)
        if path in _PAIRING_PATHS:  # One budget across every scope's pair route.
            return f"{known or client}:pair", PAIRINGS
        if not path.startswith(("/v1/", "/v2/")):  # Health, the page and its files need no credential.
            return f"{known or client}:open", OPEN_REQUESTS
        api = getattr(getattr(scope.get("app"), "state", None), "goal_api", None)
        if isinstance(api, GoalApi) and holds_token(values.get(b"authorization", ""), api):
            return "token", OWNER_REQUESTS
        if known is not None:
            return known, OWNER_REQUESTS
        # After a restart no session is known until its first request. A program with a wrong token must not prevent
        # that, so browsers have a budget apart from it.
        return f"{client}:{'session' if sessions else 'other'}", STRANGER_REQUESTS

    def _learn(self, scope: Scope) -> None:
        """What the database said about the sessions of this request (``BrowserAccess.authenticate``)."""
        state = scope.get("state", {})
        session, ended = state.get("session"), state.get("ended_session")
        if ended is not None:
            self._sessions.pop(_hash(ended), None)
        elif session is not None:
            self._sessions[_hash(session)] = None
            self._sessions.move_to_end(_hash(session))
            while len(self._sessions) > 128:
                self._sessions.popitem(last=False)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def secured(message: Message) -> None:
            if message["type"] == "http.response.start":
                self._learn(scope)
                original = message.get("headers", [])
                names = {key.encode() for key in _SECURITY_HEADERS}
                ours = dict(_SECURITY_HEADERS)
                if (
                    scope.get("path") in KEPT_FILES
                    and message["status"] == 200
                    and [value for name, value in original if name.lower() == b"cache-control"] == [KEEP_FILE.encode()]
                ):
                    ours["cache-control"] = KEEP_FILE
                message["headers"] = [(name, value) for name, value in original if name.lower() not in names]
                message["headers"] += [(key.encode(), value.encode()) for key, value in ours.items()]
            await send(message)

        async def deny(code: str, status: int, more: dict[str, str] | None = None) -> None:
            known = {**unseen(scope), **(more or {})}
            answer = JSONResponse(status_code=status, content=error_body(code), headers=known)
            await answer(scope, receive, secured)

        headers = scope.get("headers", [])
        if sum(len(k) + len(v) + 4 for k, v in headers) > MAX_HEADER_BYTES or any(
            len(k) + len(v) + 2 > MAX_HEADER_LINE_BYTES for k, v in headers
        ):
            await deny("headers_too_large", 431)
            return
        sensitive = {
            b"host",
            b"origin",
            b"authorization",
            b"cookie",
            b"content-length",
            b"content-type",
            b"x-panestria-csrf",
        }
        for name in sensitive:
            if sum(key.lower() == name for key, _ in headers) > 1:
                await deny("ambiguous_headers", 400)
                return
        values = {key.lower(): value.decode("latin-1") for key, value in headers}
        if values.get(b"host", "").lower() != self.access.host:
            await deny("invalid_host", 403)
            return
        if b"origin" in values and values[b"origin"] != self.access.origin:
            await deny("origin_denied", 403)
            return
        try:
            query = parse_qsl(scope.get("query_string", b"").decode("ascii"), max_num_fields=64)
        except (ValueError, UnicodeDecodeError):
            await deny("invalid_query", 422)
            return
        if any(key.lower() in {"token", "api_key", "session", "csrf", "pairing_code"} for key, _ in query):
            await deny("credential_in_url_denied", 400)
            return
        payer, maximum = self._payer(scope, values)
        if not self.limits.admit(payer, maximum):
            await deny("rate_limited", 429, {"retry-after": str(self.limits.wait(payer))})
            return
        if scope.get("method") in {"POST", "PUT", "PATCH", "DELETE"}:
            media = values.get(b"content-type", "").split(";", 1)[0].strip().lower()
            if media != "application/json":
                await deny("unsupported_media_type", 415)
                return
        body = bytearray()
        until = time.monotonic() + _BODY_SECONDS
        try:
            while True:
                message = await asyncio.wait_for(receive(), timeout=min(5, until - time.monotonic()))
                if message["type"] == "http.disconnect":
                    return
                chunk = message.get("body", b"")
                if len(body) + len(chunk) > MAX_BODY_BYTES:
                    await deny("body_too_large", 413)
                    return
                body.extend(chunk)
                if not message.get("more_body", False):
                    break
            body.decode("utf-8")
        except TimeoutError:
            # The rest of the body would keep the connection until the headers of the next request are overdue.
            await deny("request_deadline_exceeded", 408, {"connection": "close"})
            return
        except UnicodeDecodeError:
            await deny("invalid_body", 422)
            return
        delivered = False

        async def replay() -> Message:
            nonlocal delivered
            if delivered:
                return await receive()
            delivered = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, replay, secured)
