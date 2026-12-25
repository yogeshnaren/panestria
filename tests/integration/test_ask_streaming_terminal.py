"""`panestria ask` and the terminal app show an answer while the model writes it, and say when it is not one."""

from __future__ import annotations

import json
import os
import pty
import select
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from test_ask_streaming import Page
from test_ask_streaming import owner_setup as owner_setup  # noqa: F401
from test_ask_streaming import page as page  # noqa: F401
from test_ask_tui import terminal

from panestria.api import security
from panestria.cli.ask import _LiveText
from panestria.cli.live_answer import CUT, AnswerEvents, literal
from panestria.cli.tui import AskTerminal
from panestria.cli.tui_client import LocalAskClient, TerminalUnavailable
from slow_model_support import until

WARNING = b"incomplete or unconfirmed"


def command(page: Page, *options: str) -> list[str]:  # noqa: F811
    config = page.owner.config
    names = ["--project", str(config.project_id), "--base-url", config.origin, "--token-file", str(config.token_file)]
    return [sys.executable, "-m", "panestria.cli.main", "ask", "Say READY", *names, *options]


class Screen:
    """A command that has the owner's terminal, and what it wrote there."""

    def __init__(self, arguments: list[str]) -> None:
        self.master, slave = pty.openpty()
        self.process = subprocess.Popen(arguments, stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
        os.close(slave)
        self.written = b""

    def read(self) -> bytes:
        if select.select([self.master], [], [], 0.01)[0]:
            try:
                self.written += os.read(self.master, 65536)
            except OSError:  # The command has ended.
                pass
        return self.written

    def end(self) -> tuple[int, str]:
        until(lambda: self.read() and self.process.poll() is not None, 10)
        while select.select([self.master], [], [], 0)[0]:
            before = self.written
            if self.read() == before:
                break
        return self.process.returncode, self.written.decode().replace("\r\n", "\n")


@contextmanager
def on_terminal(arguments: list[str]) -> Iterator[Screen]:
    screen = Screen(arguments)
    try:
        yield screen
    finally:
        if screen.process.poll() is None:
            screen.process.kill()
        screen.process.wait(5)
        os.close(screen.master)


def test_the_command_shows_the_text_while_the_model_writes_it(page: Page) -> None:  # noqa: F811
    with on_terminal(command(page)) as screen:
        page.model.write("Here is ")
        until(lambda: b"Here is " in screen.read(), 15)
        assert page.model.finished == 0 and screen.process.poll() is None
        # The parts of one escape sequence, and of one character, in pieces of their own.
        for piece in ("some \x1b", "]52;c;c3ludGhldGlj\x07", "Größe\x9b", "2J \u202e中", "文\n\tindented"):
            page.model.write(piece)
            time.sleep(0.12)
        page.model.finish("length")
        code, written = screen.end()
    asked = json.loads(json.dumps(page.model.asked[0]))
    assert code == 0 and asked["stream"] is True
    answer, _, rest = written.partition("\nRequest: ")
    assert answer == "Here is some ]52;c;c3ludGhldGljGröße2J 中文\n    indented"
    assert rest.endswith(f" | COMPLETED | offline\n{CUT}\n")


@pytest.mark.parametrize("end", ["crash", "cancel", "Ctrl+C", "no database"])
def test_the_command_marks_text_that_never_became_an_answer(page: Page, end: str) -> None:  # noqa: F811
    with on_terminal(command(page)) as screen:
        page.model.write("Half an ans")
        until(lambda: b"Half an ans" in screen.read(), 15)
        assert WARNING not in screen.read()
        if end == "crash":
            page.model.crash()
        elif end == "cancel":
            (request,) = page.ask_api.active
            assert page.request("POST", f"/v1/ask/{request}/cancel")[0] == 200
        elif end == "Ctrl+C":
            screen.process.send_signal(signal.SIGINT)
        else:
            with page.without_database():
                page.model.finish()
                screen.end()
        code, written = screen.end()
    said = {
        "crash": "model_timeout_or_response_unknown",
        "cancel": "ask_cancelled",
        "Ctrl+C": "",
        "no database": "database_or_resource_unavailable",
    }[end]
    assert code != 0 and written.startswith("Half an ans\n[The text above is incomplete or unconfirmed.")
    assert said in written.partition("]\n")[2]


def test_the_complete_answer_replaces_text_that_is_not_its_beginning(capsys: pytest.CaptureFixture[str]) -> None:
    live = _LiveText()
    live.add("Something ")
    live.finish("The answer.")
    live.close()
    first, warning, answer, end = capsys.readouterr().out.split("\n")
    assert (first, answer, end) == ("Something ", "The answer.", "") and "incomplete or unconfirmed" in warning


@pytest.mark.parametrize("options", [[], ["--json"]])
def test_a_pipe_gets_what_it_always_got(page: Page, options: list[str]) -> None:  # noqa: F811
    text = "Tab\tand \x1b[1mbold\x1b[0m"
    page.model.write(text[:5], text[5:])
    page.model.finish("length")
    result = subprocess.run(command(page, *options), capture_output=True, timeout=30)
    assert result.returncode == 0 and result.stderr == b""
    if options:
        body = json.loads(result.stdout)
        assert body["text"] == text and result.stdout == json.dumps(body).encode() + b"\n"
    else:
        lines = result.stdout.decode().split("\n")
        # typer leaves colours out of a pipe.
        assert lines[0] == "Tab\tand bold" and lines[1].startswith("Request: ") and lines[2:] == [""]


def test_json_on_a_terminal_is_only_the_receipt_with_the_answer(page: Page) -> None:  # noqa: F811
    page.model.write("A", "B")
    page.model.finish()
    with on_terminal(command(page, "--json")) as screen:
        code, written = screen.end()
    assert code == 0 and json.loads(written)["text"] == "AB" and written.count("\n") == 1


def test_the_terminal_app_shows_the_text_while_the_model_writes_it(page: Page) -> None:  # noqa: F811
    with terminal(page.owner.path) as app:
        app.until(b"CONNECTED")
        os.write(app.master, b"nSay READY\r")
        page.model.write("FIRSTWORDS \x1b", "]52;c;c3ludGhldGlj\x07")
        app.until(b"FIRSTWORDS")
        app.until(b"still being written", after=0)
        assert page.model.finished == 0
        page.model.write(" LASTWORDS")
        page.model.finish("length")
        app.until(b"COMPLETED")
        app.until(b"LASTWORDS", after=0)
        app.until(b"maximum length", after=0)
        assert b"\x1b]52" not in app.transcript
        os.write(app.master, b"q")


def test_the_terminal_app_marks_or_removes_text_that_never_became_an_answer(page: Page) -> None:  # noqa: F811
    app = AskTerminal(LocalAskClient(page.owner.path))
    app.view.connected = True

    def begin() -> None:
        app.view.question = "Say READY"
        app.submit()
        page.model.write("Half an ans")
        until(lambda: app.drain() or app.view.answer == "Half an ans")
        assert app.unconfirmed() == ", still being written"

    def ended() -> bool:
        app.drain()
        return "ask" not in app.busy

    begin()
    page.model.crash()
    until(ended)
    assert app.view.answer == "Half an ans" and app.unconfirmed().startswith(", INCOMPLETE OR UNCONFIRMED")
    app.refresh()  # The receipt says that there is no answer.
    until(lambda: app.drain() or app.view.state == "UNAVAILABLE")
    assert (app.view.answer, app.unconfirmed()) == ("", "")

    begin()
    app.cancel()
    until(lambda: app.drain() or app.view.state == "CANCELLED")
    assert (app.view.answer, app.unconfirmed()) == ("", "")
    until(ended)
    app.events.put((app.generation, "text", {"text": "too late"}))
    app.drain()
    assert app.view.answer == ""

    begin()
    object.__setattr__(page.server.config.app.state.goal_api, "token", "synthetic-replacement-local-token")
    page.model.write(" that nobody may see")
    until(lambda: app.drain() or not app.view.connected)
    assert app.view.notice.startswith("The running Panestria does not accept the token") and app.view.answer == ""
    object.__setattr__(page.server.config.app.state.goal_api, "token", page.owner.token)
    app.close()


def events(*parts: tuple[str, dict[str, Any]]) -> bytes:
    return b"".join(f"event: {name}\ndata: {json.dumps(body, ensure_ascii=False)}\n\n".encode() for name, body in parts)


def test_the_events_are_read_in_whatever_portions_they_arrive() -> None:
    text = "é中👩\u200d💻\u2028\x85"
    stream = events(("text", {"text": text}), ("text", {"text": "."}), ("answer", {"text": text + "."}))
    for size in (1, 2, 3, 7, len(stream)):
        reader = AnswerEvents()
        shown = "".join(reader.feed(stream[start : start + size]) for start in range(0, len(stream), size))
        assert shown == text + "." and reader.end() == (True, {"text": text + "."}), size
    assert literal("\x1b") + literal("]0;title\x07") + literal("\x9b1m") == "]0;title1m"


@pytest.mark.parametrize(
    "stream",
    [
        events(("text", {"text": "a"})),
        events(("answer", {"text": "a"}))[:-1],
        b"",
    ],
)
def test_a_stream_without_its_last_event_is_not_an_answer(stream: bytes) -> None:
    reader = AnswerEvents()
    reader.feed(stream)
    with pytest.raises(ValueError, match="answer_stream_incomplete"):
        reader.end()


@pytest.mark.parametrize(
    "stream",
    [
        events(("answer", {"text": "a"}), ("text", {"text": "b"})),
        events(("answer", {}), ("error", {})),
        events(("text", {"text": 5})),
        events(("text", {})),
        b"event: text\ndata: [1]\n\n",
        b"event: text\ndata: no JSON\n\n",
        b"event: text\n\n",
    ],
)
def test_a_malformed_stream_is_refused(stream: bytes) -> None:
    with pytest.raises(ValueError):
        AnswerEvents().feed(stream)


def test_other_events_and_comments_are_left_out() -> None:
    reader = AnswerEvents()
    assert reader.feed(b": keepalive\n\nevent: later\ndata: 1\n\n" + events(("text", {"text": "a"}))) == "a"


def test_the_client_of_the_terminal_app_reports_a_broken_stream(page: Page) -> None:  # noqa: F811
    page.server.config.timeout_graceful_shutdown = 1
    seen: list[str] = []

    def show(text: str) -> None:
        seen.append(text)
        page.server.should_exit = True

    page.model.write("Half")
    with pytest.raises(TerminalUnavailable, match="connection_unconfirmed_check_receipt") as error:
        LocalAskClient(page.owner.path).ask("7f1d3b52-54a5-4a53-8a43-5b7d2f0d9f11", "Say READY", show)
    assert error.value.uncertain and seen == ["Half"]


def test_the_terminal_app_says_that_a_refused_question_was_not_sent(
    page: Page,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = AskTerminal(LocalAskClient(page.owner.path))
    app.view.connected, app.view.question = True, "Say READY"
    monkeypatch.setattr(security, "OWNER_REQUESTS", 1)  # The check of the server's scope uses it.
    app.submit()
    until(lambda: app.drain() or "ask" not in app.busy)
    assert (app.view.request_id, app.view.state) == (None, "Not submitted")
    assert app.view.notice.startswith("The question was not sent. Too many requests came within one minute.")
    app.close()


def test_the_terminal_app_explains_why_a_question_has_no_answer(page: Page) -> None:  # noqa: F811
    app = AskTerminal(LocalAskClient(page.owner.path))
    app.view.connected, app.view.question = True, "Say READY"
    page.model.crash()
    app.submit()
    until(lambda: app.drain() or "ask" not in app.busy)
    assert app.view.notice.startswith("The model did not finish its answer in time, or it stopped. Ask again;")
    app.close()


def test_the_terminal_app_says_how_to_start_a_server_that_does_not_run(page: Page) -> None:  # noqa: F811
    client = LocalAskClient(page.owner.path)
    with socket.create_server(("127.0.0.1", 0)) as unused:
        client.config = client.config.model_copy(update={"bind_port": unused.getsockname()[1]})
    app = AskTerminal(client)
    app.refresh()
    until(lambda: app.drain() or not app.busy)
    assert app.view.notice.startswith("The server does not answer") and "panestria serve" in app.view.notice
    assert "receipt" not in app.view.notice
    app.view.connected, app.view.question = True, "Say READY"
    app.submit()
    until(lambda: app.drain() or "ask" not in app.busy)
    assert (app.view.request_id, app.view.state) == (None, "Not submitted")
    assert app.view.notice.startswith("The question was not sent. The server does not answer")
    app.close()
