"""One program that serves one agent thread: JSON messages, one per line, over stdio.

What every vendor's adapter needs: starting and ending the program, reading and writing, the events and the state. What
a message means is the adapter's own. This is protocol control, not an OS security boundary.
"""

from __future__ import annotations

import contextlib
import json
import os
import selectors
import subprocess
import threading
import time
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from panestria.brokers.harness.process_runner import _terminate
from panestria.contracts.threads import MESSAGE_CHARS, TEXT_CHARS, FileChange, ThreadEvent, ThreadRequest, ThreadState

LINE_BYTES = 8 * 1024 * 1024
EVENTS = 10_000
EVENT_CHARS = 32 * 1024 * 1024
ITEMS = 1_000
WAITING = 32


class ThreadProtocolError(Exception):
    """Messages are static codes, never text from the agent."""


@dataclass(frozen=True)
class AgentLaunch:
    argv: tuple[str, ...]
    folder: Path
    env: Mapping[str, str]
    version: str = ""  # Of the program. One that has to say its version is refused when it says another.
    ended: Callable[[], object] = lambda: None  # Called when the program was ended, for what is around it.


@dataclass(frozen=True)
class _Waiting:
    number: int | str  # The program's own id of the request.
    request: ThreadRequest


def _text(value: object, limit: int = TEXT_CHARS) -> tuple[str, bool]:
    if value is None:
        return "", False
    if not isinstance(value, str):
        raise ThreadProtocolError("text_expected")
    return value[:limit], len(value) > limit


def _prose(value: object, limit: int = TEXT_CHARS) -> tuple[str, bool]:
    """Text that nobody decides about. Half a letter in it becomes a mark, and does not stop the thread."""
    text, shortened = _text(value, limit)
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace"), shortened


def _file(path: str) -> tuple[str, ...]:
    """The name of a file for the history. Nothing if it is too long, or has half a letter: that cannot be read back."""
    return (path,) if 0 < len(path) <= 4096 and _prose(path)[0] == path else ()


def _same(one: object, other: object) -> bool:
    return type(one) is type(other) and one == other


def _name(value: object) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= 128:
        raise ThreadProtocolError("name_expected")
    return value


