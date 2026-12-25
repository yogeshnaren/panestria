"""Version-2 read projections keep canonical labels and original source lineage."""

from __future__ import annotations

from dataclasses import asdict
from typing import cast

from panestria.contracts.memory import MemoryPage
from panestria.kernel.errors import KernelDenied
from panestria.kernel.goals import Actor
from panestria.kernel.uow import UnitOfWork
from panestria.memory.classification import MemoryClassificationService
from panestria.memory.service import MemoryService, without_forgotten_text


class CanonicalMemoryView:
    def __init__(self) -> None:
        self.memory = MemoryService()
        self.classification = MemoryClassificationService()

    def search(self, uow: UnitOfWork, actor: Actor, query: str, *, limit: int = 10) -> list[dict[str, object]]:
        result: list[dict[str, object]] = []
        hits = self.memory.search(uow, actor, query, limit=limit)
        rows = self.classification.rows(uow, actor, [hit.ref.source_id for hit in hits])
        for hit in hits:
            record = self.classification.check(rows.get(hit.ref.source_id))
            if (record.source_sha256, record.original_label) != (hit.ref.sha256, hit.label):
                raise KernelDenied("classification_corrupt")
            result.append(
                {**asdict(hit), "label": record.effective_label, "classification": record.model_dump(mode="json")}
            )
        return result

    def page(
        self, uow: UnitOfWork, actor: Actor, *, item_id: str = "", before: str | None = None, limit: int = 20
    ) -> MemoryPage:
        page = self.memory.page(uow, actor, item_id=item_id, before=before, limit=limit)
        rows = self.classification.rows(uow, actor, [memory.source_id for memory in page.memories])
        memories = []
        for memory in page.memories:
            record = self.classification.check(rows.get(memory.source_id))
            if (record.source_sha256, record.original_label) != (memory.sha256, memory.label):
                raise KernelDenied("classification_corrupt")
            memories.append(memory.model_copy(update={"label": record.effective_label}))
        return page.model_copy(update={"memories": tuple(memories)})

    def history(
        self, uow: UnitOfWork, actor: Actor, item_id: str, *, after_revision: int = 0, include_text: bool = False
    ) -> dict[str, object]:
        history = self.memory.history(uow, actor, item_id, after_revision=after_revision, include_text=True)
        revisions = cast(list[dict[str, object]], history["revisions"])
        rows = self.classification.rows(uow, actor, [str(revision["source_id"]) for revision in revisions])
        for revision in revisions:
            record = self.classification.check(rows.get(str(revision["source_id"])))
            if (record.source_sha256, record.original_label) != (revision["sha256"], revision["label"]):
                raise KernelDenied("classification_corrupt")
            revision["label"] = record.effective_label
            revision["classification"] = record.model_dump(mode="json")
        return {**(history if include_text else without_forgotten_text(history)), "schema_version": 2}
