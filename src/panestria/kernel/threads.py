"""Agent threads in the database. The caller commits, and does so before it tells a program anything.

A program can end at any moment, also between two lines here. So an order and an answer are first marked as handed over
and then sent: after a crash they may be lost, but they are never sent twice. A run that is lost becomes UNKNOWN, and
the next one waits until the old program is confirmed as gone.

Only an authenticated owner reaches `order` and `decide`. An agent has no way to call them.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, LiteralString
from uuid import UUID, uuid4

from panestria.contracts.threads import (
    CAN_ADD,
    FOLDER_CHARS,
    MESSAGE_CHARS,
    AgentKind,
    OrderKind,
    StoredRequest,
    ThreadEntry,
    ThreadEvent,
    ThreadRequest,
    ThreadState,
    ThreadSummary,
    WaitingOrder,
    WaitingRequest,
)
from panestria.kernel.errors import KernelDenied
from panestria.kernel.goals import Actor
from panestria.kernel.repositories.policy import active_policy_ref, lock_project
from panestria.kernel.uow import UnitOfWork

ANSWER_SECONDS = 30 * 60
WAITING_ORDERS = 32  # Of one kind. Messages of both kinds count together, and never keep a stop out.
_OPEN = ("IDLE", "WORKING", "NEEDS_YOU", "STILL_RUNNING")
_ENDED = ("FAILED", "CLOSED", "UNKNOWN")
_COLUMNS = """t.id::text,t.agent,t.title,t.folder,t.state,t.runs>0,
    NOT EXISTS(SELECT 1 FROM panestria.agent_thread_run r WHERE r.thread_id=t.id AND r.gone_at IS NULL),
    (SELECT count(*) FROM panestria.agent_thread_request q WHERE q.thread_id=t.id AND q.run=t.runs
        AND q.state='WAITING' AND q.delivered_at IS NULL AND q.expires_at>clock_timestamp()),
    t.events,t.created_at,t.changed_at"""


# One line of the history: the event of an agent, the id of an order, the id of the request in the event.
type _Entry = tuple[str | None, str | None, str | None]


@dataclass(frozen=True)
class ThreadRun:
    """Names the program that may write. A later run makes an earlier one powerless."""

    thread_id: str
    number: int
    vendor_thread_id: str | None
    folder: str | None  # The owner's project. The program works in a copy of it.


@dataclass(frozen=True)
class Answer:
    """What the program is told. `sha256` is the digest that the program itself knows the request by."""

    request_id: str
    sha256: str
    allow: bool


@dataclass(frozen=True)
class Order:
    """A stop also answers every open request with no. Tell the program that too, because it can refuse the stop."""

    id: str
    kind: OrderKind
    text: str
    answers: tuple[Answer, ...] = ()


def create(
    uow: UnitOfWork, actor: Actor, *, agent: AgentKind, title: str, folder: str, thread_id: str | None = None
) -> str:
    """A new thread. The same ``thread_id`` again changes nothing. ``folder`` is a whole path, and is not looked at."""
    title, folder = _storable(title.strip(), 200), _storable(folder, FOLDER_CHARS)
    if not folder.startswith("/"):
        raise KernelDenied("agent_project_not_usable")
    lock_project(uow, actor)
    thread_id = str(uuid4()) if thread_id is None else _uuid(thread_id)
    values = (thread_id, actor.owner_id, actor.project_id, agent, title, folder)
    created = uow.execute(
        "INSERT INTO panestria.agent_thread(id,owner_id,project_id,agent,title,folder) VALUES (%s,%s,%s,%s,%s,%s)"
        " ON CONFLICT (id) DO NOTHING",
        values,
    )
    if created.rowcount != 1:
        known = uow.execute(
            "SELECT id::text,owner_id::text,project_id::text,agent,title,folder FROM panestria.agent_thread"
            " WHERE id=%s",
            values[:1],
        ).fetchone()
        if known != values:
            raise KernelDenied("idempotency_conflict")
    return thread_id


def begin_run(uow: UnitOfWork, actor: Actor, thread_id: str, *, agent_version: str) -> ThreadRun:
    """Commit this before the program starts, so that no program runs without a record."""
    thread_id = _uuid(thread_id)
    policy_ref = _hold_policy(uow, actor)
    if policy_ref is None:
        raise KernelDenied("policy_unconfigured")
    runs, vendor_thread_id = _lock_thread(uow, actor, thread_id)
    old = uow.execute(
        "SELECT ended_at IS NULL FROM panestria.agent_thread_run WHERE thread_id=%s AND gone_at IS NULL", (thread_id,)
    ).fetchone()
    if old is not None:
        raise KernelDenied("thread_already_running" if old[0] else "old_program_not_confirmed_gone")
    uow.execute(
        "INSERT INTO panestria.agent_thread_run(thread_id,run,owner_id,project_id,agent_version,policy_ref)"
        " VALUES (%s,%s,%s,%s,%s,%s)",
        (thread_id, runs + 1, actor.owner_id, actor.project_id, agent_version, policy_ref),
    )
    changed = uow.execute(
        "UPDATE panestria.agent_thread SET state='IDLE',runs=runs+1,changed_at=clock_timestamp() WHERE id=%s"
        " RETURNING folder",
        (thread_id,),
    ).fetchone()
    assert changed is not None
    return ThreadRun(thread_id, runs + 1, vendor_thread_id, changed[0])


def opened(uow: UnitOfWork, actor: Actor, run: ThreadRun, vendor_thread_id: str) -> None:
    """Keep the vendor's own id, which a later run needs to continue."""
    known = _lock_run(uow, actor, run)
    if known not in (None, vendor_thread_id):
        raise KernelDenied("other_vendor_thread")
    uow.execute("UPDATE panestria.agent_thread SET vendor_thread_id=%s WHERE id=%s", (vendor_thread_id, run.thread_id))


