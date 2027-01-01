"""What the Claude desktop app starts: two tools, over the Model Context Protocol on stdin and stdout.

It speaks the version of 2026-07-28, in which every request stands alone, and the older ones that begin with
`initialize`. It knows only the extension's own key, with which Panestria takes a proposal and says what became of it.
"""

from __future__ import annotations

import http.client
import json
import sys
from collections.abc import Callable
from datetime import UTC
from typing import IO, Any, get_args
from uuid import uuid4

from pydantic import ValidationError

from panestria.api.limits import MAX_BODY_BYTES
from panestria.contracts.handover import HandoverList, HandoverStatus
from panestria.contracts.threads import FOLDER_CHARS, MESSAGE_CHARS, AgentKind
from panestria.explanations import explain

MODERN = "2026-07-28"
LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
_PREFIX = "io.modelcontextprotocol/"
LINE_BYTES = 16 * 1024 * 1024  # Far above what a tool takes, so that one that is too long gets a useful answer.
_ANSWER_BYTES = 1024 * 1024
_INSTRUCTIONS = (
    "Panestria runs coding agents such as Codex on this computer. You can propose work for them and see what became of "
    "it. The user starts the work on Panestria's page, and answers the agents there. You cannot do either."
)
TOOLS: list[dict[str, Any]] = [
    {
        "name": "hand_over_work",
        "title": "Hand over work to Panestria",
        "description": "Put a piece of work on the user's Panestria page, for an agent such as Codex. Use it only when "
        "the user asks for that. Nothing starts by itself: the user reads the task on the page, can change it, and "
        "starts it. The agent sees only the task and the project, not this conversation, so write down everything "
        "that it needs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "maxLength": 200, "description": "A few words that name the work."},
                "task": {
                    "type": "string",
                    "maxLength": MESSAGE_CHARS,
                    "description": "The whole task, in plain words. The user reads it before an agent does.",
                },
                "project_folder": {
                    "type": "string",
                    "maxLength": FOLDER_CHARS,
                    "description": "The project's folder on this computer, only if the user has named it.",
                },
                "agent": {
                    "type": "string",
                    "enum": list(get_args(AgentKind)),
                    "description": "Only if the user has named one.",
                },
            },
            "required": ["title", "task"],
            "additionalProperties": False,
        },
        "annotations": {
            "title": "Hand over work to Panestria",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    },
    {
        "name": "work_status",
        "title": "See what became of handed-over work",
        "description": "Say what became of the newest work that was handed over to Panestria from this app. It does "
        "not show what an agent wrote or changed: the user sees that on Panestria's page.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {
            "title": "See what became of handed-over work",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
]
_NAMES = {"claude-code": "Claude Code", "codex": "Codex", "cursor": "Cursor", "copilot": "Copilot"}
_STATES = {
    "IDLE": "{} does nothing for it at the moment. What it has done so far is on Panestria's page.",
    "WORKING": "{} is working on it.",
    "NEEDS_YOU": "{} waits for an answer of the user on Panestria's page.",
    "STILL_RUNNING": "{} has finished its turn, but a command that it began still runs.",
    "FAILED": "{} could not start, or ended with an error. Panestria's page says more.",
    "CLOSED": "{} has ended. The result is on Panestria's page.",
    "UNKNOWN": "Contact with {} was lost, so it may not be finished. Panestria's page says more.",
}


_UNSURE = (
    "Panestria did not answer as expected, so nobody knows whether this arrived. Look with work_status before you hand "
    "it over again."
)
_STRANGE = (
    "Something answered that this extension does not understand. If Panestria was upgraded, restart the Claude app. "
    "Otherwise another program may use Panestria's place on this computer."
)


class NotDone(Exception):
    """The tool could not do it. The text says why, for Claude and the user."""


class _WrongInput(Exception):
    """The program that called did not keep to the protocol."""


