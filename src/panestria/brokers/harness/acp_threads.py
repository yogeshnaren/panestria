"""One thread through the Agent Client Protocol, version 1: JSON-RPC messages, one per line, over stdio.

Several vendors speak it. `Vendor` has what differs, and only a vendor that was looked at gets one. The caller supplies
an already-approved isolated launch, never model-generated argv, and has checked the version of the program: the
protocol does not have to report it.

The protocol does not promise that an agent asks before it acts, nor that a request is complete. Cursor allows some
work by itself, for example reading, and everything that its settings allow. So the container around the program is the
only boundary, and its settings must come from Panestria. A request that is known not to show everything is declined.
"""

from __future__ import annotations

import os
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from panestria.brokers.harness.agent_thread import (
    ITEMS,
    WAITING,
    AgentLaunch,
    AgentThread,
    ThreadProtocolError,
    _name,
    _object,
    _prose,
    _same,
    _Waiting,
)
from panestria.contracts.threads import (
    TEXT_CHARS,
    AgentKind,
    FileChange,
    ThreadCapabilities,
    ThreadRequest,
    TurnResult,
)

_PROTOCOL = 1
_SIGN_IN_NEEDED = -32000
_RESULTS: dict[str, TurnResult] = {
    "end_turn": "DONE",
    "cancelled": "INTERRUPTED",
    "refusal": "FAILED",
    "max_tokens": "LIMIT_REACHED",
    "max_turn_requests": "LIMIT_REACHED",
}
_CONTEXT_LINES = 3
# What a request can have. Anything else may say something about it that the owner would not see.
_ASK = {"sessionId", "toolCall", "options"}
_CALL = {"toolCallId", "title", "kind", "status", "content"}
_DIFF = {"type", "path", "oldText", "newText"}


@dataclass(frozen=True)
class Vendor:
    agent: AgentKind
    version: str  # The one that was looked at.
    sign_in: str | None  # The method that uses a sign-in that exists already.
    # What a request says in its title, which is made for people. None: it does not have the form that was looked at.
    command: Callable[[str], str | None]
    change: Callable[[str, str | None, str | None], tuple[str, str] | None]

    @property
    def capabilities(self) -> ThreadCapabilities:
        return ThreadCapabilities(
            agent=self.agent,
            version=self.version,
            resume=True,
            steer=False,
            interrupt=True,
            asks_owner=True,
            limits=False,
        )


def _cursor_command(title: str) -> str | None:
    """Cursor puts the command between two backticks, and a backslash before each backtick of the command itself."""
    body = title[1:-1]
    if len(title) < 3 or title[0] != "`" or title[-1] != "`" or re.search(r"(?<!\\)`", body):
        return None
    return body.replace("\\`", "`")


def _cursor_change(title: str, path: str | None, old: str | None) -> tuple[str, str] | None:
    """The kind of change and its file. Without a path there is no diff, and only a deletion has none."""
    if path is None:
        deleted = re.fullmatch(r"Delete `(.+)`", title, re.DOTALL)
        return None if deleted is None else ("delete", deleted[1])
    if title == f"Write {path}" and not old:
        return "add", path
    # Cursor does not always know what was in the file. Then nobody can see what would be lost.
    return ("update", path) if title == f"Edit `{path}`" and old is not None else None


CURSOR = Vendor(
    agent="cursor",
    version="2026.05.04",
    sign_in="cursor_login",
    command=_cursor_command,
    change=_cursor_change,
)


@dataclass
class _Tool:
    """One use of a tool. An agent announces it while it still writes the input, so only a request confirms that.

    Cursor does not announce what a helper agent of its own does. Then the request is the first to name it.
    """

    kind: str
    command: str = ""
    path: str = ""
    confirmed: bool = False
    refused: bool = False
    allowed: bool = False
    announced: bool = True


@dataclass(frozen=True)
class _Asked(_Waiting):
    allow: str
    decline: str | None


