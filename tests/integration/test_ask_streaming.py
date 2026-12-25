"""An answer appears while the model writes it: real server, HTTP and PostgreSQL, with a model that a test directs."""

from __future__ import annotations

import asyncio
import http.client
import json
import re
import select
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import psycopg
import pytest
import uvicorn
from fastapi import Request, Response
from fastapi.responses import JSONResponse
from test_owner_serve import Owner, _pair, running
from test_owner_serve import owner_setup as owner_setup  # noqa: F401

import slow_model_support
from panestria.api import failure_log
from panestria.api.answer_stream import AnswerStream, LiveText, wants_events
from panestria.api.routes import ask as ask_routes
from slow_model_support import SlowModel, until

EVENTS = {"Accept": "text/event-stream"}


@dataclass
class Asked:
    """One question on a connection of its own."""

    id: str
    connection: http.client.HTTPConnection

    def reply(self) -> http.client.HTTPResponse:
        self.response = self.connection.getresponse()
        return self.response

    def event(self) -> tuple[str, dict[str, Any]]:
        name, data, end = (self.response.readline().decode() for _ in range(3))
        assert name.startswith("event: ") and data.startswith("data: ") and end == "\n", (name, data, end)
        return name[7:-1], json.loads(data[6:])

    def rest(self) -> tuple[str, str, dict[str, Any]]:
        """The text that still comes, and how the stream ends."""
        text = ""
        while True:
            name, body = self.event()
            if name != "text":
                assert self.response.read() == b"", "nothing may follow the end"
                return text, name, body
            text += body["text"]


@dataclass
class Page:
    """The owner app, a paired browser and the command line."""

    owner: Owner
    server: uvicorn.Server
    model: SlowModel

    def __post_init__(self) -> None:
        self.origin = self.owner.config.origin
        self.bearer = {"Authorization": "Bearer " + self.owner.token}

    @property
    def ask_api(self) -> ask_routes.AskApi:
        found = self.server.config.app.state.ask_api
        assert isinstance(found, ask_routes.AskApi)
        return found

    def pair(self) -> dict[str, str]:
        session = _pair(self.owner, "ask")
        cookie = re.search(r"panestria_owner_ask_\w+=[^;\"]+", session["cookie"])  # The other one there is removed.
        assert cookie is not None
        return {"Cookie": cookie[0], "X-Panestria-CSRF": session["csrf_token"], "Origin": self.origin}

    def connect(self) -> http.client.HTTPConnection:
        return http.client.HTTPConnection("127.0.0.1", self.owner.config.bind_port, timeout=15)

    def body(self, **changes: Any) -> dict[str, Any]:
        project = str(self.owner.config.project_id)
        return {"request_id": str(uuid4()), "project_id": project, "question": "Say READY", **changes}

    def ask(self, headers: dict[str, str] | None = None, **changes: Any) -> Asked:
        body, asked = self.body(**changes), self.connect()
        sent = {"Content-Type": "application/json", **EVENTS, **(self.bearer if headers is None else headers)}
        asked.request("POST", "/v1/ask", json.dumps(body), sent)
        return Asked(body["request_id"], asked)

    def request(self, method: str, path: str, headers: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
        connection = self.connect()
        try:
            body = "{}" if method == "POST" else None
            connection.request(method, path, body, {"Content-Type": "application/json", **(headers or self.bearer)})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def receipt(self, asked: Asked) -> dict[str, Any]:
        return self.request("GET", f"/v1/ask/{asked.id}")[1]

    def nothing_is_left(self) -> bool:
        """No task of a question, no place in the queue and no open transaction."""
        status = self.ask_api.governor.status()
        tasks = asyncio.all_tasks(self.model.loop) if self.model.loop and self.model.loop.is_running() else set()
        ours = ("_execute_ask", "agenerate", "stream_response", "run_asgi")
        left = [task for task in tasks if any(name in task.get_coro().__qualname__ for name in ours)]
        with psycopg.connect(self.owner.task["dsn"]) as db:
            busy = db.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE state LIKE 'idle in transaction%'"
                " AND datname=current_database()"
            ).fetchone()
        return not (status["active"] or status["queued"] or self.ask_api.active or left) and busy == (0,)

    @contextmanager
    def without_database(self, *, sessions: bool = False) -> Iterator[None]:
        """Nobody answers where the server looks for its database."""
        state = self.server.config.app.state
        holder = state.browser_scopes["ask"] if sessions else state.goal_api
        url = holder.database_url
        object.__setattr__(holder, "database_url", "postgresql://nobody@127.0.0.1:1/nothing")
        try:
            yield
        finally:
            object.__setattr__(holder, "database_url", url)


