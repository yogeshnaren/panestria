"""E5: the model is loaded before the first question, and never at the cost of one."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from threading import Event
from uuid import uuid4

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient
from test_local_provider import request as inference_request
from test_local_provider import valid_frames
from test_local_server import configured as configured  # noqa: F401

from panestria.api.routes.ask import AskApi
from panestria.cli.tui import AskTerminal
from panestria.contracts.inference import InferenceUnavailable
from panestria.inference.local import LocalProvider
from panestria.inference.runtime import MODEL, MODEL_DIGEST
from panestria.memory.context import ContextCompiler
from panestria.resources.admission import RuntimeGovernor
from panestria.resources.hardware import read_host_capacity

pytestmark = pytest.mark.usefixtures("loads_early")


class Model:
    """Stands in for the model's container. Loading lasts until ``loaded`` is set."""

    def __init__(self) -> None:
        self.loaded = Event()
        self.sent: list[dict] = []
        self.cancelled = self.refuses = False

    async def handle(self, call: httpx.Request) -> httpx.Response:
        if call.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": MODEL, "digest": MODEL_DIGEST}]})
        body = json.loads(call.content)
        self.sent.append(body)
        if body["stream"]:
            return httpx.Response(200, content="\n".join(json.dumps(frame) for frame in valid_frames()))
        try:
            while not self.loaded.is_set():
                await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return httpx.Response(500 if self.refuses else 200, json={})


def ask_api(model: Model, **changes) -> AskApi:
    room = {"logical_cores": 8, "ram_available_gib": 16.0, "disk_free_gib": 50.0, "on_ac_power": True}
    host = read_host_capacity().model_copy(update={**room, **changes})
    provider = LocalProvider(Path("/synthetic"), transport=httpx.MockTransport(model.handle), threads=4)
    return AskApi(provider, lambda: host)


def test_e5_a_question_right_after_it_finds_the_same_settings_and_the_same_first_words():
    async def run():
        model = Model()
        model.loaded.set()
        ask = ask_api(model)
        assert ask.load_early() and ask.loading is not None
        await ask.loading
        await ask.provider.agenerate(inference_request(prompt=ContextCompiler().render("Why?", [])))
        early, question = model.sent
        # Another option or context size would load the model a second time.
        assert early["options"] == {**question["options"], "num_predict": 1}
        assert early["keep_alive"] == question["keep_alive"] == "5m" and early["stream"] is False
        assert early["prompt"] == ContextCompiler().render("", [])

    asyncio.run(run())


def test_e5_a_question_waits_for_the_loading_and_not_for_the_limit_of_the_queue():
    async def run():
        model = Model()
        ask = ask_api(model)
        assert ask.load_early()
        assert ask.governor.status()["active"] and not ask.load_early()  # Once is enough.
        # A place more than usual, because the loading itself takes one that a question would have.
        waiting = [asyncio.create_task(ask.governor.acquire(wait_seconds=0.05)) for _ in range(3)]
        await asyncio.sleep(0.2)
        assert not any(task.done() for task in waiting)
        with pytest.raises(InferenceUnavailable, match="^queue_capacity$"):
            await ask.governor.acquire()
        model.loaded.set()
        first = await waiting[0]
        assert ask.governor.active == first and not ask.load_early()
        for task in waiting[1:]:  # From here on, the usual limit counts again.
            with pytest.raises(InferenceUnavailable, match="^queued_deadline_exceeded$"):
                await task
        ask.governor.release(first)
        assert ask.governor.status() == {"active": False, "queued": 0, "admissions_stopped": False}

    asyncio.run(run())


def test_e5_it_does_not_begin_while_somebody_asks_waits_or_the_server_stops():
    async def run():
        governor = RuntimeGovernor()
        ticket = await governor.acquire()
        assert governor.begin_loading() is None
        waiting = asyncio.create_task(governor.acquire())
        await asyncio.sleep(0.05)
        governor.active = None  # The next one has not looked yet.
        assert governor.begin_loading() is None
        governor.active = ticket
        governor.release(ticket)
        governor.release(await waiting)
        governor.stop_admissions()
        assert governor.begin_loading() is None

    asyncio.run(run())