class AcpThread(AgentThread):
    _ENVELOPE = {"jsonrpc": "2.0"}

    def __init__(self, vendor: Vendor, launch: AgentLaunch, *, answer_seconds: float = 30.0) -> None:
        self._vendor = vendor
        self._prompt: int | None = None  # The number of the message whose answer ends the turn.
        self._turns = 0
        self._tools: dict[str, _Tool] = {}
        self._said = ""  # The agent's message so far. It arrives in pieces.
        self._said_cut = False
        self._stopping = False  # The owner stopped this turn.
        self._acting = threading.RLock()  # What the owner does reaches the program in the order in which it is noted.
        super().__init__(launch, answer_seconds=answer_seconds)

    # What the owner or the kernel asks for.

    def open(self) -> str:
        return self._begin("session/new", None)

    def resume(self, thread_id: str) -> str:
        return self._begin("session/load", _name(thread_id))

    def send(self, text: str) -> None:
        """Start a turn. The program confirms it only with the end of the turn."""
        text = self._checked(text)
        with self._acting:
            self._send(text)

    def _send(self, text: str) -> None:
        with self._changed:
            if self._thread_id is None or self._state not in ("IDLE", "STILL_RUNNING"):
                raise ThreadProtocolError("thread_not_idle")
            self._next_id += 1
            self._turns += 1
            number = self._prompt = self._next_id
            self._stopping = False
            self._turn_id = str(self._turns)
            self._become("WORKING")
            self._add(kind="TURN_STARTED", turn_id=self._turn_id)
            session = self._thread_id
        prompt = {"sessionId": session, "prompt": [{"type": "text", "text": text}]}
        self._write({"id": number, "method": "session/prompt", "params": prompt})

    def steer(self, text: str) -> None:
        raise ThreadProtocolError("steer_not_supported")

    def interrupt(self) -> None:
        """Ask the agent to stop the turn. It has stopped when TURN_ENDED arrives, not before."""
        with self._acting:
            self._interrupt()

    def _interrupt(self) -> None:
        with self._changed:
            if self._thread_id is None or self._prompt is None:
                raise ThreadProtocolError("no_turn_running")
            self._stopping = True
            waiting = list(self._waiting.values())
            for one in waiting:
                self._close_request(one.request.request_id)
                self._refuse(one.request.item_id)
            session = self._thread_id
        self._write({"method": "session/cancel", "params": {"sessionId": session}})
        for one in waiting:  # The protocol wants an answer to each.
            self._cancel(one.number)

    def answer(self, request_id: str, request_sha256: str, allow: bool) -> None:
        """Answer one request, once. The agent also offers to allow later requests; that is never sent."""
        with self._acting:
            with self._changed:  # Otherwise the turn could end in between.
                waiting = self._take_request(request_id, request_sha256)
                assert isinstance(waiting, _Asked)
                if allow:
                    self._allow(waiting.request)
                else:
                    self._refuse(waiting.request.item_id)
            self._select(waiting.number, waiting.allow if allow else waiting.decline)

    # The connection.

    def _begin(self, method: str, expected: str | None) -> str:
        with self._changed:
            if self._thread_id is not None or self._next_id:
                raise ThreadProtocolError("thread_already_open")
        none = {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}
        hello = self._ask(
            "initialize",
            {
                "protocolVersion": _PROTOCOL,
                "clientCapabilities": none,
                "clientInfo": {"name": "panestria", "title": "Panestria", "version": "0"},
            },
        )
        with self._guard():
            offered = _object(hello.get("result"))
            if (
                offered.get("protocolVersion") != _PROTOCOL
                or _object(offered.get("agentCapabilities")).get("loadSession") is not True
            ):
                raise ThreadProtocolError("version_not_tested")
        if self._vendor.sign_in is not None:
            self._begun(self._ask("authenticate", {"methodId": self._vendor.sign_in}), "sign_in_needed")
        params: dict[str, Any] = {"cwd": self._folder, "mcpServers": []}
        if expected is not None:
            params["sessionId"] = expected
        answer = self._ask(method, params, opening=(expected,))
        refused = _object(answer.get("error") or {}).get("code") == _SIGN_IN_NEEDED
        self._begun(answer, "sign_in_needed" if refused else "thread_refused")
        thread_id = self.thread_id
        if thread_id is None:  # The reader stopped the thread, and the caller must not get an id.
            raise ThreadProtocolError(self.stop_reason or "answer_invalid")
        return thread_id

    def _begun(self, answer: dict[str, Any], reason: str) -> None:
        if "error" in answer:
            self._stop(reason)
            raise ThreadProtocolError(reason)

    def _opened(self, answer: dict[str, Any], expected: str | None) -> None:
        result = _object(answer.get("result") or {})  # The answer to `session/load` may be empty.
        thread_id = _name(result.get("sessionId")) if expected is None else expected
        with self._changed:
            self._thread_id = thread_id

    def _select(self, number: int | str, option: str | None) -> None:
        if option is None:
            self._cancel(number)
        else:
            self._write({"id": number, "result": {"outcome": {"outcome": "selected", "optionId": option}}})

    def _cancel(self, number: int | str) -> None:
        self._write({"id": number, "result": {"outcome": {"outcome": "cancelled"}}})

    # What the agent says.

    def _answered(self, number: int, message: dict[str, Any]) -> None:
        with self._changed:
            if number != self._prompt:
                super()._answered(number, message)
                return
            if "error" in message:
                error = _object(message["error"])
                result: TurnResult = "SIGN_IN_NEEDED" if error.get("code") == _SIGN_IN_NEEDED else "FAILED"
                text, shortened = _prose(error.get("message"))
            else:
                reason = _object(message.get("result")).get("stopReason")
                if not isinstance(reason, str) or reason not in _RESULTS:
                    raise ThreadProtocolError("turn_status_unknown")
                result, text, shortened = _RESULTS[reason], "", False
            self._flush()
            for request_id in tuple(self._waiting):
                self._close_request(request_id)
            turn_id, self._turn_id, self._prompt = self._turn_id, None, None
            self._tools = {key: tool for key, tool in self._tools.items() if key in self._commands}
            self._rest()
            self._add(
                kind="TURN_ENDED",
                turn_id=turn_id,
                text=text,
                shortened=shortened,
                result=result,
                still_running=len(self._commands),
            )

    def _notice(self, method: str, params: dict[str, Any]) -> None:
        with self._changed:
            # Before the thread is open, `session/load` repeats the whole history, which Panestria has already.
            if method != "session/update" or self._thread_id is None:
                return
            if params.get("sessionId") != self._thread_id:
                raise ThreadProtocolError("other_thread_reported")
            update = _object(params.get("update"))
            kind = update.get("sessionUpdate")
            if kind == "agent_message_chunk":
                self._piece(_object(update.get("content")))
            elif kind == "tool_call":
                self._flush()
                self._tool(update)
            elif kind == "tool_call_update":
                self._flush()
                self._tool_changed(update)

    def _piece(self, content: dict[str, Any]) -> None:
        if content.get("type") != "text":
            return
        piece, _ = _prose(content.get("text"), TEXT_CHARS)
        if self._prompt is None and piece:
            raise ThreadProtocolError("unexpected_turn")  # Nobody asked it to work.
        kept = piece[: TEXT_CHARS - len(self._said)]
        self._said_cut |= len(kept) < len(str(content.get("text") or ""))
        self._said += kept

    def _flush(self) -> None:
        """Call with the lock held. The message is complete when something else follows."""
        if self._said:
            self._add(kind="MESSAGE", turn_id=self._turn_id, text=self._said, shortened=self._said_cut)
        self._said, self._said_cut = "", False

    def _last_words(self) -> None:
        self._flush()

    def _tool(self, update: dict[str, Any]) -> None:
        tool_id = _name(update.get("toolCallId"))
        if self._prompt is None:
            raise ThreadProtocolError("unexpected_turn")
        known = self._tools.get(tool_id)
        if known is not None and known.announced:
            raise ThreadProtocolError("tool_id_reused")
        if known is not None and known.confirmed:
            known.announced = True  # A request came first, and says more.
            return
        if len(self._tools) >= ITEMS and known is None:
            raise ThreadProtocolError("too_many_tools")
        given = update.get("rawInput")
        given = given if isinstance(given, dict) else {}
        kind, command, path = update.get("kind", "other"), given.get("command"), given.get("path")
        self._tools[tool_id] = _Tool(
            kind if isinstance(kind, str) else "other",
            command if isinstance(command, str) else "",
            path if isinstance(path, str) else "",
            refused=known is not None,  # A request that could not be shown came first.
        )
        if kind == "execute" and known is None:
            self._commands.add(tool_id)

    def _tool_changed(self, update: dict[str, Any]) -> None:
        tool_id, status = _name(update.get("toolCallId")), update.get("status")
        tool = self._tools.get(tool_id)
        if tool is None or status not in ("completed", "failed"):
            return
        told = update.get("rawOutput")
        told = told if isinstance(told, dict) else {}
        if tool.refused and not told and not update.get("content"):
            del self._tools[tool_id]  # Cursor calls also this completed. It only says that nothing happened.
            return
        if tool.kind == "execute":
            code = told.get("exitCode")
            text, shortened = _prose(tool.command)
            self._commands.discard(tool_id)
            del self._tools[tool_id]
            if self._state == "STILL_RUNNING":
                self._rest()
            self._add(
                kind="COMMAND",
                turn_id=self._turn_id,
                text=text,
                shortened=shortened or not tool.confirmed,
                exit_code=code if type(code) is int else None,
            )
            return
        del self._tools[tool_id]
        if tool.kind in ("edit", "delete", "move"):
            parts = update.get("content")
            paths = [_object(part).get("path") for part in parts] if isinstance(parts, list) else []
            told_path = next((path for path in paths if isinstance(path, str)), None)
            path = tool.path if told_path is None else told_path
            files = (path,) if 0 < len(path) <= 4096 else ()
            sure = bool(files) and (tool.confirmed or told_path is not None)
            # Without a result, Cursor has only stopped. It also calls that completed.
            text = "ended without a result" if status == "completed" and not parts else str(status)
            self._add(kind="FILES", turn_id=self._turn_id, files=files, text=text, shortened=not sure)

    def _request(self, number: int | str, method: str, params: dict[str, Any]) -> None:
        if method != "session/request_permission":
            # Files and terminals of Panestria's own computer were not offered, and nothing else is.
            self._write({"id": number, "error": {"code": -32601, "message": "not supported"}})
            self._refused(method)
            return
        allow, decline = _options(params.get("options"))
        request = None
        with self._changed:
            if any(_same(waiting.number, number) for waiting in self._waiting.values()):
                raise ThreadProtocolError("request_id_reused")
            self._flush()
            ours = params.get("sessionId") == self._thread_id
            known = ours and self._prompt is not None and not params.keys() - _ASK
            if known and allow is not None and not self._stopping and len(self._waiting) < WAITING:
                self._asked += 1
                call = _object(params.get("toolCall"))
                try:
                    request = self._read_request(str(self._asked), call) if self._may_begin(call) else None
                except ValueError:  # For example half a letter, which no page can show.
                    request = None
            if self._stop_reason:
                return
            if request is not None and allow is not None:
                self._confirm(request)
                self._waiting[request.request_id] = _Asked(number, request, allow, decline)
                self._become("NEEDS_YOU")
                self._add(kind="REQUEST", turn_id=self._turn_id, request=request)
                return
            if ours:
                call = _object(params.get("toolCall"))
                self._refuse(_name(call.get("toolCallId")), str(call.get("kind")))
        # Not something the owner can see completely, so it is not something the owner can allow.
        self._select(number, decline)
        self._refused(method)

    def _may_begin(self, call: dict[str, Any]) -> bool:
        """One tool asks for one thing at a time. Otherwise the history could name the wrong one."""
        tool_id = _name(call.get("toolCallId"))
        if (tool := self._tools.get(tool_id)) is None:
            return len(self._tools) < ITEMS
        return not tool.allowed and all(waiting.request.item_id != tool_id for waiting in self._waiting.values())

    def _confirm(self, request: ThreadRequest) -> None:
        """Only the request has all of it, whether the tool was announced or not."""
        kind = "execute" if request.kind == "COMMAND" else "edit"
        tool = self._tools.setdefault(request.item_id, _Tool(kind, announced=False))
        tool.kind, tool.command, tool.confirmed = kind, request.command, True
        if kind != "execute":
            self._commands.discard(request.item_id)
        tool.path = request.files[0].path if request.files else ""

    def _allow(self, request: ThreadRequest) -> None:
        """What the owner allows can happen now, also when it was not announced, or was refused before."""
        with self._changed:
            self._confirm(request)  # Once more: the agent may have reported an end while it waited.
            tool = self._tools[request.item_id]
            tool.allowed, tool.refused = True, False
            if request.kind == "COMMAND":
                self._commands.add(request.item_id)

    def _refuse(self, tool_id: str, kind: str = "other") -> None:
        """A refused command does not run, unless the agent reports a result of it."""
        with self._changed:
            tool = self._tools.get(tool_id)
            if tool is not None and tool.allowed:
                return  # An earlier request for it was allowed, so it can have run.
            self._commands.discard(tool_id)
            if tool is not None:
                tool.refused = True
            elif len(self._tools) < ITEMS:
                self._tools[tool_id] = _Tool(kind, refused=True, announced=False)

    def _refused(self, method: str) -> None:
        with self._changed:
            self._add(kind="NOTICE", turn_id=self._turn_id, text=f"refused: {method}"[:256])

    def _read_request(self, request_id: str, call: dict[str, Any]) -> ThreadRequest | None:
        """The request in the common form, or None when the owner could not see all of it."""
        tool_id, title, kind = _name(call.get("toolCallId")), call.get("title"), call.get("kind")
        content = call.get("content")
        if call.keys() - _CALL or not isinstance(content, list | None):
            return None
        parts = [_object(part) for part in content] if isinstance(content, list) else []
        common: dict[str, Any] = {
            "request_id": request_id,
            "thread_id": self._thread_id,
            "turn_id": self._turn_id,
            "item_id": tool_id,
            "can_leave_agent_sandbox": True,
        }
        if not isinstance(title, str):
            return None
        if kind == "execute":
            command = self._vendor.command(title)
            if not command or len(command) > TEXT_CHARS:
                return None
            reason, cut = _said_in(parts)
            return ThreadRequest(
                **common,
                kind="COMMAND",
                command=command,
                folder=self._folder,
                folder_is_told=False,
                reason=reason,
                reason_shortened=cut,
            )
        if kind != "edit" or len(parts) > 1:
            return None
        path = old = None
        new: object = ""
        if parts:
            path, old, new = parts[0].get("path"), parts[0].get("oldText"), parts[0].get("newText")
            if (
                parts[0].keys() - _DIFF
                or parts[0].get("type") != "diff"
                or not isinstance(path, str)
                or not isinstance(old, str | None)
            ):
                return None
        found = self._vendor.change(title, path, old)
        if found is None or not isinstance(new, str):
            return None
        if found[0] == "add" and not new:  # Cursor also says this when it does not know the text.
            return None
        change = self._change(found[1], found[0], _diff(old or "", new) if parts else "")
        if change is None:
            return None
        return ThreadRequest(**common, kind="FILES", files=(change,))

    def _change(self, path: str, change: str, diff: str) -> FileChange | None:
        if not 0 < len(path) <= 4096 or len(diff) > TEXT_CHARS:
            return None
        target = os.path.join(self._folder, path)
        return FileChange(
            path=path,
            change=change,  # type: ignore[arg-type]
            diff=diff,
            replaces_a_file=change == "add" and os.path.lexists(target),
            outside_the_project=not Path(os.path.realpath(target)).is_relative_to(os.path.realpath(self._folder)),
        )


