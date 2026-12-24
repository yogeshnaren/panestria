"""E7: planning and research use the running app's model: in its queue, after its checks, and only once allowed."""

from __future__ import annotations

import asyncio
import json
import shutil
import socket
import tempfile
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from uuid import uuid4

import httpx2 as httpx
import pytest

from model_manifest_support import model_manifest
from panestria.contracts.inference import InferenceRequest, InferenceUnavailable
from panestria.inference import runtime_bridge, shared
from panestria.inference.runtime import MODEL, MODEL_DIGEST
from panestria.inference.shared import SOCKET, ModelShare, generate_shared
from panestria.resources.admission import RuntimeGovernor
from panestria.resources.primary import PrimaryLease


def request(**changes) -> InferenceRequest:
    body = {
        "owner_id": str(uuid4()),
        "project_id": str(uuid4()),
        "request_id": str(uuid4()),
        "model_ref": MODEL,
        "prompt": 'Return JSON {"answer":"…"}\nOne more line.',
        "label": "PUBLIC",
        "trace_id": uuid4().hex,
        "deadline_seconds": 20.0,
    }
    return InferenceRequest.model_validate({**body, **changes})


class App:
    """The app's side with a stand-in for the model's container, which answers when it is told to."""

    def __init__(self, directory: Path) -> None:
        self.runtime = SimpleNamespace(
            socket_path=directory / "model.sock",
            threads=6,
            primary=PrimaryLease(directory),
            described=0,
            describe_manifest=self.describe,
        )
        self.governor = RuntimeGovernor()
        self.refusal: str | None = None
        self.sent: list[dict] = []
        self.answer_now, self.stopped = asyncio.Event(), asyncio.Event()
        self.answer_now.set()
        self.share = ModelShare(self.runtime, self.governor, self.require_capacity)
        self.share._plain.transport = httpx.MockTransport(self.handle)

    def describe(self, *, json_output: bool):
        assert json_output
        self.runtime.described += 1
        return model_manifest().with_threads(6).for_json_output()

    async def require_capacity(self) -> None:
        if self.refusal:
            raise InferenceUnavailable(self.refusal)

    async def handle(self, call: httpx.Request) -> httpx.Response:
        if call.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": MODEL, "digest": MODEL_DIGEST}]})
        self.sent.append(json.loads(call.content))
        try:
            await self.answer_now.wait()
        except asyncio.CancelledError:
            self.stopped.set()
            raise
        frames = [
            {"model": MODEL, "response": '{"answer":"ja"}', "done": False},
            {"model": MODEL, "response": "", "done": True, "done_reason": "stop"}
            | {"prompt_eval_count": 12, "eval_count": 5},
        ]
        return httpx.Response(200, content="\n".join(json.dumps(frame) for frame in frames))

    async def until(self, condition) -> None:
        async with asyncio.timeout(5):
            while not condition():
                await asyncio.sleep(0.01)


@pytest.fixture
def directory(monkeypatch):
    path = Path(tempfile.mkdtemp(prefix="pns-share-", dir="/tmp"))  # The name of a socket has to be short.
    monkeypatch.setattr(shared, "state_directory", lambda: path)
    yield path
    shutil.rmtree(path)


def nothing() -> None:
    pass


def ask(sent=None, before=nothing):
    return asyncio.create_task(asyncio.to_thread(generate_shared, sent or request(), before))


def with_app(directory, check):
    async def run():
        app = App(directory)
        app.runtime.primary.acquire()
        try:
            async with app.share.open():
                await check(app)
                assert not app.governor.status()["active"]
        finally:
            app.runtime.primary.release()

    asyncio.run(run())
    assert not (directory / SOCKET).exists()


def test_e7_the_running_app_answers_in_json_mode(directory):
    async def check(app):
        assert (directory / SOCKET).stat().st_mode & 0o777 == 0o600
        order = []
        sent = request(prompt="ä" * 400 + "\n\n")
        result = await ask(sent, lambda: order.append(len(app.sent)))
        assert result.text == '{"answer":"ja"}' and result.model_ref == MODEL
        assert (result.usage.input_tokens, result.usage.output_tokens, result.finish_reason) == (12, 5, "stop")
        assert order == [0]  # The program checked its permission before the model got anything.
        assert app.sent[0]["prompt"] == sent.prompt and app.sent[0]["format"] == "json"
        assert app.sent[0]["options"]["num_thread"] == 6
        assert app.runtime.described == 0

    with_app(directory, check)