class Panestria:
    """The running server, by its address and the extension's own key. Both are read for each call."""

    def __init__(self, where: Callable[[], tuple[str, int, str]]) -> None:
        self._where = where

    def ask(self, body: dict[str, Any] | None = None) -> HandoverList:
        """What was handed over, with `body` in it if there is one."""
        try:
            content = json.dumps(body or {}, ensure_ascii=False).encode()  # As UTF-8, every script gets its share.
        except UnicodeEncodeError:
            raise NotDone("The text has a damaged character in it. Write it again without that.") from None
        if len(content) > MAX_BODY_BYTES:
            raise NotDone(
                "The task is too long for Panestria. Do not split it: make it shorter, or ask the user to put the "
                "details into a file of the project, and name that file."
            )
        host, port, key = self._where()
        connection = http.client.HTTPConnection(host, port, timeout=15)  # It follows no proxy and no redirect.
        sent = False
        try:
            connection.connect()
            sent = body is not None
            headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
            connection.request("GET" if body is None else "POST", "/v1/handover", content, headers)
            response = connection.getresponse()
            raw = response.read(_ANSWER_BYTES)
        except (OSError, http.client.HTTPException, ValueError):
            if sent:
                raise NotDone(_UNSURE) from None
            raise NotDone(
                "Panestria does not answer on this computer. The user can start it in a terminal: panestria serve"
            ) from None
        finally:
            connection.close()
        if response.status == 200:
            try:
                found = HandoverList.model_validate_json(raw)
            except ValidationError:
                raise NotDone(_UNSURE if sent else _STRANGE) from None
            if body is not None and body["id"] not in {item.id for item in found.handed_over}:
                raise NotDone(_UNSURE)
            return found
        try:
            answer = json.loads(raw)
            code = str(answer["code"])
        except (ValueError, RecursionError, KeyError, TypeError):
            raise NotDone(_UNSURE if sent else _STRANGE) from None
        if response.status == 404:
            raise NotDone("This Panestria cannot run agents, or it is older than this extension.")
        if response.status == 401:
            raise NotDone(
                "Panestria does not know this extension any more. The user can connect it again in a terminal: "
                "panestria claude-desktop add"
            )
        raise NotDone(f"Panestria refused this. {explain(code) or code}")


def _told(item: HandoverStatus) -> str:
    if item.state == "WAITING":
        said = "It waits on Panestria's page until the user starts it."
    elif item.state == "REMOVED":
        said = "The user has removed it. Do not hand it over again unless the user asks for that."
    elif not item.agent_started or item.agent is None or item.agent_state is None:
        said = "The user has taken it, but no agent works on it yet."
    else:
        said = _STATES[item.agent_state].format(_NAMES[item.agent])
    when = f"{item.handed_over_at.astimezone(UTC):%Y-%m-%d %H:%M} UTC"
    return f"- {json.dumps(item.title, ensure_ascii=False)}, handed over {when}: {said}"


def _hand_over(panestria: Panestria, given: dict[str, Any]) -> str:
    fields = {"title": "title", "task": "text", "project_folder": "folder", "agent": "agent"}
    limits = {"title": 200, "task": MESSAGE_CHARS, "project_folder": FOLDER_CHARS}
    if unknown := sorted(set(given) - set(fields)):
        raise NotDone(f"There is no input named {unknown[0]!r}.")
    for name in ("title", "task"):
        if not isinstance(given.get(name), str) or not given[name].strip():
            raise NotDone(f"{name!r} is missing.")
    for name, limit in limits.items():
        if name in given and (not isinstance(given[name], str) or len(given[name]) > limit):
            raise NotDone(f"{name!r} must be a text of at most {limit} characters.")
    if "agent" in given and given["agent"] not in get_args(AgentKind):
        raise NotDone(f"'agent' must be one of {', '.join(get_args(AgentKind))}.")
    body = {fields[name]: value for name, value in given.items() if value != ""}
    panestria.ask({"id": str(uuid4()), **body})
    return (
        "Handed over. It waits on Panestria's page under “From Claude”. Nothing runs yet: the user reads it there and "
        "starts it."
    )


def _status(panestria: Panestria, given: dict[str, Any]) -> str:
    if given:
        raise NotDone("This tool takes no input.")
    found = panestria.ask()
    if not found.handed_over:
        return "Nothing was handed over from this app yet."
    older = ["Older ones are not shown."] if found.more else []
    return "\n".join([*map(_told, found.handed_over), *older])


