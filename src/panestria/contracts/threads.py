"""One form for agent threads of every vendor. An agent's text is data and gives no permission."""

from __future__ import annotations

import hashlib
import json
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, model_validator

AgentKind = Literal["claude-code", "codex", "cursor", "copilot"]
# UNKNOWN: contact was lost while a turn ran. It is not the same as stopped or finished.
ThreadState = Literal["IDLE", "WORKING", "NEEDS_YOU", "FAILED", "CLOSED", "UNKNOWN"]
TurnResult = Literal["DONE", "INTERRUPTED", "FAILED", "SIGN_IN_NEEDED", "LIMIT_REACHED"]

TEXT_CHARS = 64 * 1024
FILES = 200


class ThreadContract(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class ThreadCapabilities(ThreadContract):
    """What a vendor can do. What it cannot do is not imitated."""

    agent: AgentKind
    version: str = Field(pattern=r"^[0-9A-Za-z][0-9A-Za-z.+-]{0,63}$")
    resume: StrictBool
    steer: StrictBool
    interrupt: StrictBool
    asks_owner: StrictBool
    limits: StrictBool


class FileChange(ThreadContract):
    path: str = Field(min_length=1, max_length=4096)
    change: Literal["add", "update", "delete"]
    diff: str = Field(max_length=TEXT_CHARS)


class ThreadRequest(ThreadContract):
    """One thing the agent asks for, complete. An answer is for this request alone."""

    request_id: str = Field(min_length=1, max_length=128)
    kind: Literal["COMMAND", "FILES"]
    command: str = Field(default="", max_length=TEXT_CHARS)
    folder: str = Field(default="", max_length=4096)
    files: tuple[FileChange, ...] = Field(default=(), max_length=FILES)
    reason: str = Field(default="", max_length=4096)

    @model_validator(mode="after")
    def says_what_it_wants(self) -> Self:
        if (self.kind == "COMMAND") != bool(self.command) or (self.kind == "FILES") != bool(self.files):
            raise ValueError("request_shape")
        return self

    def sha256(self) -> str:
        """Binds an answer to exactly what the owner saw."""
        raw = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()


class ThreadLimit(ThreadContract):
    """One quota window as the vendor reports it."""

    name: str = Field(min_length=1, max_length=128)
    used_percent: StrictInt = Field(ge=0, le=100)
    window_minutes: StrictInt | None = Field(default=None, ge=1)
    resets_at: StrictInt | None = Field(default=None, ge=0)


class ThreadEvent(ThreadContract):
    seq: StrictInt = Field(ge=1)
    kind: Literal[
        "TURN_STARTED", "MESSAGE", "COMMAND", "FILES", "REQUEST", "REQUEST_CLOSED", "NOTICE", "TURN_ENDED", "STOPPED"
    ]
    turn_id: str | None = Field(default=None, max_length=128)
    text: str = Field(default="", max_length=TEXT_CHARS)
    shortened: StrictBool = False
    exit_code: StrictInt | None = None
    files: tuple[str, ...] = Field(default=(), max_length=FILES)
    request: ThreadRequest | None = None
    result: TurnResult | None = None
