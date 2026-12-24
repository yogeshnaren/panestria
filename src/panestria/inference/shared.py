"""Planning and research ask the model of the running app, because a computer runs only one model.

The app that holds the lock of the model listens on a private Unix socket beside that lock. Another program of
the same user sends one request, waits for its turn in the app's queue, and gets one answer:

    program: the request     app: {"ready": true}, when it is its turn
    program: {"go": true}    app: {"result": …}, or at any time {"unavailable": "code"}

Between "ready" and "go" the program checks its own permission a last time. Until then the model gets nothing.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import stat
import struct
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict
from typing import Any, Protocol

from pydantic import TypeAdapter, ValidationError

from panestria.contracts.inference import InferenceRequest, InferenceResult, InferenceUnavailable
from panestria.inference.local import LocalProvider
from panestria.inference.runtime import ModelRuntime
from panestria.resources.admission import RuntimeGovernor
from panestria.resources.hardware import ProbeUnavailable
from panestria.resources.primary import state_directory

SOCKET = "model-share.sock"
QUEUE_SECONDS, GO_SECONDS, REPLY_SECONDS = 60.0, 15.0, 90.0  # An answer takes up to 60 s.
_REQUEST_BYTES, _REPLY_BYTES = 64 * 1024, 4 * 1024 * 1024
_RESULT = TypeAdapter(InferenceResult)
_LOST = "model_timeout_or_response_unknown"


def _same_user(connection: Any) -> bool:
    size = struct.calcsize("3i")
    _pid, uid, _gid = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size))
    return bool(uid == os.getuid())


class _Gone(Exception):
    """The program has ended or hung up."""


class RequireCapacity(Protocol):
    async def __call__(self, *, still_wanted: Callable[[], Awaitable[None]]) -> None: ...


class ModelShare:
    """The app's side: one request at a time, in the same queue and after the same checks as an Ask."""

    def __init__(self, runtime: ModelRuntime, governor: RuntimeGovernor, require_capacity: RequireCapacity) -> None:
        self.runtime, self.governor, self.require_capacity = runtime, governor, require_capacity
        # Only the first program stands in the app's own queue. So the others take no place from a question.
        self.programs = RuntimeGovernor(max_queue=8)
        self._plain = LocalProvider(runtime.socket_path, json_output=True, threads=runtime.threads)
        self._pinned: LocalProvider | None = None
        self._busy: set[asyncio.Task[Any]] = set()

    @asynccontextmanager
    async def open(self) -> AsyncIterator[None]:
        """Listen while the app runs. Only the holder of the lock may: the socket belongs to the lock."""
        if self.runtime.primary.descriptor is None:
            yield
            return
        path = self.runtime.primary.directory / SOCKET
        try:
            path.unlink(missing_ok=True)  # Left by an app that was killed. The lock proves that none is running.
            server = await asyncio.start_unix_server(self._serve, path, limit=_REQUEST_BYTES)
        except OSError:  # For example, the name of a socket has at most 107 bytes. The app works without it.
            yield
            return
        try:
            path.chmod(0o600)
            yield
        finally:
            path.unlink(missing_ok=True)
            server.close()
            for task in self._busy:
                task.cancel()
            await asyncio.gather(*self._busy, return_exceptions=True)

    async def _provider(self, request: InferenceRequest) -> LocalProvider:
        if request.model_manifest_sha256 is None:
            return self._plain
        if self._pinned is None:  # Reads the engine's files once, so only if a program pins them.
            pinned = LocalProvider(self.runtime.socket_path, json_output=True, threads=self.runtime.threads)
            manifest = await asyncio.to_thread(self.runtime.describe_manifest, json_output=True)
            pinned.bind_manifest(manifest, self.runtime.require_first_engine)
            self._pinned = pinned
        return self._pinned

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._busy.add(task)
        try:
            if _same_user(writer.get_extra_info("socket")):
                try:
                    reply: dict[str, Any] = {"result": asdict(await self._answer(reader, writer))}
                except InferenceUnavailable as reason:
                    reply = {"unavailable": reason.code}
                except (ValueError, TimeoutError, RecursionError):
                    reply = {"unavailable": "shared_model_request_invalid"}
                await _send(writer, reply)
        except (_Gone, OSError):
            pass
        finally:
            self._busy.discard(task)
            writer.close()

    async def _answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> InferenceResult:
        async with asyncio.timeout(GO_SECONDS):
            request = InferenceRequest.model_validate_json(await reader.readline())

        async def still_there() -> None:
            if reader.at_eof():
                raise _Gone

        provider, deadline = await self._provider(request), time.monotonic() + QUEUE_SECONDS
        async with (
            _turn(self.programs, deadline, still_there),
            _turn(self.governor, deadline, still_there),
        ):
            try:
                await self.require_capacity(still_wanted=still_there)
            except (OSError, ProbeUnavailable):
                raise InferenceUnavailable("capacity_unknown") from None
            await _send(writer, {"ready": True})
            async with asyncio.timeout(GO_SECONDS):
                if json.loads(await reader.readline() or b"null") != {"go": True}:
                    raise ValueError("no_go")
            answer = asyncio.create_task(provider.agenerate(request))
            gone = asyncio.create_task(reader.read(1))
            try:
                await asyncio.wait({answer, gone}, return_when=asyncio.FIRST_COMPLETED)
                if not answer.done():
                    raise _Gone
                return await answer
            finally:
                answer.cancel()
                gone.cancel()
                await asyncio.gather(answer, gone, return_exceptions=True)