@pytest.mark.parametrize("obstacle", ["memory", "battery", "model"])
def test_e5_without_room_or_a_working_model_only_the_head_start_is_lost(obstacle):
    async def run():
        model = Model()
        model.loaded.set()
        model.refuses = obstacle == "model"
        changes = {"memory": {"ram_available_gib": 1.0}, "battery": {"on_ac_power": False}, "model": {}}[obstacle]
        ask = ask_api(model, **changes)
        assert ask.load_early() and ask.loading is not None
        await ask.loading
        assert len(model.sent) == (1 if obstacle == "model" else 0)  # The same check as for a question comes first.
        assert not ask.governor.status()["active"]
        assert (await ask.provider.agenerate(inference_request())).text == "READY"

    asyncio.run(run())


def test_e5_the_server_loads_at_its_start_and_stops_loading_at_its_end(configured):
    config, token, _settings, app, _calls = configured
    model = Model()
    ask = app.state.ask_api
    ask.provider.transport = httpx.MockTransport(model.handle)
    headers = {"Authorization": "Bearer " + token}
    stop, cancelled_in_time = app.state.local_model.stop, []

    def stop_model():
        cancelled_in_time.append(model.cancelled)
        stop()

    app.state.local_model.stop = stop_model
    with TestClient(app, base_url=config.origin) as client:
        deadline = time.monotonic() + 5
        while not model.sent and time.monotonic() < deadline:
            time.sleep(0.01)
        assert client.get("/v1/local/status", headers=headers).json()["admission"]["active"]  # Already answers.
    assert cancelled_in_time == [True] and [body["stream"] for body in model.sent] == [False]
    assert not ask.governor.status()["active"] and app.state.local_failure is None


def test_e5_the_route_has_the_checks_of_a_mutation(configured):
    config, token, _settings, app, _calls = configured
    model = Model()
    model.loaded.set()
    ask = app.state.ask_api
    ask.provider.transport = httpx.MockTransport(model.handle)
    with TestClient(app, base_url=config.origin) as client:
        cli, origin = {"Authorization": "Bearer " + token}, {"Origin": config.origin}
        while ask.governor.status()["active"]:
            time.sleep(0.01)
        begun = len(model.sent)
        assert client.post("/v1/ask/load", json={}).status_code == 401
        code = client.post("/v1/session/code", json={}, headers=cli).json()["code"]
        csrf = client.post("/v1/session/pair", json={"code": code}, headers=origin).json()["csrf_token"]
        assert client.post("/v1/ask/load", json={}, headers=origin).status_code == 403
        assert client.post("/v1/ask/load", json={}, headers={"X-Panestria-CSRF": csrf}).status_code == 403
        assert len(model.sent) == begun
        model.loaded.clear()
        browser = {**origin, "X-Panestria-CSRF": csrf}
        assert client.post("/v1/ask/load", json={}, headers=browser).json() == {"state": "LOADING"}
        assert client.post("/v1/ask/load", json={}, headers=browser).json() == {"state": "IN_USE"}
        model.loaded.set()
        question = {"request_id": str(uuid4()), "project_id": str(config.project_id), "question": "Say READY"}
        assert client.post("/v1/ask", json=question, headers=browser).json()["text"] == "READY"
    assert [body["stream"] for body in model.sent[begun:]] == [False, True]


def test_e5_the_terminal_ignores_a_head_start_that_fails():
    class Client:
        def load_model(self):
            return {}

    terminal = AskTerminal(Client())
    notice = terminal.view.notice
    terminal.start("load", terminal.client.load_model)
    deadline = time.monotonic() + 5
    while "load" in terminal.busy and time.monotonic() < deadline:
        terminal.drain()
        time.sleep(0.01)
    assert "load" not in terminal.busy and terminal.view.notice == notice