@pytest.fixture
def page(owner_setup: Owner, monkeypatch: pytest.MonkeyPatch) -> Iterator[Page]:  # noqa: F811
    model = SlowModel()
    with running(owner_setup, monkeypatch) as server:
        found = Page(owner_setup, server, model)
        found.ask_api.provider.transport = model.transport
        yield found
        if not server.should_exit:
            until(found.nothing_is_left)


def test_the_first_text_comes_at_once_and_the_rest_in_few_parts(page: Page) -> None:
    asked = page.ask()
    until(lambda: page.model.asked)
    page.model.write("The ")
    response = asked.reply()
    assert response.status == 200 and response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-store" and response.headers["x-accel-buffering"] == "no"
    assert "content-encoding" not in response.headers and "content-length" not in response.headers
    assert asked.event() == ("text", {"text": "The "})
    assert page.receipt(asked)["state"] == "RUNNING"  # The model still writes.

    pieces, began = [f"word{number} " for number in range(60)], time.monotonic()
    for piece in pieces:
        page.model.write(piece)
        time.sleep(0.01)
    parts: list[str] = []
    while "word50" not in "".join(parts):
        name, body = asked.event()
        assert name == "text"
        parts.append(body["text"])
    assert 2 <= len(parts) <= 2 + (time.monotonic() - began) / 0.1  # A part about every 0.1 s, however slow this is.
    page.model.finish("length")
    text, end, answer = asked.rest()
    assert end == "answer" and answer["text"] == "The " + "".join(pieces)
    assert answer["text"].startswith("The " + "".join(parts) + text)
    receipt = page.receipt(asked)
    assert answer == {**receipt, "text": answer["text"]} and receipt["state"] == "COMPLETED"
    assert receipt["usage"]["finish_reason"] == "length"
    assert page.model.finished == 1 and page.model.stopped == 0


@pytest.mark.parametrize("accept", [None, "*/*", "application/json", "text/event-stream-of-another-kind"])
def test_without_the_header_the_reply_has_the_same_bytes_as_ever(page: Page, accept: str | None) -> None:
    page.model.write("Zwölf ", "Bücher\n", "🎉")
    page.model.finish()
    body = page.body()
    content = json.dumps(body)
    head = [
        "POST /v1/ask HTTP/1.1",
        f"Host: 127.0.0.1:{page.owner.config.bind_port}",
        *(f"{name}: {value}" for name, value in page.bearer.items()),
        *([f"Accept: {accept}"] if accept else []),
        "Content-Type: application/json",
        f"Content-Length: {len(content)}",
        "Connection: close",
    ]
    with socket.create_connection(("127.0.0.1", page.owner.config.bind_port), timeout=10) as raw:
        raw.sendall(("\r\n".join(head) + "\r\n\r\n" + content).encode())
        reply = b"".join(iter(lambda: raw.recv(65536), b""))
    head_bytes, _, sent = reply.partition(b"\r\n\r\n")
    receipt = page.request("GET", f"/v1/ask/{body['request_id']}")[1]
    expected = {**receipt, "text": "Zwölf Bücher\n🎉"}
    assert sent == json.dumps(expected, ensure_ascii=False, separators=(",", ":")).encode()
    status, *lines = head_bytes.decode().split("\r\n")
    headers = [line.partition(": ")[0].lower() for line in lines]
    assert status == "HTTP/1.1 200 OK"
    assert "content-type: application/json" in lines and f"content-length: {len(sent)}" in lines
    assert headers == [
        *("date", "content-length", "content-type", "cache-control", "x-content-type-options", "referrer-policy"),
        *("cross-origin-resource-policy", "x-frame-options", "content-security-policy", "connection"),
    ]