def record(
    uow: UnitOfWork,
    actor: Actor,
    run: ThreadRun,
    events: Sequence[ThreadEvent],
    state: ThreadState,
    *,
    answer_seconds: int = ANSWER_SECONDS,
    again: bool = False,
) -> None:
    """Store what the program reported, and the state after it.

    ``again`` leaves out what is stored already. An earlier attempt can have worked although its answer was lost.
    """
    if state not in _OPEN or not 1 <= answer_seconds <= 24 * 3600:
        raise ValueError("invalid_thread_record")
    _lock_run(uow, actor, run)
    if again:
        last = uow.execute(
            "SELECT body::text FROM panestria.agent_thread_event"  # `->>` fails if any text in it has a zero character.
            " WHERE thread_id=%s AND run=%s AND body IS NOT NULL ORDER BY seq DESC LIMIT 1",
            (run.thread_id, run.number),
        ).fetchone()
        known = 0 if last is None else json.loads(last[0])["seq"]
        events = [event for event in events if event.seq > known]
    entries: list[_Entry] = []
    for event in events:
        stored_id = None
        if event.request is not None:
            stored_id = str(uuid4())
            stored = uow.execute(
                "INSERT INTO panestria.agent_thread_request"
                "(id,thread_id,run,owner_id,project_id,request_id,body,sha256,expires_at)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s::json,%s,clock_timestamp()+make_interval(secs=>%s))"
                " ON CONFLICT (thread_id,run,request_id) DO NOTHING",
                (
                    stored_id,
                    run.thread_id,
                    run.number,
                    actor.owner_id,
                    actor.project_id,
                    event.request.request_id,
                    _json(event.request.model_dump(mode="json")),
                    event.request.sha256(),
                    answer_seconds,
                ),
            )
            if stored.rowcount != 1:
                raise KernelDenied("thread_request_repeated")
        body = _json(event.model_dump(mode="json", exclude_defaults=True, exclude={"request"}))
        entries.append((body, None, stored_id))
        if event.kind == "REQUEST_CLOSED":
            _withdraw(uow, run, event.text)  # Its text is the id of the request.
        elif event.kind == "TURN_ENDED":
            _withdraw(uow, run)
    _append(uow, actor, run, entries, state=state)


