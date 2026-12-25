"""Deadline and refusal extensions for the pinned HTTP parser, without parsing HTTP ourselves.

A connection whose request headers do not arrive within
``header_deadline_seconds`` is closed without a reply. ``AnsweringHttpProtocol``
instead answers a partly received header block with ``408
request_deadline_exceeded``, as the goal API always has, and still closes an
idle keep-alive connection silently. Malformed HTTP (a bad request line, a negative or conflicting
``Content-Length``, an oversized incomplete event) gets the shared JSON
``400 invalid_request`` envelope instead of the parser's plain-text message, and
nothing from the request is echoed. A request over the server's limit of open
connections gets ``503 server_busy`` in the same envelope, with ``Retry-After``.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from uvicorn.protocols.http.h11_impl import H11Protocol

from panestria.api.auth import error_body, unseen

_REASONS = {400: "Bad Request", 408: "Request Timeout"}
_BUSY_RETRY_SECONDS = 1


async def _busy(scope: Any, receive: Any, send: Any) -> None:
    del receive
    payload = json.dumps(error_body("server_busy"), separators=(",", ":")).encode()
    headers = {
        "content-type": "application/json",
        "content-length": str(len(payload)),
        "retry-after": str(_BUSY_RETRY_SECONDS),
        "cache-control": "no-store",
        "connection": "close",
        **unseen(scope),
    }
    start = {"type": "http.response.start", "status": 503}
    await send({**start, "headers": [(name.encode(), value.encode()) for name, value in headers.items()]})
    await send({"type": "http.response.body", "body": payload})


class LocalHttpProtocol(H11Protocol):
    header_deadline_seconds = 5.0
    answer_header_deadline = False
    header_timer: asyncio.TimerHandle | None = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # The parser's own answer over the limit is plain text, so the same limit is applied here.
        self.app, self.most, self.limit_concurrency = self._admit, self.limit_concurrency, None

    async def _admit(self, scope: Any, receive: Any, send: Any) -> None:
        # This request is already one of the tasks.
        full = self.most is not None and (len(self.connections) >= self.most or len(self.tasks) > self.most)
        await (_busy if full else self.config.loaded_app)(scope, receive, send)

    def _cancel_header_timer(self) -> None:
        if self.header_timer is not None:
            self.header_timer.cancel()
            self.header_timer = None

    def _arm_header_timer(self) -> None:
        self._cancel_header_timer()
        self.header_timer = self.loop.call_later(self.header_deadline_seconds, self._header_deadline)

    def _header_deadline(self) -> None:
        # Bytes of a new request arrived but never formed a complete header block.
        if self.answer_header_deadline and self.conn.trailing_data[0]:
            self._refuse(408, "request_deadline_exceeded")
        else:
            self.transport.close()

    def _refuse(self, status: int, code: str) -> None:
        if self.transport.is_closing():
            return
        payload = json.dumps(error_body(code), separators=(",", ":")).encode()
        head = (
            f"HTTP/1.1 {status} {_REASONS[status]}\r\ncontent-type: application/json\r\n"
            f"content-length: {len(payload)}\r\nconnection: close\r\n\r\n"
        )
        self.transport.write(head.encode() + payload)
        self.transport.close()

    def send_400_response(self, msg: str) -> None:
        del msg  # The parser's text may quote the request; send the shared envelope instead.
        self._refuse(400, "invalid_request")

    def connection_made(self, transport: asyncio.Transport) -> None:  # type: ignore[override]
        super().connection_made(transport)
        self._arm_header_timer()

    def handle_events(self) -> None:
        previous = self.cycle
        super().handle_events()
        if self.cycle is not previous:
            self._cancel_header_timer()

    def on_response_complete(self) -> None:
        self._arm_header_timer()
        # The parent can immediately parse a pipelined request; arm first so
        # handle_events can cancel the timer for the newly recognized request.
        super().on_response_complete()

    def connection_lost(self, exc: Exception | None) -> None:
        self._cancel_header_timer()
        super().connection_lost(exc)


class AnsweringHttpProtocol(LocalHttpProtocol):
    """Answer a stalled, partly received header block with 408 instead of closing silently."""

    answer_header_deadline = True
