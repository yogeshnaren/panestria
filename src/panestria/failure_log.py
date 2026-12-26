"""One line in the server's log for a failure that its answer does not explain. Every part of Panestria may use it."""

from __future__ import annotations

import errno
import json
import logging
import os
import queue
import re
import sys
import threading
import time
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

# Outside a server the lines go here. Without a handler, Python writes them to stderr as they are.
_LOG = logging.getLogger("panestria.api")
_PACKAGE = Path(__file__).resolve().parent
_PLACES = 6
_REPEAT_SECONDS = 60.0
_WAITING_LINES = 256
_LAST_LINES_SECONDS = 2.0
_written: dict[tuple[str, ...], float] = {}


class _Writer:
    """Writes the lines to stderr in a thread of its own. A terminal after Ctrl+S, or a pipe that nobody reads, holds
    up whoever writes to it, and that must not be a request. Without ``logging``, whose lock the others wait for."""

    def __init__(self) -> None:
        self._lines: queue.SimpleQueue[str | None] = queue.SimpleQueue()
        self._lost, self._lock = 0, threading.Lock()
        self._thread = threading.Thread(target=self._run, name="panestria-log", daemon=True)
        self._thread.start()

    def put(self, line: str) -> None:
        with self._lock:
            if self._lines.qsize() < _WAITING_LINES:
                self._lines.put(line)
            else:
                self._lost += 1

    def _run(self) -> None:
        while (line := self._lines.get()) is not None:
            _to_stderr(line)
            with self._lock:
                lost, self._lost = self._lost, 0
            if lost:
                _to_stderr(json.dumps({"event": "log_lines_lost", "lines": lost}))

    def close(self) -> None:
        """Wait until the last lines are written, but not for a stderr that takes none."""
        self._lines.put(None)
        self._thread.join(_LAST_LINES_SECONDS)


def _to_stderr(line: str) -> None:
    raw = f"{line}\n".encode()
    try:
        descriptor = sys.stderr.fileno()
        while raw:
            raw = raw[os.write(descriptor, raw) :]
    except (AttributeError, OSError, ValueError):
        pass  # There is no stderr, it was closed, its reader is gone or the disk is full. The line is lost.


class _Kept:
    """Keeps the lines instead of writing them."""

    def __init__(self) -> None:
        self.lines: list[dict[str, object]] = []

    def put(self, line: str) -> None:
        self.lines.append(json.loads(line))


_writer: _Writer | _Kept | None = None


@contextmanager
def write_in_background() -> Iterator[None]:
    """Until the end, no caller of ``report`` waits for stderr. For servers."""
    global _writer
    if _writer is not None:  # Another app in this process already does it.
        yield
        return
    writer = _writer = _Writer()
    try:
        yield
    finally:
        _writer = None
        writer.close()


@contextmanager
def keep_lines() -> Iterator[list[dict[str, object]]]:
    """Until the end, the lines are in this list and not on stderr. For a command, whose error is one line."""
    global _writer
    before, kept = _writer, _Kept()
    _writer = kept
    try:
        yield kept.lines
    finally:
        _writer = before


def say(event: str, **about: object) -> None:
    """One line without an error of Python. No value may be a text of the owner or name one of their files."""
    line, writer = json.dumps({"event": event, **about}), _writer
    if writer is None:
        _LOG.error(line)
    else:
        writer.put(line)


def report(event: str, error: BaseException, **about: object) -> None:
    """Say what failed and where in the code, so that the owner or a developer can find the cause.

    Never the message of ``error``: it may quote a request, a question, a stored row or the database URL.
    """
    error = _first(error)
    say(event, **{**about, **_kind(error), "at": _places(error)})


def report_repeated(event: str, error: BaseException, **about: object) -> None:
    """``report`` for a failure that lasts, such as a stopped database: at most once a minute for each kind."""
    kind, now = (event, *map(str, about.values()), *_kind(_first(error)).values()), time.monotonic()
    if now - _written.get(kind, -_REPEAT_SECONDS) >= _REPEAT_SECONDS:
        _written[kind] = now
        report(event, error, **about)


def _first(error: BaseException) -> BaseException:
    """What went wrong first. It tells more than what became of it."""
    while error.__cause__ is not None:
        error = error.__cause__
    return error


def _kind(error: BaseException) -> dict[str, str]:
    kind = {"error": f"{type(error).__module__}.{type(error).__qualname__}"}
    sqlstate, code = getattr(error, "sqlstate", None), getattr(error, "code", None)
    if sqlstate is not None:
        kind["sqlstate"] = str(sqlstate)
    if isinstance(error, OSError) and error.errno is not None:  # For example ENOENT or ENOSPC.
        kind["errno"] = errno.errorcode.get(error.errno, "unknown")
    if isinstance(code, str) and re.fullmatch(r"[a-z0-9_]{1,64}", code):  # A fixed reason, such as KernelDenied has.
        kind["code"] = code
    return kind


def _places(error: BaseException) -> list[str]:
    """The last places in Panestria that the error came through, the innermost last, and where a library raised it."""
    frames = [(frame.f_code, line) for frame, line in traceback.walk_tb(error.__traceback__)]
    ours = [(code, line) for code, line in frames if Path(code.co_filename).is_relative_to(_PACKAGE)][-_PLACES:]
    if frames and frames[-1] not in ours:
        ours.append(frames[-1])
    places = []
    for code, line in ours:
        path = Path(code.co_filename)
        shown = path.relative_to(_PACKAGE.parent) if path.is_relative_to(_PACKAGE) else Path(*path.parts[-2:])
        places.append(f"{shown}:{line} {code.co_name}")
    return places