def _object(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ThreadProtocolError("object_expected")
    return value


def _no_constant(value: str) -> None:
    raise ValueError(value)


class AgentThread(ABC):
    """Call `open` or `resume` once, then `send`. All methods may be called from any thread."""

    _ENVELOPE: ClassVar[dict[str, Any]] = {}  # What every message to the program carries.

    def __init__(self, launch: AgentLaunch, *, answer_seconds: float = 30.0) -> None:
        if not launch.argv or not launch.folder.is_absolute() or not 0 < answer_seconds <= 120:
            raise ValueError("invalid_thread_launch")
        self._folder, self._version, self._around_ended = str(launch.folder), launch.version, launch.ended
        self._answer_seconds = answer_seconds
        self._changed = threading.Condition()
        self._writing = threading.Lock()
        self._acting = threading.RLock()  # What the owner does reaches the program in the order in which it is noted.
        self._events: deque[ThreadEvent] = deque()
        self._event_chars = 0
        self._seq = 0
        self._state: ThreadState = "IDLE"
        self._thread_id: str | None = None
        self._turn_id: str | None = None
        self._next_id = 0
        self._answers: dict[int, dict[str, Any] | None] = {}
        self._opening: tuple[int, str | None] | None = None  # The number of our opening message and the id we expect.
        self._asked = 0
        self._waiting: dict[str, _Waiting] = {}
        self._commands: set[str] = set()  # Started and not reported as ended.
        self._stop_reason = ""
        self._process = subprocess.Popen(
            launch.argv,
            cwd=launch.folder,
            env=dict(launch.env),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        assert self._process.stdin is not None and self._process.stdout is not None
        os.set_blocking(self._process.stdin.fileno(), False)
        self._reader = threading.Thread(target=self._read, name="agent-thread", daemon=True)
        self._reader.start()

    @abstractmethod
    def _opened(self, answer: dict[str, Any], expected: str | None) -> None:
        """Read by the reader itself, because the next line can already be about this thread."""

    @abstractmethod
    def _notice(self, method: str, params: dict[str, Any]) -> None: ...

    @abstractmethod
    def _request(self, number: int | str, method: str, params: dict[str, Any]) -> None: ...

    @property
    def state(self) -> ThreadState:
        with self._changed:
            return self._state

    @property
    def stop_reason(self) -> str:
        with self._changed:
            return self._stop_reason

    @property
    def thread_id(self) -> str | None:
        """The vendor's own id. `resume` continues the thread with it, also in a later process."""
        with self._changed:
            return self._thread_id

    def requests(self) -> tuple[ThreadRequest, ...]:
        with self._changed:
            return tuple(waiting.request for waiting in self._waiting.values())

    def next_event(self, timeout: float) -> ThreadEvent | None:
        deadline = time.monotonic() + timeout
        with self._changed:
            while not self._events:
                if not self._changed.wait(max(0.0, deadline - time.monotonic())):
                    return None
            event = self._events.popleft()
            self._event_chars -= _size(event)
            return event

    def close(self) -> None:
        self._stop("closed_by_owner")
        self._reader.join(timeout=5)

    # The connection.

    def _checked(self, text: str) -> str:
        if not text.strip() or len(text) > MESSAGE_CHARS:
            raise ValueError("invalid_thread_message")
        return text

    def _take_request(self, request_id: str, request_sha256: str) -> _Waiting:
        """The request that this answer is for. It can be answered once."""
        with self._changed:
            waiting = self._waiting.get(request_id)
            if waiting is None:
                raise ThreadProtocolError("request_not_waiting")
            if waiting.request.sha256() != request_sha256:
                raise ThreadProtocolError("request_changed")
            self._close_request(request_id)
        return waiting

    def _guard(self) -> _Guard:
        return _Guard(self)

    def _ask(
        self, method: str, params: dict[str, Any] | None, *, opening: tuple[str | None] | None = None
    ) -> dict[str, Any]:
        with self._changed:
            self._next_id += 1
            number = self._next_id
            if opening is not None:
                self._opening = (number, *opening)
            self._answers[number] = None
        try:
            self._write(self._question(number, method, params))
            deadline = time.monotonic() + self._answer_seconds
            with self._changed:
                while (answer := self._answers[number]) is None:
                    if self._stop_reason:
                        raise ThreadProtocolError(self._stop_reason)
                    if not self._changed.wait(max(0.0, deadline - time.monotonic())):
                        break
            if answer is None:
                self._stop("answer_missing")
                raise ThreadProtocolError("answer_missing")
            return answer
        finally:
            with self._changed:
                self._answers.pop(number, None)

    def _question(self, number: int, method: str, params: dict[str, Any] | None) -> dict[str, Any]:
        return {"id": number, "method": method, "params": params}

    def _write(self, message: dict[str, Any]) -> None:
        data = json.dumps(self._ENVELOPE | message, ensure_ascii=True, separators=(",", ":")).encode() + b"\n"
        assert self._process.stdin is not None
        deadline = time.monotonic() + self._answer_seconds
        sent = 0
        try:
            with self._writing, selectors.DefaultSelector() as selector:
                selector.register(self._process.stdin, selectors.EVENT_WRITE)
                while sent < len(data):
                    if not selector.select(max(0.0, deadline - time.monotonic())):
                        raise TimeoutError
                    sent += os.write(self._process.stdin.fileno(), data[sent : sent + 65536])
        except (OSError, ValueError):
            # A message that is half written cannot be completed by a later one.
            self._stop("write_failed")
            raise ThreadProtocolError(self.stop_reason) from None

    def _read(self) -> None:
        assert self._process.stdout is not None
        reason = "process_ended"
        try:
            for line in self._lines(self._process.stdout.fileno()):
                self._receive(_object(json.loads(line, parse_constant=_no_constant)))
        except ThreadProtocolError as error:
            reason = str(error)
        except (ValueError, RecursionError):
            reason = "message_invalid"
        except OSError:
            reason = "read_failed"
        except Exception:  # Without a reader, the state would stay WORKING for ever.
            reason = "reader_failed"
        self._stop(reason)
        self._process.stdout.close()

    def _lines(self, output: int) -> Iterator[bytes]:
        """A child can keep the pipe open after the program has ended, so the end of the pipe is not awaited."""
        os.set_blocking(output, False)
        kept = bytearray()
        with selectors.DefaultSelector() as selector:
            selector.register(output, selectors.EVENT_READ)
            while not self.stop_reason:
                ended = self._process.poll() is not None  # Before the last look at the pipe.
                if not selector.select(0 if ended else 0.2):
                    if ended:
                        break
                    continue
                chunk = os.read(output, 1024 * 1024)
                if not chunk:
                    break
                start = len(kept)
                kept += chunk
                while (end := kept.find(b"\n", start)) >= 0:
                    if end >= LINE_BYTES:
                        raise ThreadProtocolError("line_incomplete")
                    yield bytes(kept[: end + 1])
                    del kept[: end + 1]
                    start = 0
                if len(kept) > LINE_BYTES:
                    raise ThreadProtocolError("line_incomplete")
        if kept and not self.stop_reason:
            raise ThreadProtocolError("line_incomplete")

    def _stop(self, reason: str) -> None:
        """The first reason counts. The state is UNKNOWN when something may have had effects or still have them."""
        with self._changed:
            if self._stop_reason:
                return
            self._last_words()
            self._stop_reason = reason
            if reason == "unexpected_turn":
                self._state = "UNKNOWN"
            elif self._thread_id is None:
                self._state = "CLOSED" if reason == "closed_by_owner" else "FAILED"
            elif self._state == "IDLE" and reason in ("closed_by_owner", "process_ended"):
                self._state = "CLOSED"
            else:
                self._state = "UNKNOWN"
            self._waiting.clear()
            self._append(kind="STOPPED", turn_id=self._turn_id, text=reason)
        try:
            _terminate(self._process)
        finally:
            self._around_ended()
        assert self._process.stdin is not None
        with self._writing, contextlib.suppress(OSError):
            self._process.stdin.close()

    def _receive(self, message: dict[str, Any]) -> None:
        with self._changed:
            if len(self._events) >= EVENTS or self._event_chars >= EVENT_CHARS:  # An event is never dropped silently.
                raise ThreadProtocolError("events_not_read")
        self._take(message)

    def _take(self, message: dict[str, Any]) -> None:
        method, number = message.get("method"), message.get("id")
        if method is None:
            if isinstance(number, bool) or not isinstance(number, int) or ("result" in message) == ("error" in message):
                raise ThreadProtocolError("answer_invalid")
            with self._changed:
                opening = self._opening
            if opening is not None and number == opening[0] and "result" in message:
                with self._changed:
                    self._opening = None
                self._opened(message, opening[1])
            self._answered(number, message)
            return
        if not isinstance(method, str):
            raise ThreadProtocolError("method_invalid")
        params = _object(message.get("params") or {})
        if number is None:
            self._notice(method, params)
        elif isinstance(number, (int, str)) and not isinstance(number, bool):
            self._request(number, method, params)
        else:
            raise ThreadProtocolError("request_invalid")

    def _answered(self, number: int, message: dict[str, Any]) -> None:
        with self._changed:
            if number in self._answers:
                self._answers[number] = message
                self._changed.notify_all()

    def _last_words(self) -> None:  # noqa: B027 - most adapters have nothing to add
        """Call with the lock held. What the agent has said and no event has yet."""

    def _rest(self) -> None:
        self._become("STILL_RUNNING" if self._commands else "IDLE")

    def _become(self, state: ThreadState) -> None:
        """Call with the lock held. What a stopped program still says does not change how it ended."""
        if not self._stop_reason:
            self._state = state

    def _close_request(self, request_id: str) -> None:
        if self._waiting.pop(request_id, None) is None:
            return
        self._add(kind="REQUEST_CLOSED", turn_id=self._turn_id, text=request_id)
        if not self._waiting and self._state == "NEEDS_YOU":
            self._become("WORKING")

    def _add(self, **values: Any) -> None:
        """Call with the lock held. `STOPPED` is the last event."""
        if not self._stop_reason:
            self._append(**values)

    def _append(self, **values: Any) -> None:
        self._seq += 1
        event = ThreadEvent(seq=self._seq, **values)
        self._events.append(event)
        self._event_chars += _size(event)
        self._changed.notify_all()


class _Guard:
    """An answer that does not fit the protocol stops the thread, as a notice does."""

    def __init__(self, thread: AgentThread) -> None:
        self._thread = thread

    def __enter__(self) -> None:
        return None

    def __exit__(self, kind: object, error: BaseException | None, trace: object) -> None:
        if isinstance(error, ThreadProtocolError):
            self._thread._stop(str(error))


def _size(event: ThreadEvent) -> int:
    request = event.request
    asked = 0 if request is None else len(request.command) + len(request.reason) + _change_chars(request.files)
    return len(event.text) + sum(map(len, event.files)) + asked


def _change_chars(changes: tuple[FileChange, ...] | None) -> int:
    return sum(len(change.path) + len(change.diff) for change in changes or ())