def check_open(uow: UnitOfWork, actor: Actor, run: ThreadRun) -> None:
    """Refuse if the run has ended. It waits for whoever holds the thread, and changes nothing."""
    _lock_run(uow, actor, run)


def order(uow: UnitOfWork, actor: Actor, thread_id: str, *, order_id: str, kind: OrderKind, text: str = "") -> None:
    """The owner tells the running program something. The same id again changes nothing."""
    order_id, thread_id = _uuid(order_id), _uuid(thread_id)
    if (kind in ("MESSAGE", "STEER")) != bool(text):
        raise KernelDenied("invalid_thread_order")
    text = _storable(text, MESSAGE_CHARS) if text else ""
    runs, _ = _lock_thread(uow, actor, thread_id)
    earlier = uow.execute(
        "SELECT owner_id::text,thread_id::text,kind,text FROM panestria.agent_thread_order WHERE id=%s", (order_id,)
    ).fetchone()
    if earlier is not None:
        if tuple(earlier) != (actor.owner_id, thread_id, kind, text):
            raise KernelDenied("idempotency_conflict")
        return
    waiting = uow.execute(
        "SELECT count(o.id) FROM panestria.agent_thread_run r LEFT JOIN panestria.agent_thread_order o"
        " ON o.thread_id=r.thread_id AND o.run=r.run AND o.state='WAITING' AND o.kind=ANY(%s)"
        " WHERE r.thread_id=%s AND r.run=%s AND r.ended_at IS NULL GROUP BY r.run",
        (["MESSAGE", "STEER"] if text else [kind], thread_id, runs),
    ).fetchone()
    if waiting is None:
        raise KernelDenied("thread_not_running")
    if waiting[0] >= WAITING_ORDERS:
        raise KernelDenied("too_many_thread_orders")
    stored = uow.execute(
        "INSERT INTO panestria.agent_thread_order(id,thread_id,run,owner_id,project_id,kind,text)"
        " VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (id) DO NOTHING",
        (order_id, thread_id, runs, actor.owner_id, actor.project_id, kind, text),
    )
    if stored.rowcount != 1:  # Another thread got the same id at the same moment.
        raise KernelDenied("idempotency_conflict")


def take_order(uow: UnitOfWork, actor: Actor, run: ThreadRun, *, stops_only: bool = False) -> Order | None:
    """The next order, now marked as handed over. Commit before the program is told.

    A stop goes first. It also stops what waited before it: those messages are refused, and the open requests get a no.
    What the owner orders after the stop stays. It is for the time after it: `stops_only` leaves it where it is.
    """
    kinds = ["INTERRUPT", "CLOSE"] if stops_only else ["MESSAGE", "STEER", "INTERRUPT", "CLOSE"]
    if not _look(uow, actor, run, "agent_thread_order w WHERE w.state='WAITING'")[0]:
        return None
    _lock_run(uow, actor, run)
    row = uow.execute(
        "UPDATE panestria.agent_thread_order SET state='TAKEN',taken_at=clock_timestamp() WHERE id=("
        " SELECT id FROM panestria.agent_thread_order"
        " WHERE thread_id=%s AND run=%s AND state='WAITING' AND kind=ANY(%s)"
        " ORDER BY kind NOT IN ('INTERRUPT','CLOSE'),place LIMIT 1) RETURNING id::text,kind,text,place",
        (run.thread_id, run.number, kinds),
    ).fetchone()
    if row is None:
        return None
    stopped: list[_Entry] = []
    answers: tuple[Answer, ...] = ()
    if row[1] in ("INTERRUPT", "CLOSE"):
        stopped = _refuse_waiting(uow, run, "stopped", before=row[3])
        requests = uow.execute(
            "UPDATE panestria.agent_thread_request SET state='WITHDRAWN',delivered_at=clock_timestamp()"
            " WHERE thread_id=%s AND run=%s AND delivered_at IS NULL AND state<>'WITHDRAWN'"
            " RETURNING request_id,sha256",
            (run.thread_id, run.number),
        ).fetchall()
        answers = tuple(Answer(request_id, sha256, False) for request_id, sha256 in sorted(requests))
    _append(uow, actor, run, [*stopped, (None, row[0], None)])
    return Order(row[0], row[1], row[2], answers)


