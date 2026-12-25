"""E5: the model is loaded before the first question, and never at the cost of one."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from concurrent.futures import CancelledError
from pathlib import Path
from threading import Event
from uuid import uuid4

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient
from test_local_provider import request as inference_request
from test_local_provider import valid_frames
from test_local_server import configured as configured  # noqa: F401

from panestria.api.routes import ask as ask_routes
from panestria.api.routes.ask import AskApi
from panestria.cli.tui import AskTerminal
from panestria.cli.tui_client import LocalAskClient, TerminalUnavailable
from panestria.contracts.inference import InferenceUnavailable
from panestria.inference.local import LocalProvider
from panestria.inference.runtime import MODEL, MODEL_DIGEST
from panestria.memory.context import ContextCompiler
from panestria.resources.admission import RuntimeGovernor
from panestria.resources.hardware import ProbeUnavailable, read_host_capacity

pytestmark = pytest.mark.usefixtures("loads_early")


class Model:
    """Stands in for the model's container. Loading lasts until ``loaded`` is set."""

    def __init__(self) -> None:
        self.loaded = Event()
        self.sent: list[dict] = []
        self.cancelled = self.refuses = self.in_memory = False
        self.catalog = httpx.Response(200, json={"models": [{"name": MODEL, "digest": MODEL_DIGEST}]})

    async def handle(self, call: httpx.Request) -> httpx.Response:
        if call.url.path == "/api/tags":
            return self.catalog
        if call.url.path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": MODEL}] if self.in_memory else []})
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
        self.in_memory = not self.refuses
        return httpx.Response(500 if self.refuses else 200, json={})


def limited(run):
    """A mistake in the queue shows as a wait without end."""
    asyncio.run(asyncio.wait_for(run(), 15))


def ask_api(model: Model, **changes) -> AskApi:
    room = {"logical_cores": 8, "ram_available_gib": 16.0, "disk_free_gib": 50.0, "on_ac_power": True}
    host = read_host_capacity().model_copy(update={**room, **changes})
    provider = LocalProvider(Path("/synthetic"), transport=httpx.MockTransport(model.handle), threads=4)
    return AskApi(provider, lambda: host.model_copy(update=room_beside(model, host.ram_available_gib)))


def room_beside(model: Model, free: float) -> dict[str, float]:
    return {"ram_available_gib": free - (1.15 if model.in_memory else 0)}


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
        # The model still knows this question. Reading only the rules would make the next one about it slower.
        assert ask.load_early()
        await ask.loading
        renewed = model.sent[-1]
        assert "prompt" not in renewed and renewed == {k: v for k, v in early.items() if k != "prompt"}

    limited(run)


def test_e5_a_question_waits_for_the_loading_and_not_for_the_limit_of_the_queue():
    async def run():
        model = Model()
        ask = ask_api(model)
        assert ask.load_early()
        assert ask.governor.status()["active"] and not ask.load_early()  # Once is enough.
        # A place more than usual, because the loading itself takes one that a question would have.
        waiting = [asyncio.create_task(ask.governor.acquire(wait_seconds=0.5)) for _ in range(3)]
        await asyncio.sleep(0.8)
        assert not any(task.done() for task in waiting)
        with pytest.raises(InferenceUnavailable, match="^queue_capacity$"):
            await ask.governor.acquire()
        model.loaded.set()
        first, began = await waiting[0], time.monotonic()
        assert ask.governor.active == first and not ask.load_early()
        for task in waiting[1:]:  # From here on, the usual limit counts again.
            with pytest.raises(InferenceUnavailable, match="^queued_deadline_exceeded$"):
                await task
        assert time.monotonic() - began > 0.3  # And all of it, however long the loading took.
        ask.governor.release(first)
        assert ask.governor.status() == {"active": False, "queued": 0, "admissions_stopped": False}

    limited(run)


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

    limited(run)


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

    limited(run)


@pytest.mark.parametrize(("free_gib", "loads"), [(5.9, False), (6.1, True)])
def test_e5_the_loaded_model_leaves_enough_memory_for_the_question(free_gib, loads):
    """A question needs 4.5 GiB, also if the model is loaded already."""

    async def run():
        model = Model()
        model.loaded.set()
        ask = ask_api(model, ram_available_gib=free_gib)
        room = ask.probe()
        assert ask.load_early()
        await ask.loading
        assert model.in_memory == loads
        await ask.require_capacity(0)
        if loads:  # The loaded model has taken its share already, so it can stay longer.
            assert ask.load_early()
            await ask.loading
            assert len(model.sent) == 2
            ask.probe = lambda: room.model_copy(update={"ram_available_gib": 4.4})  # Something else needs it now.
            assert ask.load_early()
            await ask.loading
            assert len(model.sent) == 2

    limited(run)


