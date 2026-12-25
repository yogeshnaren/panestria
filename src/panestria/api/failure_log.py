"""One line in the server's log for a failure that its answer does not explain."""

from __future__ import annotations

import json
import logging
import re
import time
import traceback
from pathlib import Path

# Without a handler of its own, Python writes these lines to the server's stderr as they are.
_LOG = logging.getLogger("panestria.api")
_PACKAGE = Path(__file__).resolve().parents[1]
_PLACES = 6
_REPEAT_SECONDS = 60.0
_written: dict[tuple[str, str], float] = {}


def report(event: str, error: BaseException, **about: object) -> None:
    """Say what failed and where in the code, so that the owner or a developer can find the cause.

    Never the message of ``error``: it may quote a request, a question, a stored row or the database URL.
    """
    while error.__cause__ is not None:  # What went wrong first tells more than what became of it.
        error = error.__cause__
    line: dict[str, object] = {"event": event, **about, "error": f"{type(error).__module__}.{type(error).__qualname__}"}
    sqlstate, code = getattr(error, "sqlstate", None), getattr(error, "code", None)
    if sqlstate is not None:
        line["sqlstate"] = str(sqlstate)
    if isinstance(code, str) and re.fullmatch(r"[a-z0-9_]{1,64}", code):  # A fixed reason, such as KernelDenied has.
        line["code"] = code
    line["at"] = _places(error)
    _LOG.error(json.dumps(line))


def report_repeated(event: str, error: BaseException) -> None:
    """``report`` for a failure that lasts, such as a stopped database: at most once a minute for each kind."""
    kind, now = (event, str(getattr(error, "sqlstate", None) or type(error).__name__)), time.monotonic()
    if now - _written.get(kind, -_REPEAT_SECONDS) >= _REPEAT_SECONDS:
        _written[kind] = now
        report(event, error)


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