@asynccontextmanager
async def _turn(
    queue: RuntimeGovernor, deadline: float, still_wanted: Callable[[], Awaitable[None]]
) -> AsyncIterator[None]:
    ticket = await queue.acquire(wait_seconds=max(0.02, deadline - time.monotonic()), still_wanted=still_wanted)
    try:
        yield
    finally:
        queue.release(ticket)


async def _send(writer: asyncio.StreamWriter, message: dict[str, Any]) -> None:
    writer.write(json.dumps(message).encode() + b"\n")
    await writer.drain()


def generate_shared(request: InferenceRequest, before_dispatch: Callable[[], None]) -> InferenceResult | None:
    """The answer of the running app's model in its JSON mode. None if no app shares one; then start your own."""
    path = state_directory() / SOCKET
    try:
        info = path.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
            raise InferenceUnavailable("shared_model_not_private")
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    except FileNotFoundError:
        return None
    except OSError:
        raise InferenceUnavailable("shared_model_not_private") from None
    with connection:
        connection.settimeout(QUEUE_SECONDS + REPLY_SECONDS)
        try:
            connection.connect(str(path))
        except (FileNotFoundError, ConnectionRefusedError):
            return None  # The app has just stopped, or was killed.
        except OSError:
            raise InferenceUnavailable(_LOST) from None
        if not _same_user(connection):
            raise InferenceUnavailable("shared_model_not_private")
        with connection.makefile("rb") as stream:

            def exchange(message: str) -> dict[str, Any]:
                try:
                    connection.sendall(message.encode() + b"\n")
                    reply = json.loads(stream.readline(_REPLY_BYTES))  # Empty if the app has stopped.
                except (OSError, ValueError):
                    raise InferenceUnavailable(_LOST) from None
                if isinstance(reply, dict) and isinstance(code := reply.get("unavailable"), str):
                    raise InferenceUnavailable(code if re.fullmatch(r"[a-z0-9_]{1,80}", code) else _LOST)
                return reply if isinstance(reply, dict) else {}

            if exchange(request.model_dump_json()) != {"ready": True}:
                raise InferenceUnavailable(_LOST)
            before_dispatch()
            try:
                result = _RESULT.validate_python(exchange('{"go": true}').get("result"))
            except ValidationError:
                raise InferenceUnavailable(_LOST) from None
    if (result.model_ref, result.model_manifest_sha256) != (request.model_ref, request.model_manifest_sha256):
        raise InferenceUnavailable("model_manifest_mismatch")
    return result