def test_e7_it_waits_for_its_turn_in_the_same_queue_as_an_ask(directory):
    async def check(app):
        ticket = await app.governor.acquire()
        started = []
        program = ask(before=lambda: started.append(True))
        await app.until(lambda: app.governor.status()["queued"] == 1)
        await asyncio.sleep(0.1)
        assert not started and not app.sent
        app.governor.release(ticket)
        assert (await program).text and started

    with_app(directory, check)


def test_e7_a_program_that_may_no_longer_ask_sends_the_model_nothing(directory):
    async def check(app):
        class Revoked(ValueError):
            pass

        def refused():
            raise Revoked

        with pytest.raises(Revoked):
            await ask(before=refused)
        await app.until(lambda: not app.governor.status()["active"])
        assert not app.sent
        assert (await ask()).text  # The next one gets its turn.

    with_app(directory, check)


def test_e7_an_answer_that_nobody_waits_for_is_stopped(directory):
    async def check(app):
        app.answer_now.clear()
        reader, writer = await asyncio.open_unix_connection(directory / SOCKET)
        writer.write(request().model_dump_json().encode() + b"\n")
        assert json.loads(await reader.readline()) == {"ready": True}
        writer.write(b'{"go": true}\n')
        await app.until(lambda: app.sent)
        writer.close()
        async with asyncio.timeout(5):
            await app.stopped.wait()
        await app.until(lambda: not app.governor.status()["active"])

    with_app(directory, check)


def test_e7_the_end_of_the_app_ends_a_running_request(directory):
    async def run():
        app = App(directory)
        app.runtime.primary.acquire()
        app.answer_now.clear()
        async with app.share.open():
            program = ask()
            await app.until(lambda: app.sent)
        assert app.stopped.is_set() and not app.governor.status()["active"]
        with pytest.raises(InferenceUnavailable, match="model_timeout_or_response_unknown"):
            await program
        app.runtime.primary.release()

    asyncio.run(run())
    assert generate_shared(request(), nothing) is None  # Now a program starts its own model.


@pytest.mark.parametrize("left", [False, True])
def test_e7_without_a_running_app_a_program_uses_its_own_model(directory, left):
    if left:  # A killed app leaves its socket behind.
        with socket.socket(socket.AF_UNIX) as old:
            old.bind(str(directory / SOCKET))
    assert generate_shared(request(), pytest.fail) is None

    async def check(app):
        assert (await ask()).text

    with_app(directory, check)


def test_e7_only_the_holder_of_the_lock_listens(directory):
    async def run():
        first, second = App(directory), App(directory)
        first.runtime.primary.acquire()
        async with first.share.open():
            async with second.share.open():
                assert (await ask()).text
            assert (await ask()).text and len(first.sent) == 2 and not second.sent
        first.runtime.primary.release()

    asyncio.run(run())


def test_e7_the_apps_refusals_reach_the_program(directory):
    async def check(app):
        app.refusal = "foreground_ram_pressure"
        with pytest.raises(InferenceUnavailable, match="^foreground_ram_pressure$"):
            await ask(before=pytest.fail)
        app.refusal = None
        app.governor.max_queue = 0
        ticket = await app.governor.acquire()
        with pytest.raises(InferenceUnavailable, match="^queue_capacity$"):
            await ask(before=pytest.fail)
        app.governor.release(ticket)
        app.governor.stop_admissions()
        with pytest.raises(InferenceUnavailable, match="^admissions_stopped$"):
            await ask(before=pytest.fail)
        assert not app.sent

    with_app(directory, check)


