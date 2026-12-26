"""The server's log: which failure a line names, how often, and that writing it never holds up the server."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import socket
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
import pytest

from panestria import failure_log
from panestria.api.db import DatabaseUnavailable, open_database, reuse_connections, unavailable
from panestria.api.main import create_app
from panestria.config import Settings
from panestria.verification.git_snapshot import SnapshotRejected
from serving_support import exchange, served

DSN = "postgresql://panestria_synthetic:placeholder-not-a-secret@127.0.0.1:1/panestria_synthetic"
SECRET = "SYNTHETIC_PRIVATE_VALUE"


@pytest.fixture(autouse=True)
def nothing_written(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(failure_log, "_written", {})


@contextmanager
def unread_stderr() -> Iterator[int]:
    """Stderr is a small pipe now. Yields its reading end. (Pytest would undo it after a fixture.)"""
    reader, writer = os.pipe()
    fcntl.fcntl(writer, fcntl.F_SETPIPE_SZ, 4096)
    with os.fdopen(writer, "w") as stderr, pytest.MonkeyPatch.context() as patched:
        patched.setattr(sys, "stderr", stderr)
        try:
            yield reader
        finally:
            os.close(reader)  # Whoever still waits for a reader goes on, and must be done before the real one is back.
            for thread in threading.enumerate():
                if thread.name == "panestria-log":
                    thread.join(10)


def read_lines(reader: int, count: int) -> list[dict[str, Any]]:
    text = b""
    os.set_blocking(reader, False)
    until = time.monotonic() + 10
    while text.count(b"\n") < count:
        assert time.monotonic() < until, text
        try:
            text += os.read(reader, 65536)
        except BlockingIOError:
            time.sleep(0.01)
    return [json.loads(line) for line in text.splitlines()]


def test_a_line_names_what_went_wrong_first_without_its_message(caplog: pytest.LogCaptureFixture) -> None:
    try:
        try:
            raise FileNotFoundError(errno.ENOENT, SECRET, SECRET)
        except OSError as error:
            raise RuntimeError(SECRET) from error
    except RuntimeError as error:
        failure_log.report("synthetic", error)
    line = json.loads(caplog.messages[0])
    assert (line["error"], line["errno"]) == ("builtins.FileNotFoundError", "ENOENT")
    assert SECRET not in caplog.text


def test_each_cause_has_its_own_line_and_a_repeated_one_has_none(caplog: pytest.LogCaptureFixture) -> None:
    def git(reason: str) -> OSError:
        error = OSError("build_review_git_unavailable")
        error.__cause__ = SnapshotRejected(reason)
        return error

    causes = [
        git("git_output_limit"),
        git("protected_git_failed"),
        OSError(errno.ENOSPC, SECRET),
        OSError(errno.EACCES, SECRET),
        psycopg.errors.DiskFull(SECRET),
        psycopg.errors.QueryCanceled(SECRET),
    ]
    for cause in causes * 3:
        unavailable(cause, "build_review_unavailable")
    lines = [json.loads(line) for line in caplog.messages]
    assert [line.get("code") or line.get("errno") or line["sqlstate"] for line in lines] == [
        *("git_output_limit", "protected_git_failed", "ENOSPC", "EACCES", "53100", "57014")
    ]
    assert SECRET not in caplog.text


def test_what_is_said_about_a_cause_makes_it_another_one(caplog: pytest.LogCaptureFixture) -> None:
    for agent in ("codex", "cursor") * 3:
        failure_log.report_repeated("synthetic", OSError(errno.EACCES, SECRET), agent=agent)
    assert [json.loads(line)["agent"] for line in caplog.messages] == ["codex", "cursor"]


def test_a_command_can_keep_the_lines(caplog: pytest.LogCaptureFixture) -> None:
    with failure_log.keep_lines() as lines:
        failure_log.say("first", cause="a full disk")
        failure_log.report("second", ValueError("text of the owner"))
    assert [line["event"] for line in lines] == ["first", "second"] and lines[0]["cause"] == "a full disk"
    assert not caplog.messages
    failure_log.say("third")
    assert len(lines) == 2 and json.loads(caplog.messages[0]) == {"event": "third"}
    with failure_log.keep_lines() as outer:
        with failure_log.keep_lines():
            failure_log.say("fourth")
        failure_log.say("fifth")
    assert [line["event"] for line in outer] == ["fifth"]


def test_only_a_server_writes_a_line_about_its_database(caplog: pytest.LogCaptureFixture) -> None:
    with pytest.raises(DatabaseUnavailable):
        open_database(DSN)
    assert not caplog.messages
    with reuse_connections(DSN), pytest.raises(DatabaseUnavailable):
        open_database(DSN)
    assert [json.loads(line)["event"] for line in caplog.messages] == ["database_unavailable"]


def test_a_stderr_that_nobody_reads_holds_up_no_caller_and_the_lost_lines_are_counted() -> None:
    reported = failure_log._WAITING_LINES + 100
    with unread_stderr() as unread, failure_log.write_in_background():
        began = time.monotonic()
        for number in range(reported):
            failure_log.report("synthetic", RuntimeError(SECRET), number=number)
        assert time.monotonic() - began < 5
        # The pipe takes some of them, then the queue is full. Whoever reads the pipe later learns how many are lost.
        lines = read_lines(unread, failure_log._WAITING_LINES)
        failure_log.report("synthetic", RuntimeError(SECRET), number=reported)
        while lines[-1].get("number") != reported:
            lines += read_lines(unread, 1)
    written = [line["number"] for line in lines if line["event"] == "synthetic"]
    lost = [line["lines"] for line in lines if line["event"] == "log_lines_lost"]
    assert written == sorted(written) and lost and len(written) + sum(lost) == reported + 1


def test_the_last_lines_are_written_before_a_server_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    write = failure_log._to_stderr

    def slowly(line: str) -> None:
        time.sleep(0.05)
        write(line)

    monkeypatch.setattr(failure_log, "_to_stderr", slowly)
    with unread_stderr() as unread:
        with failure_log.write_in_background(), failure_log.write_in_background():
            for number in range(5):
                failure_log.report("synthetic", RuntimeError(), number=number)
        assert [json.loads(line)["number"] for line in os.read(unread, 65536).splitlines()] == list(range(5))


def test_a_server_ends_although_nobody_reads_its_stderr() -> None:
    with unread_stderr():
        with failure_log.write_in_background():
            for _ in range(failure_log._WAITING_LINES * 2):
                failure_log.report("synthetic", RuntimeError())
            began = time.monotonic()
        assert time.monotonic() - began < 5


def faulty_app() -> Any:
    app = create_app(Settings(database_url=DSN), lambda _: None)  # type: ignore[arg-type,return-value]

    @app.get("/fault")
    async def fault() -> None:
        raise RuntimeError(SECRET)

    return app


def get(port: int, path: str) -> bytes:
    return exchange(port, f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode())


def test_a_server_goes_on_although_nobody_reads_its_stderr() -> None:
    with unread_stderr(), served(faulty_app()) as port:
        for _ in range(40):  # Far more than the pipe takes.
            assert get(port, "/fault").startswith(b"HTTP/1.1 500 ")
        assert get(port, "/healthz").startswith(b"HTTP/1.1 200 ")


@pytest.mark.parametrize("stderr", ["missing", "closed", "without a reader"])
def test_a_fault_is_answered_whatever_became_of_stderr(stderr: str, monkeypatch: pytest.MonkeyPatch) -> None:
    ours, theirs = socket.socketpair()
    stream = ours.makefile("w")
    with unread_stderr() as unread, served(faulty_app()) as port, ours, theirs:
        with monkeypatch.context() as patched:
            patched.setattr(sys, "stderr", None if stderr == "missing" else stream)
            theirs.close() if stderr == "without a reader" else stream.close()
            for _ in range(3):
                answer = get(port, "/fault")
                assert answer.startswith(b"HTTP/1.1 500 ") and b'"internal_error"' in answer
            time.sleep(0.2)  # The lines are lost by now.
        get(port, "/fault")
        assert read_lines(unread, 1)[0]["event"] == "internal_error"  # Whoever writes them is still there.
