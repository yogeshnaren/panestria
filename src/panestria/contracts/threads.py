"""One form for agent threads of every vendor. An agent's text is data and gives no permission."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, model_validator

AgentKind = Literal["claude-code", "codex", "cursor", "copilot"]
# STILL_RUNNING: the turn ended, but a command that it started did not.
# UNKNOWN: contact was lost while something could still have effects. It is not the same as stopped or finished.
# No state proves that every program has ended: a command can start others. Only the end of the container does.
ThreadState = Literal["IDLE", "WORKING", "NEEDS_YOU", "STILL_RUNNING", "FAILED", "CLOSED", "UNKNOWN"]
TurnResult = Literal["DONE", "INTERRUPTED", "FAILED", "SIGN_IN_NEEDED", "LIMIT_REACHED"]

OrderKind = Literal["MESSAGE", "STEER", "INTERRUPT", "CLOSE"]
CAN_ADD: frozenset[AgentKind] = frozenset(
    {"codex", "claude-code"}
)  # Who takes a message during a turn. A test compares the adapters.
# TAKEN: handed to the program, not yet confirmed. UNKNOWN: it may have arrived, and it is never sent again.
OrderState = Literal["WAITING", "TAKEN", "DONE", "REFUSED", "UNKNOWN"]
# WITHDRAWN: no answer counts any more: a stop, too late, the turn or the program ended, or the policy changed.
AnswerState = Literal["WAITING", "ALLOWED", "REFUSED", "WITHDRAWN"]

TEXT_CHARS = 64 * 1024
MESSAGE_CHARS = 32 * 1024  # Of the owner. Every adapter takes this much.
FOLDER_CHARS = 4096  # Linux takes no longer path.
_ID = r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$"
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
    replaces_a_file: StrictBool = False  # An "add" can overwrite, and its diff does not show what is lost.
    outside_the_project: StrictBool = False


class ThreadRequest(ThreadContract):
    """One thing the agent asks for, complete. An answer is for this request alone.

    `reason` is the agent's own text and can be false.
    """

    request_id: str = Field(min_length=1, max_length=128)
    thread_id: str = Field(min_length=1, max_length=128)
    turn_id: str = Field(min_length=1, max_length=128)
    item_id: str = Field(min_length=1, max_length=128)
    kind: Literal["COMMAND", "FILES"]
    command: str = Field(default="", max_length=TEXT_CHARS)
    folder: str = Field(default="", max_length=4096)
    # False: the vendor does not say where the command runs, and `folder` is only the project's. Show that too.
    folder_is_told: StrictBool = True
    files: tuple[FileChange, ...] = Field(default=(), max_length=FILES)
    reason: str = Field(default="", max_length=4096)
    reason_shortened: StrictBool = False
    # True: the vendor may run an allowed command more than once and outside its own sandbox, with every right that the
    # container leaves. Whoever shows the request must show this too.
    can_leave_agent_sandbox: StrictBool

    @model_validator(mode="after")
    def says_what_it_wants(self) -> Self:
        if (self.kind == "COMMAND") != bool(self.command and self.folder) or (self.kind == "FILES") != bool(self.files):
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
    still_running: StrictInt = Field(default=0, ge=0)  # Commands of a turn that has ended.
    files: tuple[str, ...] = Field(default=(), max_length=FILES)
    request: ThreadRequest | None = None
    result: TurnResult | None = None


class ThreadSummary(ThreadContract):
    """One thread in the overview."""

    id: str
    agent: AgentKind
    title: str
    folder: str | None  # The owner's project. None: this thread is from before threads had one, and cannot start.
    state: ThreadState
    started: StrictBool  # False: no program has run for it yet.
    can_start: StrictBool  # False while a program runs, or while an old one is not confirmed as gone.
    can_add: StrictBool  # Whether this agent takes a message during a turn.
    waiting_requests: StrictInt
    events: StrictInt
    created_at: datetime
    changed_at: datetime


class TakenThread(ThreadSummary):
    """A thread that was just made, and what its agent will not see: the owner's changes without a commit.

    They are of the moment when the server looked. The files that Git ignores are not in the copy either, and not here.
    """

    open_changes: tuple[str, ...] | None = Field(max_length=20)  # The first files, or folders. None: not known.
    more_changes: StrictBool


class ThreadEntry(ThreadContract):
    """One line of a thread's history: what the agent did, or an order of the owner."""

    seq: StrictInt
    run: StrictInt
    at: datetime
    event: ThreadEvent | None = None
    order_id: str | None = None
    order: OrderKind | None = None
    order_state: OrderState | None = None
    order_reason: str | None = None
    text: str = ""
    # For an event of kind REQUEST, which does not repeat the request: it can be very long.
    request_id: str | None = None
    request_state: AnswerState | None = None


class WaitingOrder(ThreadContract):
    """An order that no program has yet. In the history it appears when it is handed over or refused."""

    id: str
    kind: OrderKind
    text: str


