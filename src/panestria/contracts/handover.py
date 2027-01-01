"""Work that the Claude desktop app hands over. It waits for the owner, and its text gives no permission."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import Field

from panestria.contracts.threads import _ID, FOLDER_CHARS, MESSAGE_CHARS, AgentKind, ThreadContract, ThreadState

HandoverState = Literal["WAITING", "TAKEN", "REMOVED"]


class NewHandover(ThreadContract):
    """`folder` and `agent` are what the owner named. The owner still chooses both on the page."""

    id: str = Field(pattern=_ID)
    title: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=MESSAGE_CHARS)
    folder: str | None = Field(default=None, min_length=1, max_length=FOLDER_CHARS)
    agent: AgentKind | None = None


class HandoverStatus(ThreadContract):
    """All that the Claude app is told. The words of an agent and the owner's other work are not in it."""

    id: str
    title: str  # As the Claude app gave it.
    handed_over_at: datetime
    state: HandoverState
    agent: AgentKind | None  # Who got it. None: nobody yet.
    agent_state: ThreadState | None
    agent_started: bool  # False: no program has run for it yet.


class HandoverList(ThreadContract):
    handed_over: tuple[HandoverStatus, ...]
    more: bool


class Handover(ThreadContract):
    """What the owner puts into the field for new work."""

    id: str
    title: str
    text: str
    folder: str | None
    agent: AgentKind | None
