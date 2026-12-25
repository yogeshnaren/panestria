"""Owner/project filters precede FTS ranking; corrections preserve original lineage."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from panestria.contracts.classification import classification_rank
from panestria.contracts.memory import DERIVED_SOURCE, MemoryObservation, MemoryPage, MemoryRecord, MemorySubmission
from panestria.contracts.policy import DataLabel
from panestria.kernel.errors import KernelDenied
from panestria.kernel.goals import Actor
from panestria.kernel.uow import UnitOfWork
from panestria.memory.purge import find_purged, find_purging, purge_has_begun
from panestria.memory.reclassification import consume_review, guard_review_policy

_LABELS = ("PUBLIC", "INTERNAL", "CONFIDENTIAL", "RESTRICTED", "PRIVATE")
# The default memory search page. Ask reads 20 hits, so pins written within this
# limit never make either refuse with pinned_memory_limit.
PINNED_MEMORY_LIMIT = 10
# Fixed-width stand-in for the ids a new pin has not been given yet.
_PLACEHOLDER_ID = str(UUID(int=0))
_SCOPED = (
    "SELECT i.id,r.id revision_id,i.current_revision,i.row_version,r.source_id,r.sha256,r.body,"
    "s.privacy_label,i.pinned,r.search_document,i.conflict_key,s.source_uri"
    " FROM panestria.memory_item i JOIN panestria.memory_revision r"
    " ON r.item_id=i.id AND r.version=i.current_revision"
    " JOIN panestria.memory_source s ON s.id=r.source_id"
    " WHERE i.owner_id=%s AND i.project_id=%s AND i.status='ACTIVE'"
    " AND i.valid_from<=clock_timestamp() AND (i.valid_until IS NULL OR i.valid_until>clock_timestamp())"
    " AND (i.retain_until IS NULL OR i.retain_until>clock_timestamp()) AND s.privacy_label=ANY(%s)"
)
# Pins and FTS matches are separate branches, so the FTS predicate reaches
# ix_memory_fts instead of filtering every scoped row after the fact. The tsquery
# is a bound constant, not a subquery, so the planner can estimate its matches.
_SEARCH = (
    "SELECT id::text,revision_id::text,current_revision,row_version,source_id::text,sha256,body,"
    " privacy_label,pinned,COALESCE(ts_rank_cd(search_document,%s::tsquery),0),"
    " conflict_key,source_uri,count(*) FILTER (WHERE pinned) OVER ()"
    f" FROM ({_SCOPED} AND i.pinned"
    f" UNION ALL {_SCOPED} AND NOT i.pinned AND r.owner_id=%s AND r.project_id=%s"
    " AND r.search_document @@ %s::tsquery) scoped"
    " ORDER BY pinned DESC,10 DESC,id LIMIT %s"
)

# Forgotten and ended items too: whoever wants one back has to find it. An answer names the source and the revision
# of the text that it used, so the id of any source or revision of an item finds it as well.
_PAGE = (
    "SELECT i.id::text AS item_id,r.id::text AS revision_id,i.current_revision AS revision,i.row_version,"
    " r.source_id::text,r.sha256,r.body,s.privacy_label AS label,i.kind,i.pinned,i.conflict_key,s.source_uri,"
    " i.status AS state,"
    " CASE WHEN LEAST(i.valid_until,i.retain_until)<=GREATEST(clock_timestamp(),i.valid_from) THEN 'ENDED'"
    " WHEN i.valid_from>clock_timestamp() THEN 'LATER' ELSE 'CURRENT' END AS validity,"
    " i.valid_from,i.valid_until,i.retain_until,r.created_at AS written_at"
    " FROM panestria.memory_item i JOIN panestria.memory_revision r"
    " ON r.item_id=i.id AND r.version=i.current_revision"
    " JOIN panestria.memory_source s ON s.id=r.source_id"
    " WHERE i.owner_id=%s AND i.project_id=%s"
    " AND (starts_with(i.id::text,%s) OR EXISTS (SELECT 1 FROM panestria.memory_revision h"
    " WHERE h.item_id=i.id AND (starts_with(h.source_id::text,%s) OR starts_with(h.id::text,%s))))"
    " AND (%s::timestamptz IS NULL OR (r.created_at,r.id)<(%s::timestamptz,%s::uuid))"
    " ORDER BY r.created_at DESC,r.id DESC LIMIT %s"
)


def lexeme_query(lexemes: list[str]) -> str | None:
    """OR together lexemes as quoted tsquery literals; None when there are none.

    User text only contributes lexemes, so operator syntax ("-5", "OR", quotes)
    stays plain text, and lexemes are not stemmed a second time.
    """
    quoted = ["'" + lexeme.replace("\\", "\\\\").replace("'", "''") + "'" for lexeme in lexemes]
    return " | ".join(quoted) or None


@dataclass(frozen=True)
class MemoryRef:
    item_id: str
    revision_id: str
    revision: int
    row_version: int
    source_id: str
    sha256: str


@dataclass(frozen=True)
class MemoryHit:
    ref: MemoryRef
    body: str
    label: DataLabel
    pinned: bool
    rank: float
    explanation: str
    conflict_key: str | None
    source_uri: str


class MemoryService:
    def _project(self, uow: UnitOfWork, actor: Actor) -> None:
        if (
            uow.execute(
                "SELECT id FROM panestria.project WHERE id=%s AND owner_id=%s", (actor.project_id, actor.owner_id)
            ).fetchone()
            is None
        ):
            raise KernelDenied("not_found")

    def _source(
        self, uow: UnitOfWork, actor: Actor, document: MemorySubmission, review_id: str | None = None
    ) -> tuple[str, str]:
        source_id = str(uuid4())
        digest = hashlib.sha256(document.body.encode()).hexdigest()
        uow.execute(
            "INSERT INTO panestria.memory_source"
            " (id,owner_id,project_id,source_uri,body,sha256,privacy_label,consented_by,review_id)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                source_id,
                actor.owner_id,
                actor.project_id,
                document.source_uri,
                document.body,
                digest,
                document.label,
                actor.owner_id,
                review_id,
            ),
        )
        return source_id, digest

    def _revision(
        self,
        uow: UnitOfWork,
        actor: Actor,
        item_id: str,
        version: int,
        document: MemorySubmission,
        review_id: str | None = None,
    ) -> MemoryRef:
        source_id, digest = self._source(uow, actor, document, review_id)
        revision_id = str(uuid4())
        uow.execute(
            "INSERT INTO panestria.memory_revision"
            " (id,item_id,owner_id,project_id,version,source_id,body,sha256) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            (revision_id, item_id, actor.owner_id, actor.project_id, version, source_id, document.body, digest),
        )
        return MemoryRef(item_id, revision_id, version, version - 1, source_id, digest)

    def _lock_pins(self, uow: UnitOfWork, actor: Actor) -> None:
        # Serialize pin-set changes per project; taken after any item row lock.
        uow.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            (f"memory-pins:{actor.owner_id}:{actor.project_id}",),
        )

    def _guard_key(
        self,
        uow: UnitOfWork,
        actor: Actor,
        item_id: str,
        conflict_key: str | None,
        *,
        pinned: bool,
        valid_from: datetime | None,
        valid_until: datetime | None,
        retain_until: datetime | None,
    ) -> None:
        """Refuse a pin beside a newer fact with its key, before anything is written.

        The newest fact of a key wins, but Ask never drops a pin. It would refuse every question that finds both,
        with pinned_memory_conflict. So the older one may not be a pin, unless the two never count together.
        """
        if conflict_key is None:
            return
        self._lock_pins(uow, actor)
        if uow.execute(
            "WITH mine AS (SELECT %s::uuid AS id,%s::boolean AS pinned,"
            " COALESCE(%s::timestamptz,clock_timestamp()) AS valid_from,"
            " LEAST(%s::timestamptz,%s::timestamptz) AS ends)"
            " SELECT 1 FROM panestria.memory_item i,mine WHERE i.owner_id=%s AND i.project_id=%s"
            " AND i.conflict_key=%s AND i.id<>mine.id AND i.status='ACTIVE'"
            " AND CASE WHEN (i.valid_from,i.id)<(mine.valid_from,mine.id) THEN i.pinned ELSE mine.pinned END"
            " AND GREATEST(clock_timestamp(),i.valid_from,mine.valid_from)"
            " <COALESCE(LEAST(i.valid_until,i.retain_until,mine.ends),'infinity') LIMIT 1",
            (
                item_id,
                pinned,
                valid_from,
                valid_until,
                retain_until,
                actor.owner_id,
                actor.project_id,
                conflict_key,
            ),
        ).fetchone():
            raise KernelDenied("memory_key_pinned")

    @staticmethod
    def _guard_source(pinned: bool, *sources: str) -> None:
        """A pin is part of every question. A note that Panestria took from the result of a Build has text that the
        owner did not write, so it is only used where a question finds it."""
        if pinned and any(source.startswith(DERIVED_SOURCE) for source in sources):
            raise KernelDenied("memory_pin_needs_own_text")

    def _guard_document(self, uow: UnitOfWork, actor: Actor, item_id: str, document: MemorySubmission) -> None:
        # Without a start it begins now. The document itself compares only two given times.
        if document.valid_from is None and document.valid_until is not None:
            ended = uow.execute("SELECT %s<=clock_timestamp()", (document.valid_until,)).fetchone()
            if ended and ended[0]:
                raise KernelDenied("memory_time_order")
        self._guard_key(
            uow,
            actor,
            item_id,
            document.conflict_key,
            pinned=document.pinned,
            valid_from=document.valid_from,
            valid_until=document.valid_until,
            retain_until=document.retain_until,
        )

    def _guard_pins(self, uow: UnitOfWork, actor: Actor, item_id: str, body: str, conflict_key: str | None) -> None:
        """Refuse a pin set that the default Ask could not hold, before anything is written.

        Every pin reaches every Ask, so an oversize set would fail them all with
        pinned_context_budget_exceeded or pinned_memory_limit.
        """
        from panestria.memory import context  # context imports this module

        self._lock_pins(uow, actor)
        # Pins not valid yet will reach Ask later, so they count now.
        rows = uow.execute(
            "SELECT r.source_id::text,r.id::text,r.sha256,r.body,i.conflict_key"
            " FROM panestria.memory_item i JOIN panestria.memory_revision r"
            " ON r.item_id=i.id AND r.version=i.current_revision"
            " WHERE i.owner_id=%s AND i.project_id=%s AND i.pinned AND i.status='ACTIVE' AND i.id<>%s"
            " AND (i.valid_until IS NULL OR i.valid_until>clock_timestamp())"
            " AND (i.retain_until IS NULL OR i.retain_until>clock_timestamp()) ORDER BY i.id",
            (actor.owner_id, actor.project_id, item_id),
        ).fetchall()
        if len(rows) >= PINNED_MEMORY_LIMIT:
            raise KernelDenied("memory_pin_limit_exceeded")
        pins = [context.reference_entry(str(r[0]), str(r[1]), str(r[2]).strip(), str(r[3]), r[4]) for r in rows]
        digest = hashlib.sha256(body.encode()).hexdigest()
        pins.append(context.reference_entry(_PLACEHOLDER_ID, _PLACEHOLDER_ID, digest, body, conflict_key))
        if context.pinned_context_bytes(pins) > context.PINNED_CONTEXT_BUDGET:
            raise KernelDenied("memory_pin_budget_exceeded")

    def add(self, uow: UnitOfWork, actor: Actor, document: MemorySubmission) -> MemoryRef:
        self._project(uow, actor)
        item_id = str(uuid4())
        self._guard_source(document.pinned, document.source_uri)
        self._guard_document(uow, actor, item_id, document)
        if document.pinned:
            self._guard_pins(uow, actor, item_id, document.body, document.conflict_key)
        uow.execute(
            "INSERT INTO panestria.memory_item"
            " (id,owner_id,project_id,kind,pinned,conflict_key,valid_from,valid_until,retain_until)"
            " VALUES (%s,%s,%s,%s,%s,%s,COALESCE(%s,clock_timestamp()),%s,%s)",
            (
                item_id,
                actor.owner_id,
                actor.project_id,
                document.kind,
                document.pinned,
                document.conflict_key,
                document.valid_from,
                document.valid_until,
                document.retain_until,
            ),
        )
        return self._revision(uow, actor, item_id, 1, document)

    def _lock_item(self, uow: UnitOfWork, actor: Actor, item_id: str) -> None:
        # In a statement of its own. A statement that also reads the revision would, after waiting here for another
        # change, join the new revision number to the revisions of before, and not find the memory at all.
        uow.execute(
            "SELECT 1 FROM panestria.memory_item WHERE id=%s AND owner_id=%s AND project_id=%s FOR UPDATE",
            (item_id, actor.owner_id, actor.project_id),
        )

    def correct(
        self,
        uow: UnitOfWork,
        actor: Actor,
        item_id: str,
        expected_version: int,
        document: MemorySubmission,
        *,
        review_id: str | None = None,
    ) -> MemoryRef:
        if review_id is not None:
            guard_review_policy(uow, actor, review_id)
        self._lock_item(uow, actor, item_id)
        row = uow.execute(
            "SELECT i.current_revision,i.row_version,s.privacy_label,i.kind,r.sha256,i.status,"
            " EXISTS (SELECT 1 FROM panestria.memory_revision h JOIN panestria.memory_source o ON o.id=h.source_id"
            " WHERE h.item_id=i.id AND starts_with(o.source_uri,%s))"
            " FROM panestria.memory_item i"
            " JOIN panestria.memory_revision r ON r.item_id=i.id AND r.version=i.current_revision"
            " JOIN panestria.memory_source s ON s.id=r.source_id"
            " WHERE i.id=%s AND i.owner_id=%s AND i.project_id=%s",
            (DERIVED_SOURCE, item_id, actor.owner_id, actor.project_id),
        ).fetchone()
        if row is None:
            raise KernelDenied("not_found")
        if row[1] != expected_version:
            raise KernelDenied("version_conflict")
        if row[5] == "SUPPRESSED":
            # Correction never reactivates; the owner must unsuppress explicitly.
            raise KernelDenied("memory_suppressed")
        if classification_rank(document.label) < classification_rank(row[2]):
            if review_id is None:
                raise KernelDenied("privacy_downgrade_requires_review")
            consume_review(uow, actor, review_id, item_id, expected_version, str(row[4]), document)
        elif review_id is not None:
            raise KernelDenied("privacy_review_not_required")
        if document.kind != row[3]:
            raise KernelDenied("memory_kind_conflict")
        self._guard_source(document.pinned, document.source_uri, DERIVED_SOURCE if row[6] else "")
        self._guard_document(uow, actor, item_id, document)
        if document.pinned:
            self._guard_pins(uow, actor, item_id, document.body, document.conflict_key)
        ref = self._revision(uow, actor, item_id, int(row[0]) + 1, document, review_id)
        uow.execute(
            "UPDATE panestria.memory_item SET current_revision=%s,row_version=row_version+1,"
            " pinned=%s,conflict_key=%s,valid_from=COALESCE(%s,clock_timestamp()),valid_until=%s,retain_until=%s"
            " WHERE id=%s",
            (
                ref.revision,
                document.pinned,
                document.conflict_key,
                document.valid_from,
                document.valid_until,
                document.retain_until,
                item_id,
            ),
        )
        return MemoryRef(ref.item_id, ref.revision_id, ref.revision, expected_version + 1, ref.source_id, ref.sha256)

    def suppress(self, uow: UnitOfWork, actor: Actor, item_id: str, expected_version: int) -> int:
        return self._set_status(uow, actor, item_id, expected_version, "SUPPRESSED")

    def unsuppress(self, uow: UnitOfWork, actor: Actor, item_id: str, expected_version: int) -> int:
        """Explicitly reactivate a suppressed item; correction never does."""
        return self._set_status(uow, actor, item_id, expected_version, "ACTIVE")

    def _set_status(self, uow: UnitOfWork, actor: Actor, item_id: str, expected_version: int, status: str) -> int:
        self._lock_item(uow, actor, item_id)
        row = uow.execute(
            "SELECT i.row_version,i.status,i.pinned,r.body,i.conflict_key,i.valid_from,i.valid_until,i.retain_until"
            " FROM panestria.memory_item i"
            " JOIN panestria.memory_revision r ON r.item_id=i.id AND r.version=i.current_revision"
            " WHERE i.id=%s AND i.owner_id=%s AND i.project_id=%s",
            (item_id, actor.owner_id, actor.project_id),
        ).fetchone()
        if row is None:
            raise KernelDenied("not_found")
        if row[0] != expected_version:
            raise KernelDenied("version_conflict")
        if row[1] == status:
            return int(row[0])
        if status == "ACTIVE":
            if purge_has_begun(uow, item_id):
                raise KernelDenied("memory_purge_begun")
            self._guard_key(
                uow,
                actor,
                item_id,
                row[4],
                pinned=bool(row[2]),
                valid_from=row[5],
                valid_until=row[6],
                retain_until=row[7],
            )
            if row[2]:
                self._guard_pins(uow, actor, item_id, str(row[3]), row[4])
        uow.execute(
            "UPDATE panestria.memory_item SET status=%s,row_version=row_version+1 WHERE id=%s", (status, item_id)
        )
        return expected_version + 1

    def search(
        self,
        uow: UnitOfWork,
        actor: Actor,
        query: str,
        *,
        limit: int = 10,
        allowed_labels: tuple[DataLabel, ...] = ("PUBLIC", "INTERNAL", "CONFIDENTIAL", "RESTRICTED", "PRIVATE"),
    ) -> list[MemoryHit]:
        self._project(uow, actor)
        if not query or len(query.encode()) > 4096 or not 1 <= limit <= 20 or not allowed_labels:
            raise KernelDenied("invalid_memory_query")
        if any(label not in _LABELS for label in allowed_labels):
            raise KernelDenied("invalid_classification")
        lexemes = uow.execute("SELECT tsvector_to_array(to_tsvector('english',%s))", (query,)).fetchone()
        tsquery = lexeme_query(list(lexemes[0]) if lexemes else [])
        owner, project, labels = actor.owner_id, actor.project_id, list(allowed_labels)
        rows = uow.execute(
            _SEARCH, (tsquery, owner, project, labels, owner, project, labels, owner, project, tsquery, limit)
        ).fetchall()
        if rows and int(rows[0][12]) > limit:
            raise KernelDenied("pinned_memory_limit")
        return [
            MemoryHit(
                MemoryRef(str(r[0]), str(r[1]), int(r[2]), int(r[3]), str(r[4]), str(r[5]).strip()),
                str(r[6]),
                r[7],
                bool(r[8]),
                float(r[9]),
                "owner_pin" if r[8] else "project_fts_match",
                r[10],
                str(r[11]),
            )
            for r in rows
        ]

    def page(
        self, uow: UnitOfWork, actor: Actor, *, item_id: str = "", before: str | None = None, limit: int = 20
    ) -> MemoryPage:
        """The newest texts first. ``item_id`` may be the beginning of an id.

        ``before`` names the last revision of the page before: unlike an item, a revision never moves.
        """
        self._project(uow, actor)
        if (
            re.fullmatch(r"[0-9a-f-]{0,36}", item_id) is None
            or not 1 <= limit <= 20
            or (before is not None and re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", before) is None)
        ):
            raise KernelDenied("invalid_memory_query")
        written_at = None
        if before is not None:
            anchor = uow.execute(
                "SELECT created_at FROM panestria.memory_revision WHERE id=%s AND owner_id=%s AND project_id=%s",
                (before, actor.owner_id, actor.project_id),
            ).fetchone()
            if anchor is None:
                raise KernelDenied("not_found")
            written_at = anchor[0]
        found = uow.execute(
            _PAGE,
            (actor.owner_id, actor.project_id, item_id, item_id, item_id, written_at, written_at, before, limit + 1),
        )
        names = [column.name for column in found.description or ()]
        memories = tuple(MemoryRecord(**dict(zip(names, row, strict=True))) for row in found.fetchall())
        return MemoryPage(
            owner_id=actor.owner_id,
            project_id=actor.project_id,
            memories=memories[:limit],
            next_cursor=memories[limit - 1].revision_id if len(memories) > limit else None,
            purged=find_purged(uow, actor, item_id, limit=limit) if item_id else (),
            purging=find_purging(uow, actor, [memory.item_id for memory in memories[:limit]]),
        )

    def record_usage(
        self,
        uow: UnitOfWork,
        actor: Actor,
        ref: MemoryRef,
        observation: MemoryObservation,
        *,
        context_pack_id: str | None = None,
    ) -> str:
        return self.record_uses(uow, actor, [(ref, observation)], context_pack_id=context_pack_id)[0]

    def record_uses(
        self,
        uow: UnitOfWork,
        actor: Actor,
        uses: list[tuple[MemoryRef, MemoryObservation]],
        *,
        context_pack_id: str | None = None,
    ) -> list[str]:
        """Records any number of uses with two statements. If one revision is unknown, nothing is recorded."""
        if not uses:
            return []
        items, revisions = [ref.item_id for ref, _ in uses], [ref.revision_id for ref, _ in uses]
        unknown = uow.execute(
            "SELECT 1 FROM unnest(%s::uuid[],%s::uuid[]) AS u(item_id,revision_id) WHERE NOT EXISTS"
            " (SELECT 1 FROM panestria.memory_revision r WHERE r.id=u.revision_id AND r.item_id=u.item_id"
            " AND r.owner_id=%s AND r.project_id=%s) LIMIT 1",
            (items, revisions, actor.owner_id, actor.project_id),
        ).fetchone()
        if unknown is not None:
            raise KernelDenied("not_found")
        event_ids = [str(uuid4()) for _ in uses]
        uow.execute(
            "INSERT INTO panestria.memory_use_event"
            " (id,owner_id,project_id,item_id,revision_id,context_pack_id,stage,observer_kind,"
            " observer_id,confidence,evidence_ref)"
            " SELECT e.id,%s,%s,e.item_id,e.revision_id,%s,e.stage,e.kind,e.observer,e.confidence,e.evidence"
            " FROM unnest(%s::uuid[],%s::uuid[],%s::uuid[],%s::text[],%s::text[],%s::text[],%s::float8[],%s::text[])"
            " AS e(id,item_id,revision_id,stage,kind,observer,confidence,evidence)",
            (
                actor.owner_id,
                actor.project_id,
                context_pack_id,
                event_ids,
                items,
                revisions,
                [seen.stage for _, seen in uses],
                [seen.observer_kind for _, seen in uses],
                [seen.observer_id for _, seen in uses],
                [seen.confidence for _, seen in uses],
                [seen.evidence_ref for _, seen in uses],
            ),
        )
        return event_ids

    def history(
        self, uow: UnitOfWork, actor: Actor, item_id: str, *, after_revision: int = 0, include_text: bool = False
    ) -> dict[str, object]:
        """Every text that the memory had. Those of a forgotten one only for ``include_text``."""
        if after_revision < 0:
            raise KernelDenied("invalid_revision")
        row = uow.execute(
            "SELECT status,row_version,current_revision FROM panestria.memory_item"
            " WHERE id=%s AND owner_id=%s AND project_id=%s",
            (item_id, actor.owner_id, actor.project_id),
        ).fetchone()
        if row is None:
            for memory in find_purged(uow, actor, item_id, limit=1):
                if memory.item_id == item_id:
                    return {**memory.model_dump(mode="json"), "revisions": []}
            raise KernelDenied("not_found")
        revisions = uow.execute(
            "SELECT r.id::text,r.version,r.source_id::text,r.body,r.sha256,s.privacy_label,"
            " s.source_uri,s.review_id::text"
            " FROM panestria.memory_revision r JOIN panestria.memory_source s ON s.id=r.source_id"
            " WHERE r.item_id=%s AND r.owner_id=%s AND r.project_id=%s AND r.version>%s ORDER BY r.version LIMIT 100",
            (item_id, actor.owner_id, actor.project_id, after_revision),
        ).fetchall()
        history: dict[str, object] = {
            "item_id": item_id,
            "state": row[0],
            "row_version": row[1],
            "current_revision": row[2],
            "revisions": [
                dict(
                    revision_id=r[0],
                    revision=r[1],
                    source_id=r[2],
                    body=r[3],
                    sha256=r[4],
                    label=r[5],
                    source_uri=r[6],
                    review_id=r[7],
                )
                for r in revisions
            ],
        }
        return history if include_text else without_forgotten_text(history)


def without_forgotten_text(history: dict[str, Any]) -> dict[str, object]:
    """Leaves out the texts if the memory is forgotten, and their digests: a short text can be guessed from one."""
    if history["state"] != "SUPPRESSED":
        return history
    revisions = [
        {
            **revision,
            "body": None,
            "sha256": None,
            **(
                {
                    "classification": {
                        **revision["classification"],
                        "source_sha256": None,
                        "review_effect_digest": None,  # Of a document with the text.
                    }
                }
                if "classification" in revision
                else {}
            ),
        }
        for revision in history["revisions"]
    ]
    return {**history, "revisions": revisions, "text_omitted": True}