def settle_order(uow: UnitOfWork, actor: Actor, run: ThreadRun, order_id: str, *, refused: str | None = None) -> None:
    """The program took the order, or refused it for this reason. None means that it was not refused."""
    _lock_run(uow, actor, run)
    changed = uow.execute(
        "UPDATE panestria.agent_thread_order SET state=%s,reason=%s,settled_at=clock_timestamp()"
        " WHERE id=%s AND thread_id=%s AND run=%s AND state='TAKEN'",
        (
            "DONE" if refused is None else "REFUSED",
            None if refused is None else _reason(refused),
            _uuid(order_id),
            run.thread_id,
            run.number,
        ),
    )
    if changed.rowcount != 1:
        raise KernelDenied("thread_order_not_taken")


def decide(uow: UnitOfWork, actor: Actor, request_id: str, *, sha256: str, allow: bool) -> str:
    """The owner's answer to exactly what `sha256` stands for. Return the thread that asked."""
    request_id = _uuid(request_id)
    policy_ref = _hold_policy(uow, actor)
    row = uow.execute(
        "SELECT q.sha256,q.state,q.expires_at>clock_timestamp(),r.ended_at IS NULL,r.policy_ref,q.thread_id::text"
        " FROM panestria.agent_thread_request q JOIN panestria.agent_thread_run r USING(thread_id,run)"
        " WHERE q.id=%s AND q.owner_id=%s AND q.project_id=%s FOR UPDATE OF q",
        (request_id, actor.owner_id, actor.project_id),
    ).fetchone()
    if row is None:
        raise KernelDenied("not_found")
    if row[0] != sha256:
        raise KernelDenied("effect_digest_mismatch")
    wanted = "ALLOWED" if allow else "REFUSED"
    thread_id: str = row[5]
    if row[1] == wanted:
        return thread_id
    if row[1] != "WAITING" or not row[2] or not row[3]:
        raise KernelDenied("request_not_waiting")
    if allow and row[4] != policy_ref:
        raise KernelDenied("thread_policy_changed")
    uow.execute(
        "UPDATE panestria.agent_thread_request SET state=%s,decided_by=%s,decided_at=clock_timestamp() WHERE id=%s",
        (wanted, actor.owner_id, request_id),
    )
    return thread_id


def take_answers(uow: UnitOfWork, actor: Actor, run: ThreadRun) -> list[Answer]:
    """Answers that the program does not have yet, now marked as handed over. Commit before the program is told.

    Too late, or under another policy, means no. A request without an answer in time is refused too.
    While a stop waits there are none: `take_order` turns them all into a no.
    """
    open_one = "agent_thread_request w WHERE w.delivered_at IS NULL AND w.state<>'WITHDRAWN'"
    due, any_open, policy_of_run = _look(
        uow, actor, run, open_one + " AND (w.state<>'WAITING' OR w.expires_at<=clock_timestamp())", open_one
    )
    if not due and (not any_open or policy_of_run == active_policy_ref(uow, actor.owner_id, actor.project_id)):
        return []
    policy_ref = _hold_policy(uow, actor)
    _lock_run(uow, actor, run)
    if uow.execute(
        "SELECT 1 FROM panestria.agent_thread_order WHERE thread_id=%s AND run=%s AND state='WAITING'"
        " AND kind IN ('INTERRUPT','CLOSE') LIMIT 1",
        (run.thread_id, run.number),
    ).fetchone():
        return []
    rows = uow.execute(
        "SELECT q.id,q.request_id,q.sha256,q.state,q.expires_at>clock_timestamp() AND r.policy_ref IS NOT DISTINCT"
        " FROM %s FROM panestria.agent_thread_request q JOIN panestria.agent_thread_run r USING(thread_id,run)"
        " WHERE q.thread_id=%s AND q.run=%s AND q.delivered_at IS NULL AND q.state<>'WITHDRAWN'"
        " ORDER BY q.created_at,q.id",
        (policy_ref, run.thread_id, run.number),
    ).fetchall()
    answers = []
    for identity, request_id, sha256, state, valid in rows:
        if state == "WAITING" and valid:
            continue
        kept = state if valid or state == "REFUSED" else "WITHDRAWN"
        uow.execute(
            "UPDATE panestria.agent_thread_request SET state=%s,delivered_at=clock_timestamp() WHERE id=%s",
            (kept, identity),
        )
        answers.append(Answer(request_id, sha256, kept == "ALLOWED"))
    return answers


