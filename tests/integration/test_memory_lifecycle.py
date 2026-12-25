"""AI-P2b: suppression is only lifted explicitly, and the newest conflicting fact wins."""

from __future__ import annotations

import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from test_aos_009 import _client
from test_ask_kernel import initialize
from test_local_provider import transport, valid_frames

from panestria.api.main import mount_ask_api
from panestria.api.routes.ask import AskApi
from panestria.contracts.memory import MemorySubmission
from panestria.contracts.model_manifest import MIN_MODEL_THREADS
from panestria.inference.local import LocalProvider
from panestria.kernel.errors import KernelDenied
from panestria.kernel.goals import Actor
from panestria.kernel.uow import UnitOfWork
from panestria.memory.context import ContextCompiler
from panestria.memory.reclassification import ReclassificationService
from panestria.memory.service import MemoryService
from panestria.resources.hardware import HardwareProbe

CLI = {"Authorization": "Bearer test-only-cli-token-at-least-16"}
ARCHIVE = Path(__file__).resolve().parents[2] / "docs/specification/attachments/agentos-skills-v0.1.0.zip"


def test_ai_p2b_correction_never_reactivates_and_unsuppress_is_explicit(r1_task):
    actor, service = Actor(r1_task["owner"], r1_task["project"]), MemoryService()
    with psycopg.connect(r1_task["dsn"]) as c:
        uow = UnitOfWork(c)
        ref = service.add(uow, actor, MemorySubmission(body="Deploy on Fridays", label="INTERNAL"))
        assert service.suppress(uow, actor, ref.item_id, 0) == 1
        c.commit()
        with pytest.raises(KernelDenied, match="^memory_suppressed$"), c.transaction():
            service.correct(uow, actor, ref.item_id, 1, MemorySubmission(body="Deploy on Mondays", label="INTERNAL"))
        assert service.search(uow, actor, "Deploy") == []
        with pytest.raises(KernelDenied, match="version_conflict"), c.transaction():
            service.unsuppress(uow, actor, ref.item_id, 0)
        with pytest.raises(KernelDenied, match="not_found"), c.transaction():
            service.unsuppress(uow, Actor(actor.owner_id, str(uuid4())), ref.item_id, 1)
        assert service.unsuppress(uow, actor, ref.item_id, 1) == 2
        assert service.unsuppress(uow, actor, ref.item_id, 2) == 2  # Already active: unchanged.
        corrected = service.correct(
            uow, actor, ref.item_id, 2, MemorySubmission(body="Deploy on Mondays", label="INTERNAL")
        )
        c.commit()
        assert corrected.revision == 2 and corrected.row_version == 3
        assert [hit.body for hit in service.search(uow, actor, "Deploy")] == ["Deploy on Mondays"]


def test_ai_p2b_newest_fact_per_conflict_key_wins_and_pins_are_not_dropped(r1_task):
    actor, service, compiler = Actor(r1_task["owner"], r1_task["project"]), MemoryService(), ContextCompiler()
    now = datetime.now(UTC)
    with psycopg.connect(r1_task["dsn"]) as c:
        uow = UnitOfWork(c)

        def fact(body, key, age, **changes):
            document = MemorySubmission(
                body=body, label="INTERNAL", conflict_key=key, valid_from=now - timedelta(days=age), **changes
            )
            return service.add(uow, actor, document)

        old = fact("Database host is alpha", "db-host", 3)
        new = fact("Database host is bravo", "db-host", 1)
        other = fact("Database port is 5432", "db-port", 2)
        c.commit()
        pack = compiler.compose(uow, actor, str(uuid4()), "Which host and port?", "INTERNAL")
        c.commit()
        assert {ref.item_id for ref in pack.sources} == {new.item_id, other.item_id}
        assert "alpha" not in pack.prompt and "bravo" in pack.prompt
        sources = c.execute("SELECT metadata->'sources' FROM panestria.context_pack WHERE id=%s", (pack.id,)).fetchone()
        flags = {item["item_id"]: (item["included"], item.get("superseded", False)) for item in sources[0]}
        assert flags[old.item_id] == (False, True) and flags[new.item_id] == (True, False)
        assert c.execute(
            "SELECT stage FROM panestria.memory_use_event WHERE context_pack_id=%s AND item_id=%s",
            (pack.id, old.item_id),
        ).fetchall() == [("retrieved",)]
        compiler.revalidate(uow, actor, pack)
        # A pinned fact superseded by a newer one is surfaced as a conflict, never dropped. No write leads there
        # any more, but a database from before that rule can hold it.
        pin = MemorySubmission(
            body="Database host is alpha",
            label="INTERNAL",
            conflict_key="db-host",
            valid_from=now - timedelta(days=3),
            pinned=True,
        )
        with pytest.raises(KernelDenied, match="^memory_key_pinned$"), c.transaction():
            service.correct(uow, actor, old.item_id, 0, pin)
        c.execute("UPDATE panestria.memory_item SET pinned=true WHERE id=%s", (old.item_id,))
        c.commit()
        with pytest.raises(KernelDenied, match="^pinned_memory_conflict$"), c.transaction():
            compiler.compose(uow, actor, str(uuid4()), "Which host and port?", "INTERNAL")


