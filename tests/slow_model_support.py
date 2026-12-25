"""A model that writes what a test tells it, and stops where the test wants."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable
from queue import Empty, SimpleQueue
from typing import Any

import httpx2 as httpx

from panestria.inference.runtime import MODEL, MODEL_DIGEST


def until(condition: Callable[[], Any], seconds: float = 5) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "it did not happen in time"
        time.sleep(0.005)


class SlowModel:
    """Takes the place of the model's container: ``provider.transport = model.transport``."""

    def __init__(self) -> None:
        self.transport = httpx.MockTransport(self._handle)
        self.asked: list[dict[str, Any]] = []
        self.finished = self.stopped = 0  # Answers that reached their end, and those that somebody gave up before.
        self.loop: asyncio.AbstractEventLoop | None = None
        self._frames: SimpleQueue[dict[str, Any] | Exception] = SimpleQueue()

    def write(self, *pieces: str) -> None:
        for piece in pieces:
            self._frames.put({"model": MODEL, "response": piece, "done": False})

    def finish(self, reason: str = "stop") -> None:
        counts = {"prompt_eval_count": 12, "eval_count": 2}
        self._frames.put({"model": MODEL, "response": "", "done": True, "done_reason": reason, **counts})

    def crash(self) -> None:
        self._frames.put(httpx.ReadError("the model's process has ended"))

    async def _handle(self, call: httpx.Request) -> httpx.Response:
        if call.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": MODEL, "digest": MODEL_DIGEST}]})
        self.loop = asyncio.get_running_loop()
        self.asked.append(json.loads(call.content))
        return httpx.Response(200, stream=_Writing(self))


class _Writing(httpx.AsyncByteStream):
    def __init__(self, model: SlowModel) -> None:
        self.model, self.ended = model, False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while not self.ended:
            try:
                frame = self.model._frames.get_nowait()
            except Empty:
                await asyncio.sleep(0.002)
                continue
            if isinstance(frame, Exception):
                raise frame
            self.ended = frame["done"]
            yield json.dumps(frame).encode() + b"\n"

    async def aclose(self) -> None:
        if self.ended:
            self.model.finished += 1
        else:
            self.model.stopped += 1