def end_run(uow: UnitOfWork, actor: Actor, run: ThreadRun, state: ThreadState, reason: str) -> None:
    """The program ended or contact was lost. Nothing that waited is sent any more."""
    if state not in _ENDED:
        raise ValueError("invalid_thread_end")
    _lock_run(uow, actor, run)
    _withdraw(uow, run)
    uow.execute(
        "UPDATE panestria.agent_thread_order SET state='UNKNOWN',reason='run_ended',settled_at=clock_timestamp()"
        " WHERE thread_id=%s AND run=%s AND state='TAKEN'",
        (run.thread_id, run.number),
    )
    refused = _refuse_waiting(uow, run, "run_ended")
    uow.execute(
        "UPDATE panestria.agent_thread_run SET ended_at=clock_timestamp(),end_state=%s,end_reason=%s"
        " WHERE thread_id=%s AND run=%s",
        (state, _reason(reason), run.thread_id, run.number),
    )
    _append(uow, actor, run, refused, state=state)


def lose_open_runs(uow: UnitOfWork, actor: Actor, thread_id: str | None = None) -> list[ThreadRun]:
    """After a restart: nobody holds these programs, or that of one thread, so nobody knows what they did."""
    _hold_policy(uow, actor)
    rows = uow.execute(
        "SELECT r.thread_id::text,r.run,t.vendor_thread_id,t.folder FROM panestria.agent_thread_run r"
        " JOIN panestria.agent_thread t ON t.id=r.thread_id"
        " WHERE r.owner_id=%s AND r.project_id=%s AND r.ended_at IS NULL AND r.thread_id=COALESCE(%s,r.thread_id)"
        " ORDER BY r.started_at,r.thread_id",
        (actor.owner_id, actor.project_id, thread_id),
    ).fetchall()
    lost = []
    for run in [ThreadRun(*row) for row in rows]:
        try:
            end_run(uow, actor, run, "UNKNOWN", "contact_lost")
        except KernelDenied as error:
            if error.code != "thread_run_ended":
                raise
            continue  # Its program ended while this waited for the thread.
        lost.append(run)
    return lost


def programs(uow: UnitOfWork, actor: Actor) -> tuple[int, int]:
    """How many run, and how many ended without being confirmed as gone."""
    row = uow.execute(
        "SELECT count(*) FILTER (WHERE ended_at IS NULL),count(ended_at) FROM panestria.agent_thread_run"
        " WHERE owner_id=%s AND project_id=%s AND gone_at IS NULL",
        (actor.owner_id, actor.project_id),
    ).fetchone()
    assert row is not None
    return row[0], row[1]


def runs_not_gone(uow: UnitOfWork, actor: Actor) -> list[ThreadRun]:
    """Ended runs whose program, or a program that it started, may still run."""
    rows = uow.execute(
        "SELECT r.thread_id::text,r.run,t.vendor_thread_id,t.folder FROM panestria.agent_thread_run r"
        " JOIN panestria.agent_thread t ON t.id=r.thread_id"
        " WHERE r.owner_id=%s AND r.project_id=%s AND r.gone_at IS NULL AND r.ended_at IS NOT NULL"
        " ORDER BY r.started_at,r.thread_id",
        (actor.owner_id, actor.project_id),
    ).fetchall()
    return [ThreadRun(*row) for row in rows]


def confirm_gone(uow: UnitOfWork, actor: Actor, run: ThreadRun) -> None:
    """The container of this run does not exist any more. Only the code that looked may call this."""
    changed = uow.execute(
        "UPDATE panestria.agent_thread_run SET gone_at=COALESCE(gone_at,clock_timestamp())"
        " WHERE thread_id=%s AND run=%s AND owner_id=%s AND project_id=%s AND ended_at IS NOT NULL",
        (run.thread_id, run.number, actor.owner_id, actor.project_id),
    )
    if changed.rowcount != 1:
        raise KernelDenied("thread_run_not_ended")


