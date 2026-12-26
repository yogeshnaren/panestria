"""One Claude Code thread through `claude -p` with JSON messages, one per line, over stdio.

The caller supplies an already-approved isolated launch, never model-generated argv, and this module adds the fixed
arguments. They leave out everything that a project or the owner's own settings could change: permissions, hooks, MCP
servers, skills and slash commands. This is protocol control, not an OS security boundary.

Claude Code reads files inside the project, and runs commands that it holds to be only reading, without a question.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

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
from panestria.contracts.threads import TEXT_CHARS, FileChange, ThreadCapabilities, ThreadRequest, TurnResult

__all__ = ["CAPABILITIES", "CLAUDE_VERSION", "ClaudeThread"]

CLAUDE_VERSION = "2.1.273"
CAPABILITIES = ThreadCapabilities(
    agent="claude-code",
    version=CLAUDE_VERSION,
    resume=True,
    steer=True,
    interrupt=True,
    asks_owner=True,
    limits=False,
)
_TOOLS = ("Bash", "Edit", "Read", "Write")
_ARGUMENTS = (
    *("--print", "--verbose", "--input-format", "stream-json", "--output-format", "stream-json"),
    "--replay-user-messages",  # So a message is known to have been read.
    *("--permission-mode", "manual", "--permission-prompt-tool", "stdio"),
    *("--restricted", "--setting-sources", "", "--strict-mcp-config", "--disable-slash-commands"),
    *("--tools", ",".join(_TOOLS)),
)
# What a tool may be asked with. Something else could change what the owner allows.
_INPUTS = {
    "Bash": {"command", "description", "timeout", "run_in_background", "dangerouslyDisableSandbox"},
    "Edit": {"file_path", "old_string", "new_string", "replace_all"},
    "Write": {"file_path", "content"},
}
# Not shown to the owner, so not passed on either.
_HIDDEN = {"timeout": (int, float), "run_in_background": (bool,), "dangerouslyDisableSandbox": (bool,)}
_NO = {"behavior": "deny", "message": "The owner did not allow this."}
_NOT_DONE: dict[str, TurnResult] = {
    "authentication_failed": "SIGN_IN_NEEDED",
    "oauth_org_not_allowed": "SIGN_IN_NEEDED",
    "billing_error": "LIMIT_REACHED",
    "rate_limit": "LIMIT_REACHED",
}


@dataclass(frozen=True)
class _Tool:
    name: str
    text: str  # The command, or the file.
    refused: bool = False
    allowed: bool = False


@dataclass(frozen=True)
class _Asked(_Waiting):
    given: dict[str, Any]


class ClaudeThread(AgentThread):
    """`continues` is the id of the thread that `resume` continues. The program needs it when it starts."""

    def __init__(self, launch: AgentLaunch, *, continues: str | None = None, answer_seconds: float = 30.0) -> None:
        self._continues = continues
        try:
            self._own_id = str(uuid4() if continues is None else UUID(continues))
        except ValueError:
            raise ThreadProtocolError("name_expected") from None
        self._turns = 0
        self._tools: dict[str, _Tool] = {}
        self._unread: set[str] = set()  # Our messages that the agent has not read yet.
        self._error = ""
        self._stopping = False  # The owner stopped this turn.
        which = "--session-id" if continues is None else "--resume"
        argv = (*launch.argv, *_ARGUMENTS, which, self._own_id)
        super().__init__(replace(launch, argv=argv), answer_seconds=answer_seconds)

    # What the owner or the kernel asks for.

    def open(self) -> str:
        if self._continues is not None:
            raise ThreadProtocolError("other_thread_expected")
        return self._begin()

    def resume(self, thread_id: str) -> str:
        if self._continues is None or thread_id != self._own_id:
            raise ThreadProtocolError("other_thread_expected")
        return self._begin()

    def send(self, text: str) -> None:
        """Start a turn. TURN_STARTED says that it has begun."""
        text = self._checked(text)
        with self._acting:
            with self._changed:
                if self._thread_id is None or self._state not in ("IDLE", "STILL_RUNNING"):
                    raise ThreadProtocolError("thread_not_idle")
                self._become("WORKING")
                message_id = self._new_message()
            self._say(message_id, text)

    def steer(self, text: str) -> None:
        """Add a message to the running turn. The agent reads it after its next step, or as a turn of its own."""
        text = self._checked(text)
        with self._acting:
            with self._changed:
                if self._state not in ("WORKING", "NEEDS_YOU"):
                    raise ThreadProtocolError("no_turn_running")
                message_id = self._new_message()
            self._say(message_id, text)

    def interrupt(self) -> None:
        """Ask the agent to stop the turn. It has stopped when TURN_ENDED arrives, not before."""
        with self._acting:
            self._interrupt()

    def _interrupt(self) -> None:
        with self._changed:
            if self._state not in ("WORKING", "NEEDS_YOU"):
                raise ThreadProtocolError("no_turn_running")
            unread = tuple(self._unread)
            turn_id, stopped = self._turn_id, self._stopping
            self._stopping = True
            waiting = self._take_back()  # The program does it too, but a yes must not overtake that.
        # A message that was not read yet would start a turn after the stop. One that is read in the meantime belongs to
        # the turn that the stop ends.
        try:
            for message_id in unread:
                self._control("cancel_async_message", {"message_uuid": message_id}, "interrupt_refused")
            self._control("interrupt", {}, "interrupt_refused")
        except ThreadProtocolError:
            with self._changed:
                self._stopping = stopped and self._turn_id == turn_id  # An earlier stop still counts.
            for one in waiting:  # The turn goes on, and still waits for them.
                self._reply(one.number, _NO)
            raise
        with self._changed:
            waiting = self._take_back()  # Another turn can have begun, and asked, while the stop was on its way.
            self._rest_if_nothing_is_left()  # It was stopped before a turn began.
        for one in waiting:
            self._reply(one.number, _NO)

    def _take_back(self) -> tuple[_Waiting, ...]:
        waiting = tuple(self._waiting.values())
        for one in waiting:
            self._close_request(one.request.request_id)
            self._refuse(one.request.item_id)
        return waiting

    def _rest_if_nothing_is_left(self) -> None:
        if self._turn_id is None and not self._unread and self._state == "WORKING":
            self._stopping = False
            self._rest()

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
            self._reply(waiting.number, {"behavior": "allow", "updatedInput": waiting.given} if allow else _NO)

    # The connection.

    def _begin(self) -> str:
        with self._changed:
            if self._thread_id is not None or self._next_id:
                raise ThreadProtocolError("thread_already_open")
        answer = self._ask("initialize", {"hooks": None}, opening=(self._own_id,))
        if "error" in answer:
            self._stop("thread_refused")
            raise ThreadProtocolError("thread_refused")
        thread_id = self.thread_id
        if thread_id is None:  # The reader stopped the thread, and the caller must not get an id.
            raise ThreadProtocolError(self.stop_reason or "answer_invalid")
        return thread_id

    def _opened(self, answer: dict[str, Any], expected: str | None) -> None:
        with self._changed:
            self._thread_id = expected

    def _new_message(self) -> str:
        """Noted together with the state, so that the end of an earlier message cannot make the thread idle."""
        message_id = str(uuid4())
        self._unread.add(message_id)
        return message_id

    def _say(self, message_id: str, text: str) -> None:
        # What begins with a slash is a command of the program, and would not reach the agent.
        message = {"role": "user", "content": "\n" + text if text.startswith("/") else text}
        self._write({"type": "user", "message": message, "parent_tool_use_id": None, "uuid": message_id})

    def _control(self, subtype: str, params: dict[str, Any], refused: str) -> None:
        if "error" in self._ask(subtype, params):
            raise ThreadProtocolError(refused)

    def _question(self, number: int, method: str, params: dict[str, Any] | None) -> dict[str, Any]:
        request = {"subtype": method} | (params or {})
        return {"type": "control_request", "request_id": str(number), "request": request}

    def _reply(self, number: int | str, response: dict[str, Any]) -> None:
        done = {"subtype": "success", "request_id": number, "response": response}
        self._write({"type": "control_response", "response": done})

    def _decline(self, number: int | str, tool_id: str) -> None:
        with self._changed:
            self._refuse(tool_id)
        self._reply(number, _NO)

    def _take(self, message: dict[str, Any]) -> None:
        kind = message.get("type")
        if kind == "control_response":
            answer = _object(message.get("response"))
            number, good = answer.get("request_id"), answer.get("subtype") == "success"
            if not isinstance(number, str):
                raise ThreadProtocolError("answer_invalid")
            if not re.fullmatch(r"[0-9]{1,9}", number):
                return  # The program repeats our answers to its requests. Our own numbers are the only ones like this.
            super()._take({"id": int(number)} | ({"result": answer} if good else {"error": answer}))
        elif kind == "control_request":
            request = _object(message.get("request"))
            self._request(_name(message.get("request_id")), str(request.get("subtype")), request)
        elif isinstance(kind, str):
            self._notice(kind, message)
        else:
            raise ThreadProtocolError("method_invalid")

    # What the agent says.

    def _notice(self, method: str, params: dict[str, Any]) -> None:
        with self._changed:
            if self._thread_id is None:
                if method == "result":  # For example, there is no such thread to continue.
                    raise ThreadProtocolError("thread_refused")
                return
            if params.get("session_id", self._thread_id) != self._thread_id:
                raise ThreadProtocolError("other_thread_reported")
            if method == "control_cancel_request":
                for one in tuple(self._waiting.values()):
                    if one.number == params.get("request_id"):
                        self._close_request(one.request.request_id)
                        self._refuse(one.request.item_id)
            elif method == "system":
                self._system(params)
            elif method == "assistant":
                self._error = str(params.get("error") or "")
                self._said(_object(params.get("message")).get("content"))
            elif method == "user":
                if params.get("isReplay") is True:
                    self._unread.discard(str(params.get("uuid")))
                else:
                    self._tool_results(_object(params.get("message")).get("content"), params.get("tool_use_result"))
            elif method == "command_lifecycle" and params.get("state") in ("cancelled", "completed"):
                self._unread.discard(str(params.get("command_uuid")))
                self._rest_if_nothing_is_left()  # The program took it back, or answered it without the agent.
            elif method == "result":
                self._turn_ended(params)

    def _system(self, params: dict[str, Any]) -> None:
        kind = params.get("subtype")
        if kind == "init":
            self._turn_started(params)
        elif kind == "background_tasks_changed":
            tasks = params.get("tasks")
            if not isinstance(tasks, list):
                raise ThreadProtocolError("tasks_invalid")
            running = {"task " + _name(_object(task).get("task_id")) for task in tasks}
            self._commands = {one for one in self._commands if not one.startswith("task ")} | running
            if self._state in ("IDLE", "STILL_RUNNING"):
                self._rest()

    def _turn_started(self, params: dict[str, Any]) -> None:
        """Every turn says how the program was set up. Turns also begin by themselves, when a command has ended."""
        tools = params.get("tools")
        if params.get("claude_code_version") != CLAUDE_VERSION:
            raise ThreadProtocolError("version_not_tested")
        if (
            params.get("permissionMode") != "default"  # Its other name is "manual".
            or not isinstance(tools, list)
            or not set(map(str, tools)) <= set(_TOOLS)
            or any(params.get(name) != [] for name in ("mcp_servers", "plugins", "skills", "slash_commands"))
        ):
            raise ThreadProtocolError("settings_not_accepted")
        if self._turn_id is not None:
            raise ThreadProtocolError("unexpected_turn")
        self._turns += 1
        self._turn_id = str(self._turns)
        self._error = ""
        self._become("WORKING")
        self._add(kind="TURN_STARTED", turn_id=self._turn_id)

    def _said(self, content: object) -> None:
        for part in map(_object, content if isinstance(content, list) else []):
            if self._turn_id is None:
                raise ThreadProtocolError("unexpected_turn")
            if part.get("type") == "text":
                text, shortened = _prose(part.get("text"))
                if text:
                    self._add(kind="MESSAGE", turn_id=self._turn_id, text=text, shortened=shortened)
            elif part.get("type") == "tool_use":
                tool_id, name, given = _name(part.get("id")), _name(part.get("name")), _object(part.get("input"))
                if tool_id in self._tools:
                    raise ThreadProtocolError("tool_id_reused")
                if len(self._tools) >= ITEMS:
                    raise ThreadProtocolError("too_many_tools")
                self._tools[tool_id] = _Tool(name, str(given.get("command" if name == "Bash" else "file_path") or ""))
                if name == "Bash":
                    self._commands.add(tool_id)

    def _tool_results(self, content: object, told: object) -> None:
        for part in map(_object, content if isinstance(content, list) else []):
            tool = self._tools.pop(str(part.get("tool_use_id")), None) if part.get("type") == "tool_result" else None
            if tool is None:
                continue
            self._commands.discard(str(part.get("tool_use_id")))
            failed = part.get("is_error") is True
            code = _exit_code(failed, told)
            # After a stop, Claude Code calls a command not executed that had already run for a while. So only what was
            # refused here counts as not done, and not even that when it has an exit code.
            if tool.refused and failed and code is None:
                continue
            if tool.name == "Bash":
                text, shortened = _prose(tool.text)
                self._add(
                    kind="COMMAND",
                    turn_id=self._turn_id,
                    text=text,
                    shortened=shortened,
                    exit_code=code,
                )
            elif tool.name in ("Edit", "Write"):
                self._add_files(tool, "failed" if failed else "completed")

    def _add_files(self, tool: _Tool, result: str) -> None:
        named = 0 < len(tool.text) <= 4096
        files = (tool.text,) if named else ()
        self._add(kind="FILES", turn_id=self._turn_id, files=files, text=result, shortened=not named)

    def _allow(self, request: ThreadRequest) -> None:
        """What the owner allows can happen now, also when it was refused before."""
        with self._changed:
            command = request.kind == "COMMAND"
            name, text = ("Bash", request.command) if command else ("Edit", request.files[0].path)
            self._tools[request.item_id] = _Tool(name, text, allowed=True)
            if command:
                self._commands.add(request.item_id)

    def _refuse(self, tool_id: str) -> None:
        tool = self._tools.get(tool_id)
        if tool is not None and tool.allowed:
            return  # An earlier request for it was allowed, so it can have run.
        self._commands.discard(tool_id)
        if tool is not None:
            self._tools[tool_id] = replace(tool, refused=True)

    def _turn_ended(self, params: dict[str, Any]) -> None:
        if self._turn_id is None:
            raise ThreadProtocolError("unexpected_turn")
        failed, reason = params.get("is_error"), str(params.get("terminal_reason"))
        result: TurnResult = "FAILED"
        if reason.startswith("aborted"):
            result = "INTERRUPTED"
        elif failed is not False:
            result = _NOT_DONE.get(self._error, "FAILED")
        elif reason == "completed":
            result = "DONE"
        told = params.get("result") if result not in ("DONE", "INTERRUPTED") else None
        text, shortened = _prose(told if isinstance(told, str) else None)
        for request_id in tuple(self._waiting):
            self._close_request(request_id)
        for tool in self._tools.values():
            if tool.allowed and tool.name != "Bash":
                self._add_files(tool, "ended without a result")
        self._stopping = False
        turn_id, self._turn_id = self._turn_id, None
        self._tools = {key: tool for key, tool in self._tools.items() if key in self._commands}
        if self._unread:
            self._become("WORKING")  # The agent begins with what it has not read yet.
        else:
            self._rest()
        self._add(
            kind="TURN_ENDED",
            turn_id=turn_id,
            text=text,
            shortened=shortened,
            result=result,
            still_running=len(self._commands),
        )

    def _request(self, number: int | str, method: str, params: dict[str, Any]) -> None:
        if method != "can_use_tool":
            refused = {"subtype": "error", "request_id": number, "error": "not supported"}
            self._write({"type": "control_response", "response": refused})
            self._refused(method)
            return
        tool_id, given = _name(params.get("tool_use_id")), _object(params.get("input"))
        with self._changed:
            if any(_same(waiting.number, number) for waiting in self._waiting.values()):
                raise ThreadProtocolError("request_id_reused")
            request = None
            free = not self._stopping and len(self._waiting) < WAITING
            if self._turn_id is not None and free and self._may_ask(tool_id):
                self._asked += 1
                try:
                    request = self._read_request(str(self._asked), tool_id, params.get("tool_name"), given)
                except ValueError:  # For example half a letter, which no page can show.
                    request = None
            if self._stop_reason:
                return
            if request is not None:
                # Only what the owner sees goes back. A command then runs with the program's own time limit, and not in
                # the background from its beginning.
                seen = {key: value for key, value in given.items() if key not in _HIDDEN}
                self._waiting[request.request_id] = _Asked(number, request, seen)
                self._become("NEEDS_YOU")
                self._add(kind="REQUEST", turn_id=self._turn_id, request=request)
                return
        # Not something the owner can see completely, so it is not something the owner can allow.
        self._decline(number, tool_id)
        self._refused(method)

    def _may_ask(self, tool_id: str) -> bool:
        """One tool asks for one thing at a time. Otherwise the history could name the wrong one."""
        tool = self._tools.get(tool_id)
        waits = any(waiting.request.item_id == tool_id for waiting in self._waiting.values())
        return tool is not None and not tool.allowed and not waits

    def _refused(self, method: str) -> None:
        with self._changed:
            self._add(kind="NOTICE", turn_id=self._turn_id, text=f"refused: {method}"[:256])

    def _read_request(self, request_id: str, tool_id: str, name: object, given: dict[str, Any]) -> ThreadRequest | None:
        """The request in the common form, or None when the owner could not see all of it."""
        if not isinstance(name, str) or name not in _INPUTS or not set(given) <= _INPUTS[name]:
            return None
        common: dict[str, Any] = {
            "request_id": request_id,
            "thread_id": self._thread_id,
            "turn_id": self._turn_id,
            "item_id": tool_id,
            "can_leave_agent_sandbox": True,
        }
        if name == "Bash":
            command, reason = given.get("command"), given.get("description", "")
            if not isinstance(command, str) or not 0 < len(command) <= TEXT_CHARS or not isinstance(reason, str):
                return None
            if any(type(given[key]) not in kinds for key, kinds in _HIDDEN.items() if key in given):
                return None
            return ThreadRequest(
                **common,
                kind="COMMAND",
                command=command,
                folder=self._folder,
                folder_is_told=False,  # An earlier command may have changed it.
                reason=reason[:4096],
                reason_shortened=len(reason) > 4096,
            )
        change = self._change(name, given)
        return None if change is None else ThreadRequest(**common, kind="FILES", files=(change,))

    def _change(self, name: str, given: dict[str, Any]) -> FileChange | None:
        path = given.get("file_path")
        old, new = ("", given.get("content")) if name == "Write" else (given.get("old_string"), given.get("new_string"))
        if not isinstance(path, str) or not 0 < len(path) <= 4096:
            return None
        if (
            not isinstance(old, str)
            or not isinstance(new, str)
            or not isinstance(given.get("replace_all", False), bool)
        ):
            return None
        # Without a new text, the program also takes the line feed that follows the old one. If it finds one anywhere,
        # it changes only such places, so "every place" would not be true.
        takes_line_feed = bool(old) and not new and not old.endswith("\n")
        if takes_line_feed and given.get("replace_all"):
            return None
        head = "the whole file"
        if old:
            head = "in every place that has it" if given.get("replace_all") else "in the one place that has it"
        ends = old[-1:] == "\n", new[-1:] == "\n"
        # Where one place is changed and both parts end alike, the last line needs no word about its end.
        tell = not old or not new or given.get("replace_all") is True or ends[0] != ends[1]
        diff = f"@@ {head} @@\n" + _marked("-", old, tell) + _marked("+", new, tell)
        if takes_line_feed:
            diff += "\\ If a line feed follows, it goes too\n"
        if len(diff) > TEXT_CHARS:
            return None
        target, whole = os.path.join(self._folder, path), not old
        return FileChange(
            path=path,
            change="add" if whole else "update",
            diff=diff,
            replaces_a_file=whole and os.path.lexists(target),
            outside_the_project=not Path(os.path.realpath(target)).is_relative_to(os.path.realpath(self._folder)),
        )


def _exit_code(failed: bool, told: object) -> int | None:
    """None when the program does not say how the command ended, for example because it goes on in the background."""
    if isinstance(told, dict):
        clear = told.get("interrupted") is False and not {"backgroundTaskId", "returnCodeInterpretation"} & told.keys()
        return 0 if clear and not failed else None
    code = re.match(r"Error: Exit code ([0-9]{1,3})(?:\n|$)", told) if isinstance(told, str) else None
    return None if code is None else int(code[1])


def _marked(sign: str, text: str, tell: bool) -> str:
    """Only a line feed ends a line."""
    if not text:
        return ""
    lines = text.split("\n")
    last = lines.pop()
    whole = "".join(f"{sign}{line}\n" for line in lines)
    if not last:
        return whole
    return whole + f"{sign}{last}\n" + ("\\ No line feed at the end\n" if tell else "")
