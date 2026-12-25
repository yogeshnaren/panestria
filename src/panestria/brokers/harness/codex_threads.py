"""One Codex thread through the vendor's own `codex app-server`: JSON messages, one per line, over stdio.

The caller supplies an already-approved isolated launch, never model-generated argv. This is protocol control, not an
OS security boundary, and it never sees the owner's sign-in.

Codex 0.163.0 trusts a project by itself when a thread starts with a writable sandbox. It then loads the project's own
settings and rules, which can open the network, start any program and allow commands. So every thread marks the project
as untrusted and starts read-only, each turn carries its exact limits, and other reported limits stop the thread.

Codex's sandbox does not hold for a command that the owner allowed: Codex may run it again without the sandbox, and does
not say so. Real work therefore needs the container around this program.
"""

from __future__ import annotations

import contextlib
import json
import os
import posixpath
import selectors
import subprocess
import threading
import time
from collections import deque
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from panestria.brokers.harness.process_runner import _terminate
from panestria.contracts.threads import (
    FILES,
    TEXT_CHARS,
    FileChange,
    ThreadCapabilities,
    ThreadEvent,
    ThreadLimit,
    ThreadRequest,
    ThreadState,
    TurnResult,
)

CODEX_VERSION = "0.163.0"
CAPABILITIES = ThreadCapabilities(
    agent="codex", version=CODEX_VERSION, resume=True, steer=True, interrupt=True, asks_owner=True, limits=True
)
LINE_BYTES = 8 * 1024 * 1024
MESSAGE_CHARS = 32 * 1024
EVENTS = 10_000
EVENT_CHARS = 32 * 1024 * 1024
ITEMS = 1_000
CHANGE_CHARS = 8 * 1024 * 1024
WAITING = 32

_APPROVALS = {"approvalPolicy": "untrusted", "approvalsReviewer": "user"}
# Word for word what a turn may do: write in its own folder, no network.
_TURN_SANDBOX: dict[str, Any] = {
    "type": "workspaceWrite",
    "writableRoots": [],
    "networkAccess": False,
    "excludeSlashTmp": True,
    "excludeTmpdirEnvVar": True,
}
# Each of these lets work happen that no request announces: typing into a program that was allowed earlier, turns that
# Codex starts by itself, helper agents, and pictures from anywhere on the disk. A web search runs at the vendor.
_FEATURES = {"unified_exec_tty": False, "goals": False, "multi_agent": False, "view_image": False}
_NO_WEB_SEARCH = "disabled"
_COMMAND = "item/commandExecution/requestApproval"
_FILE_CHANGE = "item/fileChange/requestApproval"
# Every field that these requests can have. A new one could change their meaning.
_COMMAND_FIELDS = frozenset(
    """additionalPermissions approvalId availableDecisions command commandActions cwd environmentId itemId kind
    networkApprovalContext proposedExecpolicyAmendment proposedNetworkPolicyAmendments reason startedAtMs threadId
    turnId""".split()
)
_FILE_FIELDS = frozenset("grantRoot itemId reason startedAtMs threadId turnId".split())
# Text that arrives piece by piece also arrives complete, so the pieces are not requested.
_NOT_WANTED = [
    "item/agentMessage/delta",
    "item/plan/delta",
    "item/commandExecution/outputDelta",
    "item/fileChange/outputDelta",
    "item/reasoning/summaryTextDelta",
    "item/reasoning/summaryPartAdded",
    "item/reasoning/textDelta",
]


class ThreadProtocolError(Exception):
    """Messages are static codes, never text from the agent."""


@dataclass(frozen=True)
class AgentLaunch:
    argv: tuple[str, ...]
    folder: Path
    env: Mapping[str, str]


@dataclass(frozen=True)
class _Waiting:
    number: int | str  # Codex's own id of the request.
    request: ThreadRequest


def _text(value: object, limit: int = TEXT_CHARS) -> tuple[str, bool]:
    if value is None:
        return "", False
    if not isinstance(value, str):
        raise ThreadProtocolError("text_expected")
    return value[:limit], len(value) > limit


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


