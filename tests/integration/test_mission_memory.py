"""The Memory view in real Chromium, on the owner app with real HTTP and PostgreSQL.

The model and hardware are the fixtures of ``test_owner_serve.py``. The model keeps each prompt, so the test sees
which memories an answer really had.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import pytest
from test_local_provider import transport, valid_frames
from test_owner_serve import Owner, owner_setup, running  # noqa: F401  (a fixture)

from browser_support import browser_node
from panestria.api.routes import memory_v2
from panestria.contracts.memory import MemorySubmission
from panestria.kernel.goals import Actor
from panestria.kernel.uow import UnitOfWork
from panestria.memory import purge
from panestria.memory.service import MemoryService

WORDS = ("rivers", "lamps", "stamps", "clouds", "bricks")
APP = Path(__file__).resolve().parents[2] / "apps/mission-control"


def journey(
    owner: Owner,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    name: str,
    facts: int = 11,
    items: tuple[str, ...] = (),
) -> tuple[dict[str, Any], list[str]]:
    """What ``tests/memory.mjs`` reports, and the prompts that reached the model."""
    owner.assets = APP / "dist"
    actor = Actor(owner.task["owner"], owner.task["project"])
    for number in range(1, facts + 1):
        with psycopg.connect(owner.task["dsn"]) as c:
            document = MemorySubmission(body=f"Old fact {number}.", label="CONFIDENTIAL")
            newest = MemoryService().add(UnitOfWork(c), actor, document)
    fixture, picture = tmp_path / "browser.json", tmp_path / "memory.png"
    settings = {"origin": owner.config.origin, "python": sys.executable, "config": str(owner.path)}
    fixture.write_text(json.dumps({**settings, "journey": name, "newest": newest.item_id, "items": items}))
    fixture.chmod(0o600)
    with running(owner, monkeypatch) as server:
        model, calls = transport(valid_frames())
        application: Any = server.config.app
        application.state.ask_api.provider.transport = model
        result = subprocess.run(
            [browser_node(), "tests/memory.mjs"],
            cwd=APP,
            env={
                **os.environ,
                "PANESTRIA_BROWSER_FIXTURE": str(fixture),
                "PANESTRIA_BROWSER_SCREENSHOT": str(picture),
            },
            capture_output=True,
            text=True,
            timeout=120,
        )
    assert result.returncode == 0, result.stdout + result.stderr
    if (target := os.environ.get("PANESTRIA_MISSION_SCREENSHOT")) and picture.exists():
        shutil.copyfile(picture, target)
    prompts = [json.loads(call.content)["prompt"] for call in calls if call.url.path == "/api/generate"]
    return json.loads(result.stdout), prompts


@pytest.mark.requires_browser
def test_browser_saves_corrects_forgets_and_pins_what_answers_use(
    owner_setup: Owner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    outcome, prompts = journey(owner_setup, monkeypatch, tmp_path, "memories")
    first, corrected, forgotten, pinned, before_the_purge = prompts
    assert "I drink tea, not coffee." in first
    assert "I drink coffee. <img" in corrected and "I drink tea" not in corrected
    assert "I drink" not in forgotten.replace("Do I drink", "")
    assert "I drink coffee. <img" in pinned
    assert "My bike is green." in before_the_purge
    actor = Actor(owner_setup.task["owner"], owner_setup.task["project"])
    with psycopg.connect(owner_setup.task["dsn"]) as c:
        memories = MemoryService().page(UnitOfWork(c), actor, item_id=outcome["item"]).memories
        purged = MemoryService().page(UnitOfWork(c), actor, item_id=outcome["purged"]).purged
        texts = c.execute("SELECT body FROM panestria.memory_source WHERE body LIKE '%bike%'").fetchall()
    assert [(memory.texts, memory.answers) for memory in purged] == [(2, 1)]
    assert texts == [("Ana says: my bike is green!",)]  # Another memory, which only has the same words in it.
    # Two texts; a pin repeats the text. The browser saved it with the label that Ask can search.
    assert [(m.revision, m.state, m.pinned, m.label) for m in memories] == [(3, "ACTIVE", True, "CONFIDENTIAL")]


@pytest.mark.requires_browser
def test_browser_loses_no_text_and_says_what_was_saved(
    owner_setup: Owner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Double clicks, typing during a save, conflicts, refused reads and ended sessions."""
    actor = Actor(owner_setup.task["owner"], owner_setup.task["project"])
    began, ends, kept = (datetime(year, 5, 17, 6, 30, 1, 234567, tzinfo=UTC) for year in (2020, 2070, 2071))
    card = MemorySubmission(
        body="My library card is blue.",
        label="PUBLIC",
        kind="preference",
        source_uri="letter:42",
        conflict_key="card",
        valid_from=began,
        valid_until=ends,
        retain_until=kept,
    )
    with psycopg.connect(owner_setup.task["dsn"]) as c:
        item = MemoryService().add(UnitOfWork(c), actor, card).item_id
    before = datetime.now(UTC)
    journey(owner_setup, monkeypatch, tmp_path, "interruptions", facts=30)
    with psycopg.connect(owner_setup.task["dsn"]) as c:
        (memory,) = MemoryService().page(UnitOfWork(c), actor, item_id=item).memories
    # Only the text is new, and with it the day from which the fact counts.
    assert memory.body == "My library card is green."
    assert (memory.label, memory.kind, memory.source_uri, memory.conflict_key) == (
        card.label,
        card.kind,
        card.source_uri,
        card.conflict_key,
    )
    assert (memory.valid_until, memory.retain_until) == (ends, kept)
    assert memory.valid_from > before


@pytest.mark.requires_browser
def test_browser_deletes_in_parts_and_only_after_a_second_step(
    owner_setup: Owner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Each request deletes the digests of one answer, as if there were very many of them."""
    whole = memory_v2._PURGE.purge
    monkeypatch.setattr(purge, "_ANSWERS_AT_ONCE", 1)
    monkeypatch.setattr(memory_v2._PURGE, "purge", lambda *request: whole(*request, seconds=0))
    actor = Actor(owner_setup.task["owner"], owner_setup.task["project"])
    texts = ["Onionsoup", "onionsoup!", "Onionsoups are a fact.", *(f"This fact is about {word}." for word in WORDS)]
    items = []
    for text in texts:
        with psycopg.connect(owner_setup.task["dsn"]) as c:
            items.append(
                MemoryService().add(UnitOfWork(c), actor, MemorySubmission(body=text, label="CONFIDENTIAL")).item_id
            )
    journey(owner_setup, monkeypatch, tmp_path, "deletion", facts=1, items=tuple(items))
    with psycopg.connect(owner_setup.task["dsn"]) as c:
        rows = c.execute("SELECT body FROM panestria.memory_source WHERE body = ANY(%s)", (texts,)).fetchall()
    # The fourth and the fifth one were not deleted to the end.
    assert {body for (body,) in rows} == {"onionsoup!", *texts[2:5]}


@pytest.mark.requires_browser
def test_browser_shows_memories_only_to_an_ask_session(
    owner_setup: Owner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    assert journey(owner_setup, monkeypatch, tmp_path, "sessions") == ({}, [])
