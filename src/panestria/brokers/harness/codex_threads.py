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

import math
import os
import posixpath
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from panestria.brokers.harness.agent_thread import (
    ITEMS,
    WAITING,
    AgentLaunch,
    AgentThread,
    ThreadProtocolError,
    _change_chars,
    _name,
    _object,
    _same,
    _text,
    _Waiting,
)
from panestria.contracts.threads import (
    FILES,
    TEXT_CHARS,
    FileChange,
    ThreadCapabilities,
    ThreadLimit,
    ThreadRequest,
    TurnResult,
)

__all__ = ["CAPABILITIES", "CODEX_VERSION", "AgentLaunch", "CodexThread", "ThreadProtocolError"]

CODEX_VERSION = "0.163.0"
CAPABILITIES = ThreadCapabilities(
    agent="codex", version=CODEX_VERSION, resume=True, steer=True, interrupt=True, asks_owner=True, limits=True
)
CHANGE_CHARS = 8 * 1024 * 1024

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
_WHAT_RUNS = "thread/backgroundTerminals/list"
# Seen with 0.163.0: a command that was allowed 0.04 seconds before the stop of its turn ran, and was never listed.
_BEGINS_SECONDS = 2.0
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


@dataclass
class _Command:
    turn_id: str
    text: str
    shortened: bool
    allowed: float  # When it could begin: as it was announced, or at the owner's last yes.


class CodexThread(AgentThread):
    def __init__(self, launch: AgentLaunch, *, answer_seconds: float = 30.0) -> None:
        self._sent_turn: str | None = None  # Set by the answer to our message, which can come before its notice.
        self._ended_turns: deque[str] = deque(maxlen=64)
        self._changes: dict[str, tuple[FileChange, ...] | None] = {}  # None: not completely showable.
        self._allowed_changes: dict[str, tuple[str, ...]] = {}  # The files of each one without a result.
        self._told: dict[str, _Command] = {}  # What is known about each command in `_commands`.
        self._looking: tuple[int, frozenset[str]] | None = None  # The number of our question, and what it is about.
        super().__init__(launch, answer_seconds=answer_seconds)

    # What the owner or the kernel asks for.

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
        waiting = self._take_request(request_id, request_sha256)
        with self._changed:
            item_id = waiting.request.item_id
            if not allow:
                self._over(item_id)
            elif waiting.request.kind == "FILES":
                self._allowed_changes[item_id] = tuple(change.path for change in waiting.request.files)
            elif item_id in self._told:
                self._told[item_id].allowed = time.monotonic()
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
        return [{"type": "text", "text": self._checked(text)}]

    def _running(self) -> tuple[str, str]:
        """Codex answers a message a moment before the turn can be steered or stopped, so wait for its notice."""
        with self._changed:
            self._changed.wait_for(lambda: self._turn_id or self._state != "WORKING", self._answer_seconds)
            if self._thread_id is None or self._turn_id is None:
                raise ThreadProtocolError("no_turn_running")
            return self._thread_id, self._turn_id

    # What Codex says.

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
            for request_id, waiting in tuple(self._waiting.items()):
                self._over(waiting.request.item_id)  # It never ran, and Codex says nothing about it any more.
                self._close_request(request_id)
            self._changes.clear()
            for files in self._allowed_changes.values():  # Codex does not say whether they were still written.
                self._add(kind="FILES", turn_id=turn_id, files=files, text="ended without a result")
            self._allowed_changes.clear()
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
            for command in self._told.values():
                if time.monotonic() - command.allowed < _BEGINS_SECONDS:
                    command.allowed = math.inf  # Nobody can find out whether it runs, so it counts until the end.
            asked = frozenset(item_id for item_id, command in self._told.items() if command.allowed < math.inf)
            if not asked:
                return
            self._next_id += 1
            number, self._looking = self._next_id, (self._next_id, asked)
        self._write(self._question(number, _WHAT_RUNS, {"threadId": self.thread_id}))

    def _answered(self, number: int, message: dict[str, Any]) -> None:
        with self._changed:
            if self._looking is None or number != self._looking[0]:
                super()._answered(number, message)
                return
            (_, asked), self._looking = self._looking, None
            result = _object(message.get("result") or {})
            if not isinstance(result.get("data"), list) or result.get("nextCursor") is not None:
                return  # Then nobody knows, and they still count as running.
            running = {_name(_object(one).get("itemId")) for one in result["data"]}
            # The script of the agent that wanted them has ended before they began. Codex does not report that.
            for item_id in sorted((asked & self._commands) - running):
                gone = self._told[item_id]
                self._over(item_id)
                self._add(kind="COMMAND", turn_id=gone.turn_id, text=gone.text, shortened=gone.shortened)

    def _over(self, item_id: str) -> None:
        """Call with the lock held."""
        self._commands.discard(item_id)
        self._told.pop(item_id, None)
        if self._state == "STILL_RUNNING":
            self._rest()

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
                self._allowed_changes.pop(item_id, None)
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
                text, shortened = _text(item.get("command"), 4096)
                self._told[_name(item.get("id"))] = _Command(turn_id, text, shortened, time.monotonic())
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
                self._over(_name(item.get("id")))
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