def is_gone(uow: UnitOfWork, actor: Actor, run: ThreadRun) -> bool:
    """Whether that was confirmed. False for a run that is not known here."""
    row = uow.execute(
        "SELECT gone_at IS NOT NULL FROM panestria.agent_thread_run"
        " WHERE thread_id=%s AND run=%s AND owner_id=%s AND project_id=%s",
        (run.thread_id, run.number, actor.owner_id, actor.project_id),
    ).fetchone()
    return row is not None and bool(row[0])


def threads(uow: UnitOfWork, actor: Actor, *, limit: int = 100) -> list[ThreadSummary]:
    """Those that need the owner first, then the newest."""
    rows = uow.execute(
        f"SELECT {_COLUMNS} FROM panestria.agent_thread t WHERE t.owner_id=%s AND t.project_id=%s"
        " ORDER BY t.state<>'NEEDS_YOU',t.changed_at DESC,t.id LIMIT %s",
        (actor.owner_id, actor.project_id, _bounded(limit)),
    ).fetchall()
    return [_summary(row) for row in rows]


def thread(uow: UnitOfWork, actor: Actor, thread_id: str) -> ThreadSummary:
    row = uow.execute(
        f"SELECT {_COLUMNS} FROM panestria.agent_thread t WHERE t.id=%s AND t.owner_id=%s AND t.project_id=%s",
        (_uuid(thread_id), actor.owner_id, actor.project_id),
    ).fetchone()
    if row is None:
        raise KernelDenied("not_found")
    return _summary(row)


def has_begun(uow: UnitOfWork, actor: Actor, thread_id: str) -> bool:
    """Whether the agent has a conversation for this thread. Then it needs the files that it had."""
    row = uow.execute(
        "SELECT vendor_thread_id IS NOT NULL FROM panestria.agent_thread WHERE id=%s AND owner_id=%s AND project_id=%s",
        (_uuid(thread_id), actor.owner_id, actor.project_id),
    ).fetchone()
    if row is None:
        raise KernelDenied("not_found")
    return bool(row[0])


def history(uow: UnitOfWork, actor: Actor, thread_id: str, *, after: int = 0, limit: int = 100) -> list[ThreadEntry]:
    rows = uow.execute(
        "SELECT e.seq,e.run,e.created_at,e.body::text,o.id::text,o.kind,o.state,o.reason,COALESCE(o.text,''),"
        "q.id::text,q.state"
        " FROM panestria.agent_thread_event e LEFT JOIN panestria.agent_thread_order o ON o.id=e.order_id"
        " LEFT JOIN panestria.agent_thread_request q ON q.id=e.request_id"
        " WHERE e.thread_id=%s AND e.owner_id=%s AND e.project_id=%s AND e.seq>%s ORDER BY e.seq LIMIT %s",
        (_uuid(thread_id), actor.owner_id, actor.project_id, after, _bounded(limit)),
    ).fetchall()
    return [
        ThreadEntry(
            seq=seq,
            run=run,
            at=at,
            event=None if body is None else ThreadEvent.model_validate_json(body),
            order_id=order_id,
            order=kind,
            order_state=state,
            order_reason=reason,
            text=text,
            request_id=request_id,
            request_state=answer,
        )
        for seq, run, at, body, order_id, kind, state, reason, text, request_id, answer in rows
    ]


def waiting_orders(uow: UnitOfWork, actor: Actor, thread_id: str) -> list[WaitingOrder]:
    """What the owner ordered and no program has yet, in that order."""
    rows = uow.execute(
        "SELECT id::text,kind,text FROM panestria.agent_thread_order"
        " WHERE thread_id=%s AND owner_id=%s AND project_id=%s AND state='WAITING' ORDER BY place",
        (_uuid(thread_id), actor.owner_id, actor.project_id),
    ).fetchall()
    return [WaitingOrder(id=row[0], kind=row[1], text=row[2]) for row in rows]