def test_a_question_that_ends_before_any_text_gets_its_ordinary_reply(page: Page) -> None:
    def ordinary(asked: Asked) -> tuple[int, dict[str, Any]]:
        response = asked.reply()
        assert response.headers["content-type"] == "application/json" and response.headers["content-length"]
        return response.status, json.loads(response.read())

    assert ordinary(page.ask({"Authorization": "Bearer wrong"}))[0] == 401
    assert ordinary(page.ask(approved=True))[1]["code"] == "invalid_ask"
    assert ordinary(page.ask(project_id=str(uuid4())))[0] == 404
    page.model.crash()
    asked = page.ask()
    status, body = ordinary(asked)
    assert (status, body["code"]) == (503, "model_timeout_or_response_unknown")
    assert page.receipt(asked)["state"] == "UNAVAILABLE"
    page.model.write("Everything", " at once")
    page.model.finish()
    asked = page.ask()
    if (response := asked.reply()).headers["content-type"] == "application/json":
        answer = json.loads(response.read())
    else:  # The model's last word came a moment later.
        _, _, answer = asked.rest()
    assert answer["text"] == "Everything at once"
    status, replayed = ordinary(page.ask(request_id=asked.id))
    assert status == 200 and replayed["replayed_receipt"] and "text" not in replayed
    status, conflict = ordinary(page.ask(request_id=asked.id, question="Another"))
    assert (status, conflict["code"]) == (409, "idempotency_conflict")


def begin(page: Page, text: str = "Some text", **options: Any) -> Asked:
    """A question whose first text the client has. The model is still writing."""
    asked = page.ask(**options)
    page.model.write(text)
    assert asked.reply().headers["content-type"].startswith("text/event-stream")
    assert asked.event() == ("text", {"text": text})
    return asked


def test_if_the_client_leaves_the_model_stops_and_the_question_is_cancelled(page: Page) -> None:
    asked = begin(page)
    asked.response.close()
    asked.connection.close()
    until(lambda: page.model.stopped == 1)
    until(lambda: page.receipt(asked)["state"] == "CANCELLED")
    assert page.receipt(asked)["code"] == "request_cancelled"


def test_a_cancellation_from_somewhere_else_ends_the_stream(page: Page) -> None:
    asked = begin(page)
    assert page.request("POST", f"/v1/ask/{asked.id}/cancel")[1]["state"] == "CANCELLED"
    text, end, body = asked.rest()
    assert (text, end, body["code"]) == ("", "error", "ask_cancelled")
    assert set(body) == {"code", "correlation_id", "message", "retryable"}
    assert page.model.stopped == 1 and page.receipt(asked)["code"] == "owner_cancelled"


@pytest.mark.parametrize("ends", ["at its deadline", "with the model"])
def test_a_question_that_fails_in_the_middle_says_so(page: Page, ends: str) -> None:
    asked = begin(page, deadline_seconds=2.0 if ends == "at its deadline" else 30.0)
    if ends == "with the model":
        page.model.crash()
    _, end, body = asked.rest()
    assert (end, body["code"]) == ("error", "model_timeout_or_response_unknown")
    receipt = page.receipt(asked)
    assert (receipt["state"], receipt["code"]) == ("UNAVAILABLE", "model_timeout_or_response_unknown")


