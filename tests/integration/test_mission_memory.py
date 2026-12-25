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
from pathlib import Path
from typing import Any

import psycopg
import pytest
from test_local_provider import transport, valid_frames
from test_owner_serve import Owner, owner_setup, running  # noqa: F401  (a fixture)

from browser_support import browser_node
from panestria.contracts.memory import MemorySubmission
from panestria.kernel.goals import Actor
from panestria.kernel.uow import UnitOfWork
from panestria.memory.service import MemoryService

APP = Path(__file__).resolve().parents[2] / "apps/mission-control"


def journey(
    owner: Owner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str
) -> tuple[dict[str, Any], list[str]]:
    """What ``tests/memory.mjs`` reports, and the prompts that reached the model."""
    owner.assets = APP / "dist"
    actor = Actor(owner.task["owner"], owner.task["project"])
    for number in range(1, 12):
        with psycopg.connect(owner.task["dsn"]) as c:
            document = MemorySubmission(body=f"Old fact {number}.", label="CONFIDENTIAL")
            newest = MemoryService().add(UnitOfWork(c), actor, document)
    fixture, picture = tmp_path / "browser.json", tmp_path / "memory.png"
    settings = {"origin": owner.config.origin, "python": sys.executable, "config": str(owner.path)}
    fixture.write_text(json.dumps({**settings, "journey": name, "newest": newest.item_id}))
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
    assert texts == []
    # Two texts; a pin repeats the text. The browser saved it with the label that Ask can search.
    assert [(m.revision, m.state, m.pinned, m.label) for m in memories] == [(3, "ACTIVE", True, "CONFIDENTIAL")]


@pytest.mark.requires_browser
def test_browser_shows_memories_only_to_an_ask_session(
    owner_setup: Owner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    assert journey(owner_setup, monkeypatch, tmp_path, "sessions") == ({}, [])