class CodexThread:
    """Call `open` or `resume` once, then `send`. All methods may be called from any thread."""

    def __init__(self, launch: AgentLaunch, *, answer_seconds: float = 30.0) -> None:
        if not launch.argv or not launch.folder.is_absolute() or not 0 < answer_seconds <= 120:
            raise ValueError("invalid_thread_launch")
        self._folder = str(launch.folder)
        self._answer_seconds = answer_seconds
        self._changed = threading.Condition()
        self._writing = threading.Lock()
        self._events: deque[ThreadEvent] = deque()
        self._event_chars = 0
        self._seq = 0
        self._state: ThreadState = "IDLE"
        self._thread_id: str | None = None
        self._turn_id: str | None = None  # Set by the notice that the turn began.
        self._sent_turn: str | None = None  # Set by the answer to our message, which can come first.
        self._ended_turns: deque[str] = deque(maxlen=64)
        self._next_id = 0
        self._answers: dict[int, dict[str, Any] | None] = {}
        self._opening: tuple[int, str | None] | None = None  # The number of our opening message and the id we expect.
        self._asked = 0
        self._waiting: dict[str, _Waiting] = {}
        self._changes: dict[str, tuple[FileChange, ...] | None] = {}  # None: not completely showable.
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
        self._reader = threading.Thread(target=self._read, name="codex-thread", daemon=True)
        self._reader.start()

    # What the owner or the kernel asks for.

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
        """Codex's own id. `resume` continues the thread with it, also in a later process."""
        with self._changed:
            return self._thread_id

    def requests(self) -> tuple[ThreadRequest, ...]:
        with self._changed:
            return tuple(waiting.request for waiting in self._waiting.values())

    def open(self) -> str:
        return self._begin("thread/start", {}, None)

    def resume(self, thread_id: str) -> str:
        return self._begin("thread/resume", {"threadId": _name(thread_id), "excludeTurns": True}, thread_id)

    def send(self, text: str) -> None:
        """Start a turn. When the answer stays away, the turn may still run: the state is then UNKNOWN."""
        message = self._message(text)
        with self._changed:
            if self._thread_id is None or self._state not in ("IDLE", "STILL_RUNNING"):
                raise ThreadProtocolError("thread_not_idle")
            self._state = "WORKING"
            thread_id = self._thread_id
        answer = self._ask(
            "turn/start",
            {"threadId": thread_id, "input": message, "cwd": self._folder, "sandboxPolicy": _TURN_SANDBOX} | _APPROVALS,
        )
        with self._changed:
            if "error" in answer:
                if self._state == "WORKING" and self._turn_id is None:
                    self._rest()
                raise ThreadProtocolError("turn_refused")
        with self._guard():
            turn_id = _name(_object(_object(answer.get("result")).get("turn")).get("id"))
            with self._changed:
                if turn_id not in self._ended_turns:
                    if self._turn_id not in (None, turn_id):
                        raise ThreadProtocolError("unexpected_turn")
                    self._sent_turn = turn_id

    def steer(self, text: str) -> None:
        """Add a message to the running turn. Codex refuses it when that turn has just ended."""
        message = self._message(text)
        thread_id, turn_id = self._running()
        answer = self._ask("turn/steer", {"threadId": thread_id, "expectedTurnId": turn_id, "input": message})
        if "error" in answer:
            raise ThreadProtocolError("steer_refused")

    def interrupt(self) -> None:
        """Ask Codex to stop the turn. It has stopped when TURN_ENDED arrives, not before."""
        thread_id, turn_id = self._running()
        if "error" in self._ask("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}):
            raise ThreadProtocolError("interrupt_refused")

    def answer(self, request_id: str, request_sha256: str, allow: bool) -> None:
        """Answer one request, once. Codex also offers to allow later requests; that is never sent."""
        with self._changed:
            waiting = self._waiting.get(request_id)
            if waiting is None:
                raise ThreadProtocolError("request_not_waiting")
            if waiting.request.sha256() != request_sha256:
                raise ThreadProtocolError("request_changed")
            self._close_request(request_id)
        self._write({"id": waiting.number, "result": {"decision": "accept" if allow else "decline"}})

    def limits(self) -> tuple[ThreadLimit, ...] | None:
        """The quota windows Codex reports, or None when it does not say. This starts no turn."""
        answer = self._ask("account/rateLimits/read", None)
        if "error" in answer:
            return None
        found = []
        with self._guard():
            report = _object(answer.get("result"))
            buckets = report.get("rateLimitsByLimitId")
            if not isinstance(buckets, dict) or not buckets:
                buckets = {"codex": report.get("rateLimits")}
            for key, bucket in sorted(buckets.items())[:16]:
                for window in ("primary", "secondary"):
                    value = _object(bucket).get(window)
                    if value is not None:
                        found.append(self._limit(f"{key[:100]} {window}", _object(value)))
        return tuple(found) or None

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

    def _begin(self, method: str, extra: dict[str, Any], expected: str | None) -> str:
        with self._changed:
            if self._thread_id is not None or self._next_id:
                raise ThreadProtocolError("thread_already_open")
        hello = self._ask(
            "initialize",
            {
                "clientInfo": {"name": "panestria", "title": "Panestria", "version": "0"},
                # Without this, Codex does not report the limits that a turn really has.
                "capabilities": {"experimentalApi": True, "optOutNotificationMethods": _NOT_WANTED},
            },
        )
        with self._guard():
            agent = _object(hello.get("result")).get("userAgent")
            if not isinstance(agent, str) or not agent.startswith(f"panestria/{CODEX_VERSION} "):
                raise ThreadProtocolError("version_not_tested")
        self._write({"method": "initialized"})
        config = {"projects": _untrusted(self._folder), "features": _FEATURES, "web_search": _NO_WEB_SEARCH}
        params = {"cwd": self._folder, "sandbox": "read-only", "config": config} | _APPROVALS | extra
        answer = self._ask(method, params, opening=(expected,))
        if "error" in answer:
            self._stop("thread_refused")
            raise ThreadProtocolError("thread_refused")
        thread_id = self.thread_id
        if thread_id is None:  # The reader stopped the thread, and the caller must not get an id.
            raise ThreadProtocolError(self.stop_reason or "answer_invalid")
        return thread_id

    def _opened(self, answer: dict[str, Any], expected: str | None) -> None:
        """Read by the reader itself, because the next line can already be about this thread."""
        result = _object(answer.get("result"))
        self._check_limits(result, _object(result.get("sandbox")))
        thread_id = _name(_object(result.get("thread")).get("id"))
        if expected not in (None, thread_id):
            raise ThreadProtocolError("other_thread_resumed")
        with self._changed:
            self._thread_id = thread_id

    def _check_limits(self, reported: dict[str, Any], sandbox: dict[str, Any]) -> None:
        if (
            any(reported.get(key) != value for key, value in _APPROVALS.items())
            or reported.get("cwd") != self._folder
            or sandbox not in (_TURN_SANDBOX, {"type": "readOnly", "networkAccess": False})
        ):
            raise ThreadProtocolError("other_limits_reported")

    def _message(self, text: str) -> list[dict[str, str]]:
        if not text.strip() or len(text) > MESSAGE_CHARS:
            raise ValueError("invalid_thread_message")
        return [{"type": "text", "text": text}]

    def _running(self) -> tuple[str, str]:
        """Codex answers a message a moment before the turn can be steered or stopped, so wait for its notice."""
        with self._changed:
            self._changed.wait_for(lambda: self._turn_id or self._state != "WORKING", self._answer_seconds)
            if self._thread_id is None or self._turn_id is None:
                raise ThreadProtocolError("no_turn_running")
            return self._thread_id, self._turn_id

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
            self._write({"id": number, "method": method, "params": params})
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

    def _write(self, message: dict[str, Any]) -> None:
        data = json.dumps(message, ensure_ascii=True, separators=(",", ":")).encode() + b"\n"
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
        """A child can keep the pipe open after Codex has ended, so the end of the pipe is not awaited."""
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
        _terminate(self._process)
        assert self._process.stdin is not None
        with self._writing, contextlib.suppress(OSError):
            self._process.stdin.close()

    # What Codex says.

    def _receive(self, message: dict[str, Any]) -> None:
        with self._changed:
            if len(self._events) >= EVENTS or self._event_chars >= EVENT_CHARS:  # An event is never dropped silently.
                raise ThreadProtocolError("events_not_read")
        method, number = message.get("method"), message.get("id")
        if method is None:
            if isinstance(number, bool) or not isinstance(number, int) or ("result" in message) == ("error" in message):
                raise ThreadProtocolError("answer_invalid")
            with self._changed:
                opening = self._opening
            if opening is not None and number == opening[0] and "result" in message:
                self._opened(message, opening[1])
            with self._changed:
                if number in self._answers:
                    self._answers[number] = message
                    self._changed.notify_all()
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

    def _notice(self, method: str, params: dict[str, Any]) -> None:
        if method == "thread/settings/updated":
            settings = _object(params.get("threadSettings"))
            self._check_limits(settings, _object(settings.get("sandboxPolicy")))
        elif params.get("threadId") != self.thread_id:
            if method == "turn/started":  # A helper agent, or a turn before the thread was opened.
                raise ThreadProtocolError("unexpected_turn")
        elif method == "turn/started":
            self._turn_began(_name(_object(params.get("turn")).get("id")))
        elif method == "turn/completed":
            self._turn_ended(_object(params.get("turn")))
        elif method == "item/started":
            self._item(params, done=False)
        elif method == "item/completed":
            self._item(params, done=True)
        elif method == "item/fileChange/patchUpdated":
            changes = _changes(params.get("changes"), self._folder)
            self._announce(_name(params.get("itemId")), changes)
        elif method == "item/commandExecution/terminalInteraction":
            if params.get("stdin") != "":  # Text that the owner did not see went into a running program.
                raise ThreadProtocolError("typed_into_program")
        elif method == "serverRequest/resolved":
            with self._changed:
                for request_id, waiting in tuple(self._waiting.items()):
                    if _same(waiting.number, params.get("requestId")):
                        self._close_request(request_id)
        elif method in ("error", "warning", "guardianWarning"):
            source = _object(params.get("error")) if method == "error" else params
            text, shortened = _text(source.get("message"))
            with self._changed:
                self._add(kind="NOTICE", turn_id=self._turn_id, text=text, shortened=shortened)

    def _turn_began(self, turn_id: str) -> None:
        with self._changed:
            if turn_id == self._turn_id or turn_id in self._ended_turns:
                return
            if self._turn_id is not None or self._state != "WORKING" or self._sent_turn not in (None, turn_id):
                raise ThreadProtocolError("unexpected_turn")
            self._turn_id = turn_id
            self._add(kind="TURN_STARTED", turn_id=turn_id)

    def _turn_ended(self, turn: dict[str, Any]) -> None:
        turn_id = _name(turn.get("id"))
        self._turn_began(turn_id)
        with self._changed:
            if turn_id != self._turn_id:
                raise ThreadProtocolError("unexpected_turn")
            error = turn.get("error")
            result = _result(turn.get("status"), error)
            text, shortened = _text(_object(error).get("message")) if error is not None else ("", False)
            for request_id in tuple(self._waiting):
                self._close_request(request_id)
            self._changes.clear()
            self._ended_turns.append(turn_id)
            self._turn_id = self._sent_turn = None
            self._rest()
            self._add(
                kind="TURN_ENDED",
                turn_id=turn_id,
                text=text,
                shortened=shortened,
                result=result,
                still_running=len(self._commands),
            )

    def _rest(self) -> None:
        self._become("STILL_RUNNING" if self._commands else "IDLE")

    def _become(self, state: ThreadState) -> None:
        """Call with the lock held. What a stopped program still says does not change how it ended."""
        if not self._stop_reason:
            self._state = state

    def _announce(self, item_id: str, changes: tuple[FileChange, ...] | None) -> None:
        """Keep the latest change of an item. A change that differs from what the owner sees withdraws the request."""
        numbers = []
        with self._changed:
            for request_id, waiting in tuple(self._waiting.items()):
                if waiting.request.kind == "FILES" and waiting.request.item_id == item_id:
                    self._close_request(request_id)
                    numbers.append(waiting.number)
                    changes = None
            others = [known for key, known in self._changes.items() if key != item_id]
            if len(others) >= ITEMS:
                raise ThreadProtocolError("too_many_changes")
            if sum(_change_chars(known) for known in [*others, changes]) > CHANGE_CHARS:
                changes = None
            self._changes[item_id] = changes
        for number in numbers:
            self._write({"id": number, "result": {"decision": "decline"}})

    def _item(self, params: dict[str, Any], *, done: bool) -> None:
        item, turn_id = _object(params.get("item")), _name(params.get("turnId"))
        kind = item.get("type")
        if kind == "fileChange":
            item_id, changes = _name(item.get("id")), _changes(item.get("changes"), self._folder)
            if not done:
                self._announce(item_id, changes)
                return
            with self._changed:
                self._changes.pop(item_id, None)
                paths = tuple(change.path for change in changes or ())
                state, _ = _text(item.get("status"), 128)
                self._add(kind="FILES", turn_id=turn_id, files=paths, text=state, shortened=changes is None)
        elif kind == "commandExecution" and not done:
            with self._changed:
                if len(self._commands) >= ITEMS:
                    raise ThreadProtocolError("too_many_commands")
                if _name(item.get("id")) in self._commands:  # One notice could then not tell the end of both.
                    raise ThreadProtocolError("command_id_reused")
                self._commands.add(_name(item.get("id")))
        elif done and kind == "agentMessage":
            text, shortened = _text(item.get("text"))
            with self._changed:
                self._add(kind="MESSAGE", turn_id=turn_id, text=text, shortened=shortened)
        elif done and kind == "commandExecution":
            text, shortened = _text(item.get("command"))
            code = item.get("exitCode")
            if code is not None and (isinstance(code, bool) or not isinstance(code, int)):
                raise ThreadProtocolError("exit_code_invalid")
            with self._changed:
                self._commands.discard(_name(item.get("id")))
                if self._state == "STILL_RUNNING":
                    self._rest()
                self._add(kind="COMMAND", turn_id=turn_id, text=text, shortened=shortened, exit_code=code)

    def _request(self, number: int | str, method: str, params: dict[str, Any]) -> None:
        request = None
        if method in (_COMMAND, _FILE_CHANGE):
            with self._changed:
                if any(_same(waiting.number, number) for waiting in self._waiting.values()):
                    raise ThreadProtocolError("request_id_reused")
                known = params.get("threadId") == self._thread_id and params.get("turnId") == self._turn_id
                changes = self._changes.get(str(params.get("itemId")))
                self._asked += 1
                request_id = str(self._asked)  # Ours, so that a second request never has the hash of the first.
            if known:
                request = _read_request(request_id, method, params, changes)
            with self._changed:
                if self._stop_reason:
                    return
                if request is not None and len(self._waiting) < WAITING:
                    self._waiting[request.request_id] = _Waiting(number, request)
                    self._become("NEEDS_YOU")
                    self._add(kind="REQUEST", turn_id=self._turn_id, request=request)
                    return
            # Not something the owner can see completely, so it is not something the owner can allow.
            self._write({"id": number, "result": {"decision": "decline"}})
        else:
            # This also covers a request for sign-in tokens: Panestria has none and gives none.
            self._write({"id": number, "error": {"code": -32601, "message": "not supported"}})
        with self._changed:
            self._add(kind="NOTICE", turn_id=self._turn_id, text=f"refused: {method}"[:256])

    def _close_request(self, request_id: str) -> None:
        if self._waiting.pop(request_id, None) is None:
            return
        self._add(kind="REQUEST_CLOSED", turn_id=self._turn_id, text=request_id)
        if not self._waiting and self._state == "NEEDS_YOU":
            self._become("WORKING")

    def _limit(self, name: str, window: dict[str, Any]) -> ThreadLimit:
        used = window.get("usedPercent")
        try:
            return ThreadLimit(
                name=name,
                used_percent=min(used, 100) if type(used) is int else used,  # type: ignore[arg-type]
                window_minutes=window.get("windowDurationMins"),
                resets_at=window.get("resetsAt"),
            )
        except ValueError:
            raise ThreadProtocolError("limit_invalid") from None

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

    def __init__(self, thread: CodexThread) -> None:
        self._thread = thread

    def __enter__(self) -> None:
        return None

    def __exit__(self, kind: object, error: BaseException | None, trace: object) -> None:
        if isinstance(error, ThreadProtocolError):
            self._thread._stop(str(error))


def _result(status: object, error: object) -> TurnResult:
    if status == "completed":
        return "DONE"
    if status == "interrupted":
        return "INTERRUPTED"
    if status != "failed":
        raise ThreadProtocolError("turn_status_unknown")
    info = error.get("codexErrorInfo") if isinstance(error, dict) else None
    if info == "unauthorized":
        return "SIGN_IN_NEEDED"
    return "LIMIT_REACHED" if info in ("usageLimitExceeded", "rateLimitExceeded") else "FAILED"


def _untrusted(folder: str) -> dict[str, dict[str, str]]:
    """Codex also takes the trust of the repository above a folder, and of the path behind a link."""
    paths = {Path(folder), Path(os.path.realpath(folder))}
    return {str(path): {"trust_level": "untrusted"} for one in paths for path in (one, *one.parents)}


def _same(one: object, other: object) -> bool:
    return type(one) is type(other) and one == other


def _size(event: ThreadEvent) -> int:
    request = event.request
    asked = 0 if request is None else len(request.command) + len(request.reason) + _change_chars(request.files)
    return len(event.text) + sum(map(len, event.files)) + asked


def _change_chars(changes: tuple[FileChange, ...] | None) -> int:
    return sum(len(change.path) + len(change.diff) for change in changes or ())


def _changes(value: object, folder: str) -> tuple[FileChange, ...] | None:
    """The announced change, or None when it is too large to show completely."""
    if not isinstance(value, list):
        raise ThreadProtocolError("changes_invalid")
    if len(value) > FILES:
        return None
    found = []
    for entry in map(_object, value):
        kind = _object(entry.get("kind"))
        path, diff = entry.get("path"), entry.get("diff")
        if not isinstance(path, str) or not isinstance(diff, str):
            raise ThreadProtocolError("changes_invalid")
        # A file that is also moved has a second path, which the common form cannot show.
        if len(diff) > TEXT_CHARS or not 0 < len(path) <= 4096 or kind.get("move_path") is not None:
            return None
        if kind.get("type") not in ("add", "update", "delete"):
            raise ThreadProtocolError("changes_invalid")
        # Codex names files as it sees them, so its folder must have the same path here.
        target = posixpath.join(folder, path)
        found.append(
            FileChange(
                path=path,
                change=kind["type"],
                diff=diff,
                replaces_a_file=kind["type"] == "add" and os.path.lexists(target),
                outside_the_project=not Path(os.path.realpath(target)).is_relative_to(os.path.realpath(folder)),
            )
        )
    return tuple(found)


def _read_request(
    request_id: str, method: str, params: dict[str, Any], changes: tuple[FileChange, ...] | None
) -> ThreadRequest | None:
    """The request in the common form, or None when the owner could not see all of it."""
    reason, reason_cut = _text(params.get("reason"), 4096)
    if params.keys() - (_FILE_FIELDS if method == _FILE_CHANGE else _COMMAND_FIELDS):
        return None
    common: dict[str, Any] = {
        "request_id": request_id,
        "thread_id": params.get("threadId"),
        "turn_id": params.get("turnId"),
        "item_id": _name(params.get("itemId")),
        "reason": reason,
        "reason_shortened": reason_cut,
        "can_leave_agent_sandbox": True,
    }
    if method == _FILE_CHANGE:
        # `grantRoot` would allow all later writes below a folder.
        if not changes or params.get("grantRoot") is not None:
            return None
        return ThreadRequest(kind="FILES", files=changes, **common)
    command, command_cut = _text(params.get("command"))
    folder, folder_cut = _text(params.get("cwd"), 4096)
    if (
        not command
        or command_cut
        or not folder
        or folder_cut
        or params.get("approvalId") is not None  # One of several commands inside an allowed one.
        or params.get("environmentId") not in (None, "local")
        or params.get("kind", "command") != "command"
        or params.get("networkApprovalContext") is not None
        or params.get("additionalPermissions") is not None
    ):
        return None
    return ThreadRequest(kind="COMMAND", command=command, folder=folder, **common)