class WaitingRequest(ThreadContract):
    id: str
    thread_id: str
    expires_at: datetime


class LastWords(ThreadContract):
    """The beginning of what a running agent said last. `shortened` says that this is not all of it."""

    thread_id: str
    text: str
    shortened: StrictBool


class StoredRequest(ThreadContract):
    """A request as the owner sees it. `sha256` goes back with the answer."""

    id: str
    thread_id: str
    request: ThreadRequest
    sha256: str
    state: AnswerState
    expires_at: datetime


class AgentStatus(ThreadContract):
    """Whether this computer can start threads of this vendor. `reason` is a code, and empty if it can."""

    agent: AgentKind
    reason: str = Field(max_length=128)


class WaitingHandover(ThreadContract):
    """One piece of work that the Claude desktop app proposes."""

    id: str
    title: str
    handed_over_at: datetime


class FleetView(ThreadContract):
    """The overview: all threads, and everything that waits for the owner."""

    owner_id: str
    project_id: str
    observed_at: datetime
    running: StrictInt
    may_run: StrictInt  # Programs that ended here, but are not confirmed as gone with all that they started.
    running_limit: StrictInt
    agents: tuple[AgentStatus, ...]
    threads: tuple[ThreadSummary, ...]
    more_threads: StrictBool  # There are older ones that this view leaves out.
    said: tuple[LastWords, ...]  # Of the threads with a program. One whose program has said nothing yet is not here.
    waiting: tuple[WaitingRequest, ...]
    more_waiting: StrictBool
    # From the Claude desktop app, for the owner to start or to remove. A phone does not see them.
    handed_over: tuple[WaitingHandover, ...] = ()


class ThreadPage(ThreadContract):
    """One thread and a part of its history, oldest first. Without older entries, `before` is None."""

    owner_id: str
    project_id: str
    thread: ThreadSummary
    entries: tuple[ThreadEntry, ...]
    before: StrictInt | None
    waiting_orders: tuple[WaitingOrder, ...]
    # GONE: they were deleted, so this thread cannot go on. PART: the same, but a rest of them is still
    # there. None: there are none, and the next start makes them, or nobody looked, as on a phone.
    files: Literal["HERE", "PART", "GONE"] | None = None


class ChangedFile(ThreadContract):
    """`was` and `is_now`: NONE is no file. PROGRAM is one that can be run. REPOSITORY is another one in the project."""

    path: str
    kind: Literal["ADDED", "CHANGED", "DELETED"]
    was: Literal["NONE", "FILE", "PROGRAM", "LINK", "REPOSITORY"]
    is_now: Literal["NONE", "FILE", "PROGRAM", "LINK", "REPOSITORY"]  # The text of a link is where it leads.
    added: StrictInt | None  # Lines. None: not a text, or too big to be compared.
    removed: StrictInt | None
    text: str | None  # The difference.
    unseen: Literal["NO_TEXT", "LONG", "TOGETHER"] | None  # Why there is no text. TOGETHER: all are too long.


class Changes(ThreadContract):
    """What an agent changed in its copy of the project. Nobody has checked it."""

    thread_id: str
    tree: str  # Names exactly these contents. Whoever takes them over says it again.
    files: tuple[ChangedFile, ...]  # The first ones.
    count: StrictInt  # Of all.
    left_out: tuple[str, ...]  # The first ones of what cannot be taken over.
    more_left_out: StrictBool
    branch: str | None  # Of the owner's project, if one has exactly this already.


class TakeChanges(ThreadContract):
    """`tree` names exactly what the owner saw."""

    tree: str = Field(pattern=r"^([0-9a-f]{40}|[0-9a-f]{64})$")


class TakenChanges(ThreadContract):
    thread_id: str
    branch: str
    commit: str


class SignInPage(ThreadContract):
    """Where the owner signs in at the vendor, and what they type there. The code is of use for some minutes."""

    page: str = Field(max_length=200)
    code: str = Field(max_length=20)


class NewThread(ThreadContract):
    """`thread_id` is chosen by the page, so that a repeated request makes one thread.

    `folder` is the top folder of the owner's Git repository, as a whole path or from `~/` on. The thread keeps its real
    path, without links.
    """

    thread_id: str = Field(pattern=_ID)
    agent: AgentKind
    title: str = Field(min_length=1, max_length=200)
    folder: str = Field(min_length=1, max_length=FOLDER_CHARS)
    handover_id: str | None = Field(default=None, pattern=_ID)  # What the owner had in the field when it was started.


class NewOrder(ThreadContract):
    """`order_id` is chosen by the page, so that a repeated request is one order.

    The server takes 64 KB. In some languages that is less text than `MESSAGE_CHARS`: about 21,800 Chinese characters.
    """

    order_id: str = Field(pattern=_ID)
    kind: OrderKind
    text: str = Field(default="", max_length=MESSAGE_CHARS)


class RequestDecision(ThreadContract):
    """`sha256` names exactly what the owner saw."""

    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    allow: StrictBool
