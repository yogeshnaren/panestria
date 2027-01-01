"""Work that the Claude desktop app hands over. The caller commits.

It is only a proposal: nothing here starts an agent. The owner reads it on the page and starts it there, or removes it.
"""

from __future__ import annotations

import re
import unicodedata

from panestria.contracts.handover import Handover, HandoverStatus, NewHandover
from panestria.contracts.threads import FOLDER_CHARS, MESSAGE_CHARS, WaitingHandover
from panestria.kernel.errors import KernelDenied
from panestria.kernel.goals import Actor
from panestria.kernel.repositories.policy import lock_project
from panestria.kernel.threads import _storable, _uuid
from panestria.kernel.uow import UnitOfWork

WAITING = 20
# What shows nothing although its category does not say so: fillers and the selectors of a variant.
_UNSEEN = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0f\uffa0\U000e0100-\U000e01ef]"
)


def visible(text: str) -> str:
    """Without the characters that show nothing. The owner reads this text in a field, which cannot point at them."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    kept = (c for c in text if c in "\n\t" or unicodedata.category(c) not in {"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})
    return _UNSEEN.sub("", "".join(kept))


def _without_gaps(text: str) -> str:
    """Long gaps push what follows out of the field, where the owner could miss it."""
    text = "\n".join(line if line.strip() else "" for line in text.split("\n"))
    return re.sub(r"[^\S\n]{41,}", " " * 40, re.sub(r"\n{4,}", "\n" * 3, text))


def offer(uow: UnitOfWork, actor: Actor, new: NewHandover) -> None:
    """Keep it until the owner decides. The same id again changes nothing."""
    title = _storable(" ".join(visible(new.title).split()), 200)
    text = _storable(_without_gaps(visible(new.text)), MESSAGE_CHARS)
    folder = None if new.folder is None else _storable(visible(new.folder).strip(), FOLDER_CHARS)
    lock_project(uow, actor)  # So that the count below is right.
    earlier = uow.execute(
        "SELECT owner_id::text,project_id::text,title,COALESCE(text,%s) FROM panestria.agent_handover WHERE id=%s",
        (text, _uuid(new.id)),
    ).fetchone()
    if earlier is not None:
        if earlier != (actor.owner_id, actor.project_id, title, text):
            raise KernelDenied("idempotency_conflict")
        return
    if len(waiting(uow, actor)) >= WAITING:
        raise KernelDenied("too_many_handovers")
    uow.execute(
        "INSERT INTO panestria.agent_handover(id,owner_id,project_id,title,text,folder,agent)"
        " VALUES (%s,%s,%s,%s,%s,%s,%s)",
        (_uuid(new.id), actor.owner_id, actor.project_id, title, text, folder, new.agent),
    )


def waiting(uow: UnitOfWork, actor: Actor) -> list[WaitingHandover]:
    """What the owner has not decided about, the oldest first. There are never more than `WAITING`."""
    rows = uow.execute(
        "SELECT id::text,title,created_at FROM panestria.agent_handover"
        " WHERE owner_id=%s AND project_id=%s AND state='WAITING' ORDER BY created_at,id",
        (actor.owner_id, actor.project_id),
    ).fetchall()
    return [WaitingHandover(id=row[0], title=row[1], handed_over_at=row[2]) for row in rows]


def read(uow: UnitOfWork, actor: Actor, handover_id: str) -> Handover:
    row = uow.execute(
        "SELECT id::text,title,text,folder,agent FROM panestria.agent_handover"
        " WHERE id=%s AND owner_id=%s AND project_id=%s AND state='WAITING'",
        (_uuid(handover_id), actor.owner_id, actor.project_id),
    ).fetchone()
    if row is None:
        raise KernelDenied("not_found")
    return Handover(id=row[0], title=row[1], text=row[2], folder=row[3], agent=row[4])


def take(uow: UnitOfWork, actor: Actor, handover_id: str, thread_id: str) -> None:
    """The owner starts it as this thread. One that is decided already, for example in another tab, stays as it is:
    the owner has said what the new thread is to do, and that counts."""
    uow.execute(
        "UPDATE panestria.agent_handover SET state='TAKEN',thread_id=%s,text=NULL,folder=NULL,"
        "decided_at=clock_timestamp() WHERE id=%s AND owner_id=%s AND project_id=%s AND state='WAITING'",
        (_uuid(thread_id), _uuid(handover_id), actor.owner_id, actor.project_id),
    )


def remove(uow: UnitOfWork, actor: Actor, handover_id: str) -> None:
    """The owner does not want it. Again is no mistake, but one that an agent has cannot be removed any more."""
    changed = uow.execute(
        "UPDATE panestria.agent_handover SET state='REMOVED',text=NULL,folder=NULL,decided_at=clock_timestamp()"
        " WHERE id=%s AND owner_id=%s AND project_id=%s AND state='WAITING'",
        (_uuid(handover_id), actor.owner_id, actor.project_id),
    )
    if changed.rowcount == 1:
        return
    state = uow.execute(
        "SELECT state FROM panestria.agent_handover WHERE id=%s AND owner_id=%s AND project_id=%s",
        (_uuid(handover_id), actor.owner_id, actor.project_id),
    ).fetchone()
    if state is None:
        raise KernelDenied("not_found")
    if state[0] != "REMOVED":
        raise KernelDenied("handover_already_started")


def newest(uow: UnitOfWork, actor: Actor, *, limit: int) -> list[HandoverStatus]:
    """What became of them, for the Claude app."""
    rows = uow.execute(
        "SELECT h.id::text,h.title,h.created_at,h.state,t.agent,t.state,COALESCE(t.runs>0,false)"
        " FROM panestria.agent_handover h LEFT JOIN panestria.agent_thread t ON t.id=h.thread_id"
        " WHERE h.owner_id=%s AND h.project_id=%s ORDER BY h.created_at DESC,h.id LIMIT %s",
        (actor.owner_id, actor.project_id, limit),
    ).fetchall()
    names = ("id", "title", "handed_over_at", "state", "agent", "agent_state", "agent_started")
    return [HandoverStatus(**dict(zip(names, row, strict=True))) for row in rows]