def test_a_fault_in_the_middle_says_so_and_leaves_its_line_in_the_log(
    page: Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    lines: list[str] = []

    def broken(*_: object, **__: object) -> None:
        raise RuntimeError("the text of the question")

    monkeypatch.setattr(failure_log, "_to_stderr", lines.append)
    asked = begin(page)
    monkeypatch.setattr(ask_routes.AskService, "finish", broken)
    page.model.finish()
    _, end, body = asked.rest()
    assert (end, body["code"]) == ("error", "internal_error")
    until(lambda: bool(lines))
    line = json.loads(lines[0])
    assert (line["correlation_id"], line["route"]) == (body["correlation_id"], "/v1/ask")
    assert line["error"] == "builtins.RuntimeError" and "the text of the question" not in lines[0]
    receipt = page.receipt(asked)
    assert (receipt["state"], receipt["code"]) == ("UNAVAILABLE", "internal_error")
    assert len(lines) == 1


@pytest.mark.parametrize("first", ["the fault", "the client"])
def test_a_fault_leaves_its_line_in_the_log_also_if_the_client_has_gone(
    page: Page, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    lines: list[str] = []
    monkeypatch.setattr(failure_log, "_to_stderr", lines.append)
    stop, closing, gone = ask_routes.AskService.stop, threading.Event(), threading.Event()

    def slow(*args: Any, **values: Any) -> Any:
        closing.set()
        assert gone.wait(10)
        time.sleep(0.3)  # Time for the server to notice it.
        return stop(*args, **values)

    def broken(*_: object, **__: object) -> None:
        raise TypeError("the text of the question")

    asked = begin(page)
    monkeypatch.setattr(ask_routes.AskService, "stop", slow if first == "the fault" else broken)
    if first == "the fault":
        page.model._frames.put(RuntimeError("the text of the question"))
        assert closing.wait(10)
    asked.response.close()
    asked.connection.close()
    gone.set()
    until(lambda: bool(lines))
    assert json.loads(lines[0])["error"] == ("builtins.RuntimeError" if first == "the fault" else "builtins.TypeError")
    assert len(lines) == 1 and "the text of the question" not in lines[0]
    if first == "the fault":
        assert page.receipt(asked)["code"] == "internal_error"


@pytest.mark.parametrize("model", ["finishes", "crashes"])
def test_a_database_that_is_gone_at_the_end_leaves_the_text_unconfirmed(page: Page, model: str) -> None:
    asked = begin(page)
    with page.without_database():
        if model == "finishes":
            page.model.finish()
        else:
            page.model.crash()
        _, end, body = asked.rest()
        assert (end, body["code"]) == ("error", "database_or_resource_unavailable")
    assert page.receipt(asked)["state"] == "RUNNING"  # As it always was: nobody knows, until the deadline has passed.


def test_text_waits_while_nobody_can_check_the_session(page: Page) -> None:
    asked = begin(page, headers=page.pair())
    with page.without_database(sessions=True):
        page.model.write(" and more")
        assert select.select([asked.connection.sock], [], [], 0.5)[0] == []
    page.model.write(" of it")
    until(lambda: page.model._frames.empty())
    page.model.finish()
    _, end, answer = asked.rest()
    assert (end, answer["text"]) == ("answer", "Some text and more of it")


def test_after_a_logout_nothing_more_is_sent_and_the_model_stops(page: Page) -> None:
    session = page.pair()
    asked = begin(page, headers=session)
    assert page.request("POST", "/v1/session/ask/logout", session)[0] == 200
    page.model.write(" that nobody may see")
    assert asked.rest()[:2] == ("", "error")
    until(lambda: page.model.stopped == 1)
    assert (page.receipt(asked)["state"], page.receipt(asked)["code"]) == ("UNAVAILABLE", "unauthorized")

    # Nor is a first text sent that comes after the logout.
    session = page.pair()
    asked = page.ask(session)
    until(lambda: len(page.model.asked) == 2)
    assert page.request("POST", "/v1/session/ask/logout", session)[0] == 200
    page.model.write("Nobody may see this either")
    response = asked.reply()
    assert (response.status, json.loads(response.read())["code"]) == (401, "unauthorized")
    until(lambda: page.model.stopped == 2)


def test_a_server_that_stops_ends_the_question_and_the_stream_without_an_answer(page: Page) -> None:
    page.server.config.timeout_graceful_shutdown = 1
    asked = begin(page)
    page.server.should_exit = True
    with pytest.raises((http.client.IncompleteRead, ConnectionError)):
        asked.response.read()
    until(lambda: page.model.stopped == 1)
    with psycopg.connect(page.owner.task["dsn"]) as db:
        until(lambda: db.execute("SELECT state FROM panestria.ask_request WHERE id=%s", (asked.id,)).fetchone()[0])
        until(
            lambda: (
                db.execute("SELECT state FROM panestria.ask_request WHERE id=%s", (asked.id,)).fetchone()
                == ("CANCELLED",)
            )
        )


def test_two_questions_at_the_same_time_get_their_own_answers(page: Page) -> None:
    first, second = begin(page, "First"), page.ask()
    time.sleep(0.2)
    assert len(page.model.asked) == 1  # The second one waits for its turn.
    page.model.finish()
    assert first.rest()[2]["text"] == "First"
    until(lambda: len(page.model.asked) == 2)
    page.model.write("Second")
    second.reply()
    assert second.event() == ("text", {"text": "Second"})
    page.model.finish()
    assert second.rest()[2]["text"] == "Second"


def test_a_client_that_reads_slowly_holds_nobody_up_and_misses_nothing(page: Page) -> None:
    body = json.dumps(page.body())
    slow = socket.socket()
    slow.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    slow.settimeout(20)
    slow.connect(("127.0.0.1", page.owner.config.bind_port))
    port, token = page.owner.config.bind_port, page.owner.token
    slow.sendall(
        f"POST /v1/ask HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nAuthorization: Bearer {token}\r\nConnection: close\r\n"
        f"Accept: text/event-stream\r\nContent-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n\r\n{body}".encode()
    )
    pieces = [f"{number:>7}" * 1000 for number in range(100)]  # 700 kB, more than all the buffers on the way.
    page.model.write(*pieces[:50])
    until(lambda: page.model._frames.empty())
    time.sleep(0.5)
    page.model.write(*pieces[50:])
    page.model.finish()
    until(lambda: page.model.finished == 1)
    until(lambda: not page.ask_api.governor.status()["active"])
    # Somebody else gets an answer meanwhile.
    other = begin(page, "Other")
    page.model.finish()
    assert other.rest()[1] == "answer"
    reply = b"".join(iter(lambda: slow.recv(65536), b""))
    slow.close()
    assert reply.endswith(b"0\r\n\r\n") and reply.count(b"event: answer") == 1
    assert json.dumps("".join(pieces)).encode() in b"".join(chunks(reply.partition(b"\r\n\r\n")[2]))


def chunks(body: bytes) -> Iterator[bytes]:
    """The content of HTTP's chunked transfer coding."""
    while body:
        size, _, body = body.partition(b"\r\n")
        yield body[: int(size, 16)]
        body = body[int(size, 16) + 2 :]


def test_characters_of_several_bytes_arrive_whole_wherever_the_model_splits_them(page: Page) -> None:
    text = "Größe: 中文, e\u0301, 👩\u200d💻\u2028, \x85 and \x1b[31m"
    asked = begin(page, text[0])
    for character in text[1:]:
        page.model.write(character)
        time.sleep(0.02)
    page.model.finish()
    shown, _, answer = asked.rest()
    assert answer["text"] == text and text.startswith(text[0] + shown) and len(shown) > 5


def test_if_both_watchers_notice_that_the_client_has_gone_the_end_is_recorded(
    page: Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The question looks for its client, and so does the response, which cancels while the question cleans up."""
    asked, gone, closed = begin(page), [], slow_model_support._Writing.aclose

    held: list[object] = []

    async def slowly(writing: slow_model_support._Writing) -> None:
        gone.append("stopping")
        await asyncio.sleep(0.2)
        await closed(writing)
        held.append(page.ask_api.governor.status()["active"])

    async def disconnected(_: Request) -> bool:
        return bool(gone)

    monkeypatch.setattr(slow_model_support._Writing, "aclose", slowly)
    monkeypatch.setattr(Request, "is_disconnected", disconnected)
    gone.append("client")
    until(lambda: "stopping" in gone)
    asked.response.close()
    asked.connection.close()
    until(page.nothing_is_left)
    assert page.model.stopped == 1 and held == [True], "the place in the queue is free only after the model has stopped"
    assert page.receipt(asked)["state"] == "CANCELLED"


def test_if_the_client_leaves_before_the_first_text_the_model_stops_too(page: Page) -> None:
    asked = page.ask()
    until(lambda: page.model.asked)
    asked.connection.close()
    until(lambda: page.model.stopped == 1)
    until(lambda: page.receipt(asked)["state"] == "CANCELLED")


@pytest.mark.parametrize("status", [200, 401])
def test_a_client_that_reads_late_gets_every_part_and_nothing_after_an_error(
    status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def allowed(request: Any, api: Any) -> None:
        return None

    monkeypatch.setattr("panestria.api.answer_stream.authorized", allowed)

    async def check() -> list[str]:
        live, reads, sent = LiveText(), asyncio.Event(), []
        unused: Any = None

        async def write(*parts: str) -> None:
            for part in parts:
                live.add(part)
                await live.allow(unused, unused)

        async def question() -> Response:
            await write("a")
            await asyncio.sleep(0.01)
            await write("b", "c")  # The client does not read now.
            if status == 200:
                reads.set()
                await asyncio.sleep(0.01)
            return JSONResponse({"code": "unauthorized"}, status_code=status)

        async def send(message: Any) -> None:
            if message.get("body"):
                sent.append(message["body"].decode())
                if len(sent) == 1:
                    await reads.wait() if status == 200 else await asyncio.sleep(0.05)

        async def receive() -> Any:
            await asyncio.Event().wait()

        await AnswerStream(live, question)({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send)
        return sent

    sent = asyncio.run(check())
    text = "".join(json.loads(s.split("data: ")[1])["text"] for s in sent if s.startswith("event: text"))
    assert text == ("abc" if status == 200 else "a") and len([s for s in sent if "event: text" not in s]) == 1


@pytest.mark.parametrize("begun", [False, True])
def test_a_request_that_the_server_ends_takes_its_question_with_it(begun: bool) -> None:
    """A server that stops cancels its requests. The question is a task of its own and must not outlive them."""

    async def check() -> None:
        live, sent, ended = LiveText(), asyncio.Event(), []

        async def question() -> Response:
            if begun:
                live._allowed = "Some text"
                live.news.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0.01)  # Its end is recorded.
                ended.append(True)
            raise AssertionError

        async def send(message: Any) -> None:
            if message.get("body"):
                sent.set()

        async def receive() -> Any:
            await asyncio.Event().wait()

        scope = {"type": "http", "asgi": {"spec_version": "2.3"}}
        request = asyncio.create_task(AnswerStream(live, question)(scope, receive, send))
        await asyncio.wait_for(sent.wait(), 2) if begun else await asyncio.sleep(0.02)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert ended and len(asyncio.all_tasks()) == 1

    asyncio.run(check())


def test_only_the_media_type_of_events_asks_for_events() -> None:
    def wanted(accept: str | None) -> bool:
        headers = [] if accept is None else [(b"accept", accept.encode())]
        return wants_events(Request({"type": "http", "headers": headers}))

    assert wanted("text/event-stream") and wanted("application/json, Text/Event-Stream;q=0.5")
    assert not any(wanted(accept) for accept in (None, "", "*/*", "text/*", "application/json", "text/event-streams"))