def test_e7_a_pinned_model_has_to_be_the_running_one(directory, monkeypatch):
    async def check(app):
        create = shared.LocalProvider
        monkeypatch.setattr(
            shared, "LocalProvider", lambda *a, **k: create(*a, **k, transport=httpx.MockTransport(app.handle))
        )
        digest = app.describe(json_output=True).sha256()
        app.runtime.described = 0
        for _ in range(2):
            result = await ask(request(model_manifest_sha256=digest))
            assert result.model_manifest_sha256 == digest
        assert app.runtime.described == 1
        with pytest.raises(InferenceUnavailable, match="^model_manifest_mismatch$"):
            await ask(request(model_manifest_sha256="ab" * 32))
        assert (await ask()).model_manifest_sha256 is None and len(app.sent) == 3

    with_app(directory, check)


@pytest.mark.parametrize("line", [b"", b"no json\n", b"{}\n", b"[" * 200_000 + b"\n"])
def test_e7_a_message_that_is_no_request_is_refused(directory, line):
    async def check(app):
        reader, writer = await asyncio.open_unix_connection(directory / SOCKET)
        writer.write(line)
        writer.write_eof()
        assert json.loads(await reader.readline()) == {"unavailable": "shared_model_request_invalid"}
        writer.close()
        assert (await ask()).text

    with_app(directory, check)


def test_e7_only_programs_of_the_same_user_get_an_answer(directory, monkeypatch):
    async def check(app):
        with monkeypatch.context() as other:
            other.setattr(shared, "_same_user", lambda _connection: False)
            with pytest.raises(InferenceUnavailable, match="^shared_model_not_private$"):
                await ask(before=pytest.fail)
            _reader, writer = await asyncio.open_unix_connection(directory / SOCKET)
            assert await _reader.read() == b""
            writer.close()
        assert not app.sent and (await ask()).text

    with_app(directory, check)
    (directory / SOCKET).write_text("not a socket")
    with pytest.raises(InferenceUnavailable, match="^shared_model_not_private$"):
        generate_shared(request(), nothing)
    (directory / SOCKET).unlink()


@pytest.mark.parametrize(
    "reply",
    [
        b"",
        b"[]\n",
        b'{"ready": false}\n',
        b'{"unavailable": "<b>"}\n',
        b'{"ready": true}\n{"result": {"text": 5}}\n',
        b'{"ready": true}\n{"other": 1}\n',
    ],
)
def test_e7_a_program_never_takes_a_broken_reply_for_an_answer(directory, reply):
    async def serve(_reader, writer):
        writer.write(reply)
        await writer.drain()
        writer.close()

    async def run():
        async with await asyncio.start_unix_server(serve, directory / SOCKET):
            with pytest.raises(InferenceUnavailable, match="^model_timeout_or_response_unknown$"):
                await ask()

    asyncio.run(run())


def test_e7_the_model_stops_reading_as_soon_as_its_client_leaves(directory, monkeypatch):
    """Without this, the next request would find the model busy until the first word of the lost answer."""
    connect = runtime_bridge.http.client.HTTPConnection
    options = {"num_thread": runtime_bridge._THREADS}
    body = json.dumps({"model": MODEL, "prompt": "x", "options": options}).encode()
    head = b"POST /api/generate HTTP/1.1\r\nHost: model\r\nContent-Length: %d\r\n\r\n" % len(body)
    path = str(directory / "bridge.sock")
    with socket.create_server(("127.0.0.1", 0)) as model, runtime_bridge.Server(path, runtime_bridge.Handler) as server:
        model.settimeout(5)
        port = model.getsockname()[1]
        monkeypatch.setattr(
            runtime_bridge.http.client, "HTTPConnection", lambda *_, **k: connect("127.0.0.1", port, **k)
        )
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            for leaves in (True, False):
                with socket.socket(socket.AF_UNIX) as client:
                    client.settimeout(5)
                    client.connect(path)
                    client.sendall(head + body)
                    upstream, _ = model.accept()
                    with upstream:
                        upstream.settimeout(5)
                        sent = b""
                        while not sent.endswith(body):
                            sent += upstream.recv(65536)
                        if leaves:
                            client.close()
                            assert upstream.recv(1) == b""  # The bridge hung up.
                        else:
                            upstream.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
                            reply = b""
                            while part := client.recv(65536):
                                reply += part
                            assert reply.startswith(b"HTTP/1.1 200") and reply.endswith(b"{}")
        finally:
            server.shutdown()
            thread.join()