def _options(value: object) -> tuple[str | None, str | None]:
    """The one way to allow this request alone, and the way to decline it. Several ways to allow are a question."""
    if not isinstance(value, list):
        raise ThreadProtocolError("options_invalid")
    found: dict[str, list[str]] = {"allow_once": [], "reject_once": []}
    names = [_name(_object(option).get("optionId")) for option in value]
    if len(set(names)) < len(names):  # Then nobody knows which of them an answer would choose.
        return None, None
    for name, option in zip(names, value, strict=True):
        if option.get("kind") in found:
            found[option["kind"]].append(name)
    allow, decline = found["allow_once"], found["reject_once"]
    return allow[0] if len(allow) == 1 else None, decline[0] if decline else None


def _said_in(parts: list[dict[str, Any]]) -> tuple[str, bool]:
    found = [_object(part.get("content")).get("text") for part in parts if part.get("type") == "content"]
    texts = [text for text in found if isinstance(text, str)]
    text = "\n".join(texts)
    return text[:4096], len(text) > 4096 or len(texts) != len(parts)


def _diff(old: str, new: str) -> str:
    """Everything between the first and the last line that differ. One pass, whatever the agent sends."""
    before, after = _lines(old), _lines(new)
    start = 0
    while start < min(len(before), len(after)) and before[start] == after[start]:
        start += 1
    end = 0
    while end < min(len(before), len(after)) - start and before[-1 - end] == after[-1 - end]:
        end += 1
    first, last = max(0, start - _CONTEXT_LINES), max(0, end - _CONTEXT_LINES)
    removed, added = before[start : len(before) - end], after[start : len(after) - end]
    sizes = (len(before) - last - first, len(after) - last - first)
    head = f"@@ -{first + 1},{sizes[0]} +{first + 1},{sizes[1]} @@\n"
    marked = [(" ", before[first:start]), ("-", removed), ("+", added), (" ", after[len(after) - end :][: end - last])]
    return head + "".join(sign + line for sign, lines in marked for line in lines)


def _lines(text: str) -> list[str]:
    """Only a line feed ends a line. A missing one at the end is said, because it is a difference too."""
    lines = [line + "\n" for line in text.split("\n")]
    last = lines.pop()
    return lines if last == "\n" else [*lines, last + "\\ No newline at end of file\n"]