def waiting_requests(uow: UnitOfWork, actor: Actor, *, limit: int = 100) -> list[WaitingRequest]:
    """What the owner can still answer, of all threads."""
    rows = uow.execute(
        "SELECT q.id::text,q.thread_id::text,q.expires_at FROM panestria.agent_thread_request q"
        " JOIN panestria.agent_thread_run r ON r.thread_id=q.thread_id AND r.run=q.run AND r.ended_at IS NULL"
        " WHERE q.owner_id=%s AND q.project_id=%s AND q.state='WAITING' AND q.delivered_at IS NULL"
        " AND q.expires_at>clock_timestamp()"
        " ORDER BY q.created_at,q.id LIMIT %s",
        (actor.owner_id, actor.project_id, _bounded(limit)),
    ).fetchall()
    return [WaitingRequest(id=row[0], thread_id=row[1], expires_at=row[2]) for row in rows]


def request(uow: UnitOfWork, actor: Actor, request_id: str) -> StoredRequest:
    """The complete request, whether it still waits or not."""
    row = uow.execute(
        "SELECT id::text,thread_id::text,body::text,sha256,state,expires_at FROM panestria.agent_thread_request"
        " WHERE id=%s AND owner_id=%s AND project_id=%s",
        (_uuid(request_id), actor.owner_id, actor.project_id),
    ).fetchone()
    if row is None:
        raise KernelDenied("not_found")
    identity, thread_id, body, sha256, state, expires_at = row
    asked = ThreadRequest.model_validate_json(body)
    if asked.sha256() != sha256:
        raise KernelDenied("thread_request_corrupt")
    return StoredRequest(
        id=identity, thread_id=thread_id, request=asked, sha256=sha256, state=state, expires_at=expires_at
    )


def _hold_policy(uow: UnitOfWork, actor: Actor) -> str | None:
    """The policy now. It cannot change before this transaction ends."""
    row = uow.execute(
        "SELECT 1 FROM panestria.project WHERE id=%s AND owner_id=%s FOR SHARE", (actor.project_id, actor.owner_id)
    ).fetchone()
    if row is None:
        raise KernelDenied("not_found")
    return active_policy_ref(uow, actor.owner_id, actor.project_id)


def _lock_thread(uow: UnitOfWork, actor: Actor, thread_id: str) -> tuple[int, str | None]:
    """The project first, then the thread.

    A second update of a thread in one transaction makes PostgreSQL lock the project (KEY SHARE). Without this lock from
    the start, it could wait there for somebody who waits for the thread.
    """
    uow.execute(
        "SELECT 1 FROM panestria.project WHERE id=%s AND owner_id=%s FOR KEY SHARE", (actor.project_id, actor.owner_id)
    )
    row = uow.execute(
        "SELECT runs,vendor_thread_id FROM panestria.agent_thread"
        " WHERE id=%s AND owner_id=%s AND project_id=%s FOR UPDATE",
        (_uuid(thread_id), actor.owner_id, actor.project_id),
    ).fetchone()
    if row is None:
        raise KernelDenied("not_found")
    return row[0], row[1]


def _lock_run(uow: UnitOfWork, actor: Actor, run: ThreadRun) -> str | None:
    """Every write of a program goes through here, so one that was given up cannot write."""
    _, vendor_thread_id = _lock_thread(uow, actor, run.thread_id)
    row = uow.execute(
        "SELECT 1 FROM panestria.agent_thread_run WHERE thread_id=%s AND run=%s AND ended_at IS NULL",
        (run.thread_id, run.number),
    ).fetchone()
    if row is None:
        raise KernelDenied("thread_run_ended")
    return vendor_thread_id