def test_e5_no_deadline_is_missed_while_the_model_loads(configured, monkeypatch):
    """Asking whether the client is still there can swallow a cancellation. Here it always does."""
    config, token, _settings, app, _calls = configured
    model = Model()
    app.state.ask_api.provider.transport = httpx.MockTransport(model.handle)

    async def swallows(_request):
        try:
            await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            pass
        return False

    question = {"project_id": str(config.project_id), "question": "Say READY", "deadline_seconds": 0.3}
    with TestClient(app, base_url=config.origin) as client:
        deadline = time.monotonic() + 5
        while not model.sent and time.monotonic() < deadline:
            time.sleep(0.01)
        monkeypatch.setattr("starlette.requests.Request.is_disconnected", swallows)
        threading.Timer(3, model.loaded.set).start()
        for _ in range(3):
            began = time.monotonic()
            reply = client.post(
                "/v1/ask", json={**question, "request_id": str(uuid4())}, headers={"Authorization": "Bearer " + token}
            )
            assert (reply.status_code, reply.json()["code"]) == (503, "queued_deadline_exceeded")
            assert time.monotonic() - began < 0.9


def _broken_catalog(model, _ask, _patch):
    model.catalog = httpx.Response(200, content="no JSON")


def _another_model(model, _ask, _patch):
    model.catalog = httpx.Response(200, json={"models": [{"name": MODEL, "digest": "0" * 64}]})


def _unreadable_hardware(_model, ask, _patch):
    def fails():
        raise ProbeUnavailable()

    ask.probe = fails


def _unexpected_error(_model, ask, _patch):
    ask.probe = lambda: 1 / 0


def _a_probe_that_hangs(_model, ask, patch):
    patch.setattr(ask_routes, "_LOAD_SECONDS", 0.2)
    ask.probe = lambda: time.sleep(1)


def _a_model_that_hangs(model, _ask, patch):
    patch.setattr(ask_routes, "_LOAD_SECONDS", 0.2)
    model.loaded.clear()


@pytest.mark.parametrize(
    "problem",
    [
        _broken_catalog,
        _another_model,
        _unreadable_hardware,
        _unexpected_error,
        _a_probe_that_hangs,
        _a_model_that_hangs,
    ],
)
def test_e5_whatever_happens_the_next_question_gets_its_turn(problem, monkeypatch):
    async def run():
        model = Model()
        model.loaded.set()
        ask = ask_api(model)
        problem(model, ask, monkeypatch)
        began = time.monotonic()
        assert ask.load_early()
        await ask.governor.acquire()
        assert time.monotonic() - began < 0.6 and ask.loading.exception() is None
        assert len(model.sent) == (1 if problem is _a_model_that_hangs else 0)

    limited(run)


def test_e5_the_early_rules_include_the_charter_if_questions_do():
    async def run():
        model = Model()
        model.loaded.set()
        ask = ask_api(model)
        ask.include_charter = True
        assert ask.load_early()
        await ask.loading
        assert model.sent[0]["prompt"] == ContextCompiler(include_charter=True).render("", [])
        assert model.sent[0]["prompt"] != ContextCompiler().render("", [])

    limited(run)


@pytest.mark.parametrize("ends", ["its deadline", "the client leaves"])
def test_e5_a_question_that_waits_for_the_loading_ends_when_it_should(configured, monkeypatch, ends):
    config, token, _settings, app, _calls = configured
    model = Model()
    app.state.ask_api.provider.transport = httpx.MockTransport(model.handle)
    question = {"request_id": str(uuid4()), "project_id": str(config.project_id), "question": "Say READY"}
    headers = {"Authorization": "Bearer " + token}
    with TestClient(app, base_url=config.origin) as client:
        deadline = time.monotonic() + 5
        while not model.sent and time.monotonic() < deadline:
            time.sleep(0.01)
        began = time.monotonic()
        if ends == "its deadline":
            reply = client.post("/v1/ask", json={**question, "deadline_seconds": 0.5}, headers=headers)
            assert (reply.status_code, reply.json()["code"]) == (503, "queued_deadline_exceeded")
        else:

            async def gone(_request):
                return time.monotonic() - began > 0.5

            monkeypatch.setattr("starlette.requests.Request.is_disconnected", gone)
            with pytest.raises(CancelledError):
                client.post("/v1/ask", json=question, headers=headers)
        assert 0.4 < time.monotonic() - began < 3 and not model.loaded.is_set()
        assert app.state.ask_api.governor.status()["queued"] == 0
        receipt = client.get(f"/v1/ask/{question['request_id']}", headers=headers).json()
    assert receipt["state"] == ("UNAVAILABLE" if ends == "its deadline" else "CANCELLED")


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


def test_e5_the_terminal_ignores_a_head_start_that_fails(monkeypatch):
    def refused(*_):
        raise TerminalUnavailable("local_server_unavailable", clear=True)

    client = LocalAskClient.__new__(LocalAskClient)
    monkeypatch.setattr(client, "_request", refused)
    terminal = AskTerminal(client)
    notice = terminal.view.notice
    terminal.start("load", terminal.client.load_model)
    deadline = time.monotonic() + 5
    while "load" in terminal.busy and time.monotonic() < deadline:
        terminal.drain()
        time.sleep(0.01)
    assert "load" not in terminal.busy and terminal.view.notice == notice