class Server:
    def __init__(self, panestria: Panestria, version: str) -> None:
        self._panestria = panestria
        self._info = {"name": "panestria", "title": "Panestria", "version": version}

    def answer(self, line: bytes) -> dict[str, Any] | None:
        """The reply to one line, or None for what gets none."""
        try:
            message = json.loads(line.decode())
        except (ValueError, RecursionError):
            return _failed(None, -32700, "Parse error")
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _failed(None, -32600, "Invalid request")  # A list too: no version that it speaks needs them.
        if "method" not in message or "id" not in message:
            return None  # A notification, or a reply although nothing was asked.
        identity, method, params = message["id"], message["method"], message.get("params", {})
        if isinstance(identity, bool) or not isinstance(identity, str | int) or not isinstance(method, str):
            return _failed(None, -32600, "Invalid request")
        try:
            if not isinstance(params, dict):
                raise _WrongInput("Invalid params")
            meta = params.get("_meta", {})
            asked = meta.get(_PREFIX + "protocolVersion") if isinstance(meta, dict) else None
            if asked is None:
                result = self._do(method, params, modern=False)
            elif asked != MODERN:
                supported = {"supported": [MODERN], "requested": asked}
                return _failed(identity, -32022, "Unsupported protocol version", supported)
            elif not isinstance(meta.get(_PREFIX + "clientCapabilities"), dict):
                raise _WrongInput("The client's capabilities are missing")
            else:
                result = self._do(method, params, modern=True)
        except _WrongInput as error:
            return _failed(identity, -32602, str(error))
        except Exception as error:  # Whatever it is, the next call may work. The app keeps stderr in its log.
            print(f"panestria: unexpected {type(error).__name__}", file=sys.stderr)
            return _failed(identity, -32603, "Internal error")
        if result is None:
            return _failed(identity, -32601, "Method not found")
        if asked is not None:
            result |= {"resultType": "complete", "_meta": {_PREFIX + "serverInfo": self._info}}
        return {"jsonrpc": "2.0", "id": identity, "result": result}

    def _do(self, method: str, params: dict[str, Any], *, modern: bool) -> dict[str, Any] | None:
        kept = {"ttlMs": 0, "cacheScope": "private"} if modern else {}
        if method == "tools/list":
            return {"tools": TOOLS, **kept}
        if method == "tools/call":
            return self._call(params)
        if modern:
            if method != "server/discover":
                return None
            return {"supportedVersions": [MODERN], "capabilities": {"tools": {}}, "instructions": _INSTRUCTIONS, **kept}
        if method == "ping":
            return {}
        if method != "initialize":
            return None
        wanted = params.get("protocolVersion")
        return {
            "protocolVersion": wanted if wanted in LEGACY else LEGACY[0],
            "capabilities": {"tools": {}},
            "serverInfo": self._info,
            "instructions": _INSTRUCTIONS,
        }

    def _call(self, params: dict[str, Any]) -> dict[str, Any]:
        tool = {"hand_over_work": _hand_over, "work_status": _status}.get(str(params.get("name")))
        given = params.get("arguments") or {}
        if tool is None or not isinstance(given, dict):
            raise _WrongInput("Unknown tool" if tool is None else "Invalid arguments")
        try:
            text, failed = tool(self._panestria, given), False
        except NotDone as error:
            text, failed = str(error), True
        return {"content": [{"type": "text", "text": text}], "isError": failed}


def _failed(identity: object, code: int, message: str, data: object = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    return {"jsonrpc": "2.0", "id": identity, "error": error if data is None else error | {"data": data}}


def serve(server: Server, read: IO[bytes], write: IO[bytes]) -> None:
    """Until the app closes the input. One after the other: each call is a short question on this computer."""
    while line := read.readline(LINE_BYTES + 1):
        if len(line) > LINE_BYTES:
            while line and not line.endswith(b"\n"):  # The rest of it is no message.
                line = read.readline(LINE_BYTES)
            reply: dict[str, Any] | None = _failed(None, -32600, "This message is too long")
        elif not line.strip():
            continue
        else:
            reply = server.answer(line)
        if reply is not None:
            write.write(json.dumps(reply).encode() + b"\n")  # ASCII, so no line end is in it.
            write.flush()