def _look(uow: UnitOfWork, actor: Actor, run: ThreadRun, *what: LiteralString) -> tuple[Any, ...]:
    """Whether there is any of each, and the policy of the run. A program asks this often, so it takes no lock."""
    found = "".join(
        f"EXISTS(SELECT 1 FROM panestria.{one} AND w.thread_id=r.thread_id AND w.run=r.run)," for one in what
    )
    row = uow.execute(
        f"SELECT r.ended_at IS NULL,{found}r.policy_ref FROM panestria.agent_thread_run r"
        " WHERE r.thread_id=%s AND r.run=%s AND r.owner_id=%s AND r.project_id=%s",
        (run.thread_id, run.number, actor.owner_id, actor.project_id),
    ).fetchone()
    if row is None:
        raise KernelDenied("not_found")
    if not row[0]:
        raise KernelDenied("thread_run_ended")
    return row[1:]


def _append(
    uow: UnitOfWork, actor: Actor, run: ThreadRun, entries: Sequence[_Entry], *, state: str | None = None
) -> None:
    """Add these to the history. One update of the thread, however many there are."""
    bodies, orders, requests = ([entry[part] for entry in entries] for part in range(3))
    uow.execute(
        "WITH now AS (UPDATE panestria.agent_thread SET events=events+%s,state=COALESCE(%s,state),"
        "changed_at=clock_timestamp() WHERE id=%s RETURNING events-%s AS before)"
        " INSERT INTO panestria.agent_thread_event(thread_id,seq,run,owner_id,project_id,body,order_id,request_id)"
        " SELECT %s,now.before+e.place,%s,%s,%s,e.body::json,e.order_id,e.request_id"
        " FROM now,unnest(%s::text[],%s::uuid[],%s::uuid[]) WITH ORDINALITY AS e(body,order_id,request_id,place)",
        (
            *(len(entries), state, run.thread_id, len(entries)),
            *(run.thread_id, run.number, actor.owner_id, actor.project_id),
            *(bodies, orders, requests),
        ),
    )


def _refuse_waiting(uow: UnitOfWork, run: ThreadRun, reason: str, *, before: int | None = None) -> list[_Entry]:
    """Messages that no program will get, or every waiting order without `before`. The history has to name them."""
    rows = uow.execute(
        "UPDATE panestria.agent_thread_order SET state='REFUSED',reason=%s,settled_at=clock_timestamp()"
        " WHERE thread_id=%s AND run=%s AND state='WAITING'"
        " AND (%s::bigint IS NULL OR (place<%s AND kind IN ('MESSAGE','STEER'))) RETURNING place,id::text",
        (reason, run.thread_id, run.number, before, before),
    ).fetchall()
    return [(None, row[1], None) for row in sorted(rows)]


def _withdraw(uow: UnitOfWork, run: ThreadRun, request_id: str | None = None) -> None:
    uow.execute(
        "UPDATE panestria.agent_thread_request SET state='WITHDRAWN' WHERE thread_id=%s AND run=%s"
        " AND delivered_at IS NULL AND state<>'WITHDRAWN' AND request_id=COALESCE(%s,request_id)",
        (run.thread_id, run.number, request_id),
    )


def _summary(row: tuple[Any, ...]) -> ThreadSummary:
    names = (
        "id",
        "agent",
        "title",
        "folder",
        "state",
        "started",
        "can_start",
        "waiting_requests",
        "events",
        "created_at",
        "changed_at",
    )
    return ThreadSummary(**dict(zip(names, row, strict=True)), can_add=row[1] in CAN_ADD)


def _json(value: object) -> str:
    return json.dumps(value, separators=(",", ":"))  # Plain ASCII: also lone surrogates survive.


def _uuid(value: str) -> str:
    """The one spelling that the database gives back."""
    try:
        return str(UUID(value))
    except (TypeError, ValueError, AttributeError):
        raise KernelDenied("not_found") from None


def _reason(text: str) -> str:
    """Of an adapter. Whatever it is, it must not keep a run open."""
    return text.encode(errors="replace").decode().replace("\x00", "?")[:200] or "not_told"


def _storable(text: str, limit: int) -> str:
    try:
        text.encode()
    except UnicodeEncodeError:
        raise KernelDenied("invalid_thread_text") from None
    if not text.strip() or len(text) > limit or "\x00" in text:
        raise KernelDenied("invalid_thread_text")
    return text


def _bounded(limit: int) -> int:
    if not 1 <= limit <= 1000:
        raise ValueError("invalid_limit")
    return limit
