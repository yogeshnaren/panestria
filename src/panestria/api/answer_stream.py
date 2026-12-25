"""An answer of Ask as an event stream, sent while the model writes it.

There is one ``text`` event for each batch of text, and at the end exactly one ``answer`` (the ordinary reply with the
complete text) or one ``error``. A stream that ends without either of these two is incomplete.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from panestria.api.auth import GoalApi, LoopbackDenied, authorized, error_body
from panestria.api.db import DatabaseUnavailable
from panestria.api.errors import unexpected
from panestria.api.event_stream import STREAM_HEADERS
from panestria.kernel.errors import KernelDenied


def wants_events(request: Request) -> bool:
    accepted = request.headers.get("accept", "").split(",")
    return any(part.partition(";")[0].strip().lower() == "text/event-stream" for part in accepted)


class LiveText:
    """What the model has written of one answer and the client does not have yet."""

    def __init__(self) -> None:
        self._written = self._allowed = ""
        self.begun: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.news = asyncio.Event()

    def add(self, text: str) -> None:
        self._written += text
        if not self.begun.done():
            self.begun.set_result(None)

    async def allow(self, request: Request, api: GoalApi) -> None:
        """Check the session again, then let the client have everything that is written."""
        if not self._written:
            return
        try:
            await authorized(request, api)
        except LoopbackDenied as exc:
            if exc.code == "database_unavailable":
                return  # Nobody can check the session now, so the text waits. The end of the answer needs it anyway.
            raise KernelDenied(exc.code) from None
        self._allowed, self._written = self._allowed + self._written, ""
        self.news.set()

    def take(self) -> str:
        text, self._allowed = self._allowed, ""
        return text


class AnswerStream(Response):
    """Runs one question. If it ends before the client may have any text, its ordinary reply is sent instead."""

    def __init__(self, live: LiveText, execute: Callable[[], Coroutine[Any, Any, Response]]) -> None:
        super().__init__()
        self.live, self.execute, self.told = live, execute, False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        asking = asyncio.create_task(self.execute())
        asking.add_done_callback(lambda _: self.live.news.set())
        try:
            await self.live.news.wait()
            self.told = asking.done()
            reply = (
                asking.result()
                if asking.done()
                else StreamingResponse(
                    self._events(asking, Request(scope)), media_type="text/event-stream", headers=STREAM_HEADERS
                )
            )
            await reply(scope, receive, send)
        finally:
            # If the client has gone or the server stops, the question ends too, with everything that it holds.
            asking.cancel()
            [left] = await asyncio.gather(asking, return_exceptions=True)
            if isinstance(left, Exception) and not isinstance(left, DatabaseUnavailable) and not self.told:
                await unexpected(Request(scope), left)  # Nobody is there to be told, but the log is.

    async def _events(self, asking: asyncio.Task[Response], request: Request) -> AsyncIterator[bytes]:
        while not asking.done():
            self.live.news.clear()
            if text := self.live.take():
                yield _event("text", json.dumps({"text": text}).encode())
            await self.live.news.wait()
        # Text that is still here is part of the complete answer, and after an error nobody may have it.
        try:
            reply = asking.result()
        except DatabaseUnavailable:  # Not even the failure could be recorded.
            reply = JSONResponse(error_body("database_or_resource_unavailable"), status_code=503)
        except Exception as exc:  # The status was sent long ago, so the fault is told here.
            self.told = True
            reply = await unexpected(request, exc)
        yield _event("answer" if reply.status_code == 200 else "error", bytes(reply.body))


def _event(name: str, data: bytes) -> bytes:
    """``data`` is JSON on one line."""
    return b"event: %s\ndata: %s\n\n" % (name.encode(), data)
