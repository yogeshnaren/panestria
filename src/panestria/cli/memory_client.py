"""The memory routes of the running app, for its owner. No write is sent twice."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

import httpx2 as httpx
from pydantic import ValidationError

from panestria.cli.tui_client import LocalAskClient, TerminalUnavailable
from panestria.config_local import LocalApplicationSettings
from panestria.contracts.memory import MemoryPage, MemoryRecord, MemorySubmissionV2, PurgedMemory

# The server begins no new part of a purge after 50 seconds, and a part may take up to 60. Then it removes old copies,
# for a minute at most, and cleans the other tables, for 45 seconds and some more.
PURGE_SECONDS = 240.0
PREVIEW_SECONDS = 10.0


class MemoryClient(LocalAskClient):
    config: LocalApplicationSettings

    def _seconds(self, method: str, route: str) -> float:
        if route.endswith("/purge"):
            return PURGE_SECONDS if method == "POST" else PREVIEW_SECONDS
        return super()._seconds(method, route)

    def _request(
        self,
        method: str,
        route: str,
        body: dict[str, Any] | None = None,
        on_text: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        # Only a purge is safe to repeat, so it has a sentence of its own.
        unconfirmed = "memory_purge_unconfirmed" if route.endswith("/purge") else "memory_change_unconfirmed"
        try:
            return asyncio.run(self._bounded(method, route, body, on_text))
        except httpx.ConnectError:
            raise TerminalUnavailable("server_not_running") from None
        except TerminalUnavailable as exc:
            if exc.code == "invalid_response":
                lost = TerminalUnavailable("memory_answer_unusable")
            elif exc.code in {"database_unavailable", "internal_error"}:
                lost = exc
            else:
                raise
        except (TimeoutError, httpx.HTTPError, OSError):
            lost = TerminalUnavailable("memory_unanswered")
        except (
            ValueError,
            RecursionError,
        ):  # Panestria always answers with a JSON object. Another program with its port does not.
            lost = TerminalUnavailable("memory_answer_unusable")
        except KeyboardInterrupt:
            if method == "GET":
                raise
            raise KeyboardInterrupt(unconfirmed) from None
        if method == "GET":
            raise lost
        # The change may be saved: the database can be lost, and a fault can happen, after it has saved one.
        raise TerminalUnavailable(unconfirmed)

    def page(self, *, item_id: str = "", before: str | None = None, limit: int = 20) -> MemoryPage:
        query = {"limit": limit, "item_id": item_id, **({"before": before} if before else {})}
        try:
            # An argument can be bytes that are no text. The app refuses what replaces them.
            route = "/v2/memory?" + urlencode(query, errors="replace")
            page = MemoryPage.model_validate(self._request("GET", route))
        except ValidationError:
            raise TerminalUnavailable("request_unavailable") from None
        if (page.owner_id, page.project_id) != (str(self.config.owner_id), str(self.config.project_id)):
            raise TerminalUnavailable("server_scope_mismatch")
        return page

    def _named(self, given: str) -> MemoryPage:
        beginning = given.strip().lower()
        if re.fullmatch(r"[0-9a-f-]{4,36}", beginning) is None:
            raise TerminalUnavailable("memory_id_invalid")
        return self.page(item_id=beginning, limit=2)

    def find(self, given: str) -> MemoryRecord:
        """The one memory whose id begins like this."""
        page = self._named(given)
        if len(page.memories) != 1:
            unknown = "memory_purged" if page.purged else "memory_unknown"
            raise TerminalUnavailable("memory_id_ambiguous" if page.memories else unknown)
        return page.memories[0]

    def find_any(self, given: str) -> MemoryRecord | PurgedMemory:
        """The one that ever had an id like this. If it is deleted, no other memory with such an id takes its place."""
        page = self._named(given)
        found: tuple[MemoryRecord | PurgedMemory, ...] = (*page.memories, *page.purged)
        if len(found) != 1:
            raise TerminalUnavailable("memory_id_ambiguous" if found else "memory_unknown")
        return found[0]

    def purge_has_begun(self, memory: MemoryRecord) -> bool:
        return memory.item_id in self.page(item_id=memory.item_id, limit=1).purging

    def _list(self, route: str, name: str) -> list[dict[str, Any]]:
        found = self._request("GET", route).get(name)
        if not isinstance(found, list):
            raise TerminalUnavailable("request_unavailable")
        return found

    def search(self, words: str) -> list[dict[str, Any]]:
        return self._list("/v2/memory/search?" + urlencode({"q": words, "limit": 20}), "hits")

    def revisions(self, memory: MemoryRecord) -> list[dict[str, Any]]:
        """Every text this memory ever had, the oldest first."""
        found: list[dict[str, Any]] = []
        while len(found) < memory.revision:
            # The owner named this memory, so also if it is forgotten.
            query = urlencode({"after_revision": len(found), "include_text": "true"})
            page = self._list(f"/v2/memory/{memory.item_id}?{query}", "revisions")
            if not page:
                break
            found += page
        return found

    def add(self, document: MemorySubmissionV2) -> dict[str, Any]:
        self.page(limit=1)  # The same owner and project have to answer before the text leaves this command.
        return self._request("POST", "/v2/memory", document.model_dump(mode="json"))

    def correct(self, memory: MemoryRecord, **changes: Any) -> dict[str, Any]:
        """A correction replaces all of a memory, so everything that does not change is sent again."""
        document = {
            "schema_version": 2,
            "body": memory.body,
            "label": memory.label,
            "kind": memory.kind,
            "pinned": memory.pinned,
            "source_uri": memory.source_uri,
            "conflict_key": memory.conflict_key,
            # Without a time it counts from now, which makes it the newest fact of its key.
            "valid_from": None if memory.validity == "CURRENT" else memory.valid_from.isoformat(),
            "valid_until": memory.valid_until and memory.valid_until.isoformat(),
            "retain_until": memory.retain_until and memory.retain_until.isoformat(),
            **changes,
        }
        body = {"expected_version": memory.row_version, "document": document}
        return self._request("POST", f"/v2/memory/{memory.item_id}/correct", body)

    def purge_preview(self, memory: MemoryRecord) -> dict[str, Any]:
        """What would be deleted, in numbers."""
        return self._request("GET", f"/v2/memory/{memory.item_id}/purge")

    def purge(self, memory: MemoryRecord | PurgedMemory, *, rewrite: bool = False) -> dict[str, Any]:
        """Irreversible. While the state is PURGING, the next one goes on. For a deleted memory it only tries again
        to remove old copies."""
        version = memory.row_version if isinstance(memory, MemoryRecord) else 0
        return self._request(
            "POST", f"/v2/memory/{memory.item_id}/purge", {"expected_version": version, "rewrite": rewrite}
        )

    def use(self, memory: MemoryRecord, *, wanted: bool) -> dict[str, Any]:
        route = f"/v2/memory/{memory.item_id}/" + ("unsuppress" if wanted else "suppress")
        return self._request("POST", route, {"expected_version": memory.row_version})
