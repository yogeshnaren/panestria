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
from panestria.contracts.memory import MemoryPage, MemoryRecord, MemorySubmissionV2


class MemoryClient(LocalAskClient):
    config: LocalApplicationSettings

    def _request(
        self,
        method: str,
        route: str,
        body: dict[str, Any] | None = None,
        on_text: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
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
            raise KeyboardInterrupt("memory_change_unconfirmed") from None
        if method == "GET":
            raise lost
        # The change may be saved: the database can be lost, and a fault can happen, after it has saved one.
        raise TerminalUnavailable("memory_change_unconfirmed")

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

    def find(self, given: str) -> MemoryRecord:
        """The one memory whose id begins like this."""
        beginning = given.strip().lower()
        if re.fullmatch(r"[0-9a-f-]{4,36}", beginning) is None:
            raise TerminalUnavailable("memory_id_invalid")
        found = self.page(item_id=beginning, limit=2).memories
        if len(found) != 1:
            raise TerminalUnavailable("memory_id_ambiguous") if found else TerminalUnavailable("memory_unknown")
        return found[0]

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
            page = self._list(f"/v2/memory/{memory.item_id}?after_revision={len(found)}", "revisions")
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

    def use(self, memory: MemoryRecord, *, wanted: bool) -> dict[str, Any]:
        route = f"/v2/memory/{memory.item_id}/" + ("unsuppress" if wanted else "suppress")
        return self._request("POST", route, {"expected_version": memory.row_version})
