"""The Ask page for people who do not know the project: real Chromium, owner app, HTTP and PostgreSQL.

The model and hardware are the fixtures of ``test_owner_serve.py``. ``test_mission_offline_ask.py`` has the states of a
request; this file has what the page says about them, the memories below an answer, and the keyboard.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from pathlib import Path

import httpx2 as httpx
import psycopg
import pytest
from test_local_provider import valid_frames
from test_mission_owner_app import _journey
from test_owner_serve import Owner, owner_setup  # noqa: F401  (a fixture)

from panestria.contracts.memory import MemorySubmission
from panestria.inference.runtime import MODEL, MODEL_DIGEST
from panestria.kernel.goals import Actor
from panestria.kernel.uow import UnitOfWork
from panestria.memory.service import MemoryService


@pytest.mark.requires_browser
def test_the_ask_page_explains_itself_and_sends_each_question_once(
    owner_setup: Owner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    release = tmp_path / "release"
    asked: list[str] = []

    async def slowly() -> AsyncIterator[bytes]:
        yield json.dumps({"model": MODEL, "response": "The first part", "done": False}).encode() + b"\n"
        deadline = time.monotonic() + 20
        while not release.exists():
            assert time.monotonic() < deadline, "the browser never saw the first part"
            await asyncio.sleep(0.01)
        release.unlink()
        for frame in valid_frames():
            yield json.dumps(frame).encode() + b"\n"

    async def model(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": MODEL, "digest": MODEL_DIGEST}]})
        prompt = json.loads(request.content)["prompt"]
        if prompt:  # Without one the model is only loaded.
            asked.append(prompt)
        content = slowly() if "SLOWLY" in prompt else "\n".join(json.dumps(frame) for frame in valid_frames())
        return httpx.Response(200, content=content)

    actor = Actor(owner_setup.task["owner"], owner_setup.task["project"])
    for number in range(1, 8):
        with psycopg.connect(owner_setup.task["dsn"]) as c:
            body = f"Garden fact {number}: {'roses ' * 20}\nThe second line of {number}."
            MemoryService().add(UnitOfWork(c), actor, MemorySubmission(body=body, label="CONFIDENTIAL"))
    outcome = _journey(
        owner_setup, monkeypatch, tmp_path, "ask-page.mjs", httpx.MockTransport(model), release=str(release)
    )
    with psycopg.connect(owner_setup.task["dsn"]) as c:
        # Other tests use the database too, each with a project of its own.
        states = dict(
            c.execute(
                "SELECT id::text,state FROM panestria.ask_request WHERE project_id=%s", (actor.project_id,)
            ).fetchall()
        )
    # Each question that the page sent is recorded once, and nothing else is.
    assert states.keys() == outcome["states"].keys()
    assert {key: states[key] for key, state in outcome["states"].items() if state} == {
        key: state for key, state in outcome["states"].items() if state
    }
    assert len([prompt for prompt in asked if "Do I grow roses?" in prompt]) == 1