def test_ai_p2b_v2_http_unsuppress(r1_task, tmp_path):
    initialize(r1_task, tmp_path)
    client = _client(r1_task)
    mocked, calls = transport(valid_frames())
    mount_ask_api(
        client.app,
        AskApi(
            LocalProvider(Path("/synthetic"), transport=mocked, threads=MIN_MODEL_THREADS),
            lambda: HardwareProbe(ARCHIVE).collect(preset="omen-8gb"),
        ),
    )
    document = {"schema_version": 2, "body": "Synthetic lifecycle preference", "label": "INTERNAL"}
    item = client.post("/v2/memory", json=document, headers=CLI).json()["item_id"]
    path = f"/v2/memory/{item}"
    assert client.post(path + "/suppress", json={"expected_version": 0}, headers=CLI).json()["row_version"] == 1
    refused = client.post(path + "/correct", json={"expected_version": 1, "document": document}, headers=CLI)
    assert refused.status_code == 422 and refused.json()["code"] == "memory_suppressed"
    restored = client.post(path + "/unsuppress", json={"expected_version": 1}, headers=CLI)
    assert restored.status_code == 200
    assert json.loads(restored.text) == {"schema_version": 2, "item_id": item, "row_version": 2, "state": "ACTIVE"}
    # The history shows the texts of a forgotten memory only to those who ask for them.
    for version, digest in ((1, None), (2, "classification")):
        route = f"/v{version}/memory/{item}"
        client.post(path + "/suppress", json={"expected_version": 2 * version}, headers=CLI)
        hidden = client.get(route, headers=CLI)
        (revision,) = hidden.json()["revisions"]
        assert hidden.json()["text_omitted"] is True and hidden.json()["state"] == "SUPPRESSED"
        assert document["body"] not in hidden.text and hashlib.sha256(document["body"].encode()).hexdigest() not in (
            hidden.text
        )
        assert (revision["body"], revision["sha256"], revision["revision"]) == (None, None, 1)
        asked = client.get(route, params={"include_text": True}, headers=CLI).json()
        assert asked["revisions"][0]["body"] == document["body"] and "text_omitted" not in asked
        assert digest is None or asked["revisions"][0][digest]["source_sha256"] == asked["revisions"][0]["sha256"]
        client.post(path + "/unsuppress", json={"expected_version": 2 * version + 1}, headers=CLI)
        in_use = client.get(route, headers=CLI).json()
        assert in_use["revisions"] == asked["revisions"] and "text_omitted" not in in_use
    stale = client.post(path + "/unsuppress", json={"expected_version": 0}, headers=CLI)
    assert stale.status_code == 422 and stale.json()["code"] == "version_conflict"
    assert calls == []


@pytest.mark.parametrize("second", ["correct", "suppress", "unsuppress", "propose"])
def test_a_change_that_waited_for_a_correction_is_told_of_it(r1_task, tmp_path, second):
    actor, _ = initialize(r1_task, tmp_path)
    service = MemoryService()
    document = MemorySubmission(body="I drink water.", label="CONFIDENTIAL")
    with psycopg.connect(r1_task["dsn"]) as c:
        ref = service.add(UnitOfWork(c), actor, MemorySubmission(body="I drink tea.", label="CONFIDENTIAL"))

    def change():
        with psycopg.connect(r1_task["dsn"], application_name=ref.item_id) as c:
            with pytest.raises(KernelDenied) as refused:
                if second == "correct":
                    service.correct(UnitOfWork(c), actor, ref.item_id, 0, document)
                elif second == "propose":
                    public = document.model_copy(update={"label": "PUBLIC"})
                    ReclassificationService().propose(UnitOfWork(c), actor, ref.item_id, 0, public)
                else:
                    getattr(service, second)(UnitOfWork(c), actor, ref.item_id, 0)
            return refused.value.code

    with psycopg.connect(r1_task["dsn"]) as c, psycopg.connect(r1_task["dsn"], autocommit=True) as watch:
        service.correct(UnitOfWork(c), actor, ref.item_id, 0, document)
        with ThreadPoolExecutor(1) as pool:
            waiting = pool.submit(change)
            deadline = time.monotonic() + 10
            while not watch.execute(
                "SELECT 1 FROM pg_stat_activity WHERE application_name=%s AND wait_event_type='Lock'", (ref.item_id,)
            ).fetchone():
                assert time.monotonic() < deadline and not waiting.done()
                time.sleep(0.01)
            c.commit()
            assert waiting.result(10) == "version_conflict"
