"""The list of memories: newest text first, in pages, only the caller's own, and nothing of it is hidden."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from test_aos_009 import _client
from test_ask_kernel import initialize
from test_local_provider import transport, valid_frames
from test_owner_sessions import Owner, _session, owner  # noqa: F401  (a fixture)

from panestria.api.main import mount_ask_api
from panestria.api.routes.ask import AskApi
from panestria.contracts.memory import MemorySubmission
from panestria.contracts.model_manifest import MIN_MODEL_THREADS
from panestria.inference.local import LocalProvider
from panestria.kernel.goals import Actor
from panestria.kernel.uow import UnitOfWork
from panestria.memory.service import MemoryRef, MemoryService
from panestria.resources.hardware import HardwareProbe

ARCHIVE = Path(__file__).resolve().parents[2] / "docs/specification/attachments/agentos-skills-v0.1.0.zip"
CLI = {"Authorization": "Bearer test-only-cli-token-at-least-16"}
SERVICE = MemoryService()


@pytest.fixture
def client(r1_task: dict[str, str], tmp_path: Path) -> Any:
    initialize(r1_task, tmp_path)
    client: Any = _client(r1_task)
    mount_ask_api(
        client.app,
        AskApi(
            LocalProvider(Path("/synthetic"), transport=transport(valid_frames())[0], threads=MIN_MODEL_THREADS),
            lambda: HardwareProbe(ARCHIVE).collect(preset="omen-8gb"),
        ),
    )
    return client


def save(task: dict[str, str], body: str, *, actor: Actor | None = None, **fields: Any) -> MemoryRef:
    document = MemorySubmission.model_validate({"body": body, "label": "CONFIDENTIAL", **fields})
    with psycopg.connect(task["dsn"]) as c:
        return SERVICE.add(UnitOfWork(c), actor or Actor(task["owner"], task["project"]), document)


def listed(client: Any, **query: Any) -> dict[str, Any]:
    response = client.get("/v2/memory", params=query, headers=CLI)
    assert response.status_code == 200, response.text
    page: dict[str, Any] = response.json()
    return page


def bodies(page: dict[str, Any]) -> list[str]:
    return [memory["body"] for memory in page["memories"]]


def test_the_newest_text_is_first_and_pages_do_not_overlap(client: Any, r1_task: dict[str, str]) -> None:
    refs = [save(r1_task, f"Fact {number}") for number in range(5)]
    first = listed(client, limit=2)
    assert bodies(first) == ["Fact 4", "Fact 3"]
    assert (first["owner_id"], first["project_id"]) == (r1_task["owner"], r1_task["project"])
    # The last memory of the page is corrected before the next page is read: it moves, the place does not.
    with psycopg.connect(r1_task["dsn"]) as c:
        corrected = MemorySubmission(body="Fact 3, corrected", label="CONFIDENTIAL")
        SERVICE.correct(UnitOfWork(c), Actor(r1_task["owner"], r1_task["project"]), refs[3].item_id, 0, corrected)
    second = listed(client, limit=2, before=first["next_cursor"])
    third = listed(client, limit=2, before=second["next_cursor"])
    assert (bodies(second), bodies(third), third["next_cursor"]) == (["Fact 2", "Fact 1"], ["Fact 0"], None)
    assert bodies(listed(client))[0] == "Fact 3, corrected"


def test_a_memory_carries_everything_a_correction_must_keep(client: Any, r1_task: dict[str, str]) -> None:
    now = datetime.now(UTC)
    until = now + timedelta(days=3)
    save(r1_task, "Drink tea", kind="preference", conflict_key="drink", valid_until=until)
    memory = listed(client)["memories"][0]
    shown = {
        name: memory[name] for name in ("kind", "conflict_key", "pinned", "label", "state", "validity", "revision")
    }
    assert shown == {
        "kind": "preference",
        "conflict_key": "drink",
        "pinned": False,
        "label": "CONFIDENTIAL",
        "state": "ACTIVE",
        "validity": "CURRENT",
        "revision": 1,
    }
    assert datetime.fromisoformat(memory["valid_until"]) == until


def test_forgotten_ended_and_later_memories_are_listed_as_such(client: Any, r1_task: dict[str, str]) -> None:
    now = datetime.now(UTC)
    forgotten = save(r1_task, "Forgotten")
    save(r1_task, "Ended", valid_from=now - timedelta(days=2), valid_until=now - timedelta(days=1))
    save(r1_task, "Later", valid_from=now + timedelta(days=1))
    with psycopg.connect(r1_task["dsn"]) as c:
        SERVICE.suppress(UnitOfWork(c), Actor(r1_task["owner"], r1_task["project"]), forgotten.item_id, 0)
    assert [(m["body"], m["state"], m["validity"]) for m in listed(client)["memories"]] == [
        ("Later", "ACTIVE", "LATER"),
        ("Ended", "ACTIVE", "ENDED"),
        ("Forgotten", "SUPPRESSED", "CURRENT"),
    ]


def test_every_label_is_listed_as_the_one_that_counts(client: Any, r1_task: dict[str, str]) -> None:
    for label in ("PUBLIC", "INTERNAL", "CONFIDENTIAL", "RESTRICTED", "PRIVATE"):
        save(r1_task, label, label=label)
    assert {memory["body"]: memory["label"] for memory in listed(client)["memories"]} == {
        "PUBLIC": "PUBLIC",
        "INTERNAL": "INTERNAL",
        "CONFIDENTIAL": "CONFIDENTIAL",
        "RESTRICTED": "RESTRICTED",
        "PRIVATE": "RESTRICTED",
    }


def test_the_beginning_of_an_id_or_of_any_of_its_sources_finds_a_memory(client: Any, r1_task: dict[str, str]) -> None:
    ref = save(r1_task, "Old text")
    save(r1_task, "Another memory")
    with psycopg.connect(r1_task["dsn"]) as c:
        document = MemorySubmission(body="New text", label="CONFIDENTIAL")
        SERVICE.correct(UnitOfWork(c), Actor(r1_task["owner"], r1_task["project"]), ref.item_id, 0, document)
    # An answer from before the correction names the source of the old text.
    for given in (ref.item_id, ref.item_id[:13], ref.source_id, ref.source_id[:13]):
        assert bodies(listed(client, item_id=given)) == ["New text"], given


def test_other_projects_and_owners_are_invisible_and_unchangeable(client: Any, r1_task: dict[str, str]) -> None:
    other_project, other_owner = Actor(r1_task["owner"], str(uuid4())), Actor(str(uuid4()), str(uuid4()))
    with psycopg.connect(r1_task["dsn"]) as c:
        c.execute("INSERT INTO panestria.principal(id,display_name) VALUES (%s,'another')", (other_owner.owner_id,))
        for actor in (other_project, other_owner):
            c.execute("INSERT INTO panestria.project(id,owner_id) VALUES (%s,%s)", (actor.project_id, actor.owner_id))
    save(r1_task, "My own tea")
    for actor in (other_project, other_owner):
        ref = save(r1_task, "Somebody else's tea", actor=actor)
        assert bodies(listed(client)) == ["My own tea"]
        assert bodies(listed(client, item_id=ref.item_id)) == bodies(listed(client, item_id=ref.source_id)) == []
        hits = client.get("/v2/memory/search", params={"q": "tea"}, headers=CLI).json()["hits"]
        assert [hit["body"] for hit in hits] == ["My own tea"]
        route = f"/v2/memory/{ref.item_id}"
        document = {"schema_version": 2, "body": "Changed", "label": "CONFIDENTIAL"}
        refusals = [
            client.get("/v2/memory", params={"before": ref.revision_id}, headers=CLI),
            client.get(route, headers=CLI),
            client.post(route + "/correct", json={"expected_version": 0, "document": document}, headers=CLI),
            client.post(route + "/suppress", json={"expected_version": 0}, headers=CLI),
            client.post(route + "/unsuppress", json={"expected_version": 0}, headers=CLI),
        ]
        assert {(r.status_code, r.json()["code"]) for r in refusals} == {(404, "not_found")}
        with psycopg.connect(r1_task["dsn"]) as c:
            page = SERVICE.page(UnitOfWork(c), actor)
        assert [(m.body, m.state, m.row_version) for m in page.memories] == [("Somebody else's tea", "ACTIVE", 0)]


@pytest.mark.parametrize(
    "query",
    [
        {"limit": 0},
        {"limit": 21},
        {"item_id": "%"},
        {"item_id": "ABCD"},
        {"item_id": "0" * 37},
        {"before": "0"},
        {"before": "x' OR 1=1"},
    ],
)
def test_a_query_outside_the_limits_is_refused(client: Any, query: dict[str, Any]) -> None:
    response = client.get("/v2/memory", params=query, headers=CLI)
    assert (response.status_code, response.json()["code"]) == (422, "invalid_memory_query")


def test_the_list_needs_the_token(client: Any) -> None:
    assert client.get("/v2/memory").status_code == 401
    assert client.get("/v2/memory", headers={"Authorization": "Bearer another-token-of-some-length"}).status_code == 401


def test_only_a_session_for_ask_reads_and_writes_memories(owner: Owner) -> None:  # noqa: F811
    document = {"schema_version": 2, "body": "I drink tea.", "label": "CONFIDENTIAL"}
    browser = owner.client()
    for scope, expected in (("activity", 403), ("build", 403), ("ask", 201)):
        session = _session(owner, scope)
        headers = session.headers(csrf=session.csrf, origin=owner.origin)
        written = browser.post("/v2/memory", headers=headers, json=document)
        read = browser.get("/v2/memory", headers=session.headers())
        assert (written.status_code, read.status_code) == (expected, 200 if scope == "ask" else 403), scope
        if scope != "ask":
            assert written.json()["code"] == read.json()["code"] == "session_scope_denied"
        else:
            without = browser.post("/v2/memory", headers=session.headers(origin=owner.origin), json=document)
            assert (without.status_code, without.json()["code"]) == (403, "csrf_denied")
            assert bodies(read.json()) == ["I drink tea."]


def test_of_two_simultaneous_corrections_one_is_saved_and_one_is_refused(client: Any, r1_task: dict[str, str]) -> None:
    ref = save(r1_task, "I drink tea.")
    texts = ["I drink coffee.", "I drink water."]

    def correct(body: str) -> tuple[int, str | None]:
        document = {"schema_version": 2, "body": body, "label": "CONFIDENTIAL"}
        request = {"expected_version": 0, "document": document}
        response = client.post(f"/v2/memory/{ref.item_id}/correct", json=request, headers=CLI)
        return response.status_code, response.json().get("code")

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(correct, texts))
    assert sorted(results, key=str) == [(201, None), (422, "version_conflict")]
    memory = listed(client)["memories"][0]
    assert (memory["revision"], memory["body"]) == (2, texts[results.index((201, None))])
