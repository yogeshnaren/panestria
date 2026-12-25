"""The one line that ``panestria`` prints when a command ends with an error it did not handle itself."""

from __future__ import annotations

import curses
import errno
import json
import re
import traceback
from pathlib import Path

import psycopg

from panestria.api.db import DatabaseUnavailable

_PACKAGE = Path(__file__).resolve().parents[1]


def describe(error: Exception) -> tuple[str, int]:
    """The line and the exit code (docs/testing/CLI_EXIT_CODES.md).

    Never the message of ``error``: it may quote a file, a question, a stored row or the database URL.
    """
    code = getattr(error, "code", None)
    if type(error).__module__.startswith("panestria.") and re.fullmatch(r"[a-z0-9_]{1,80}", str(code)):
        return json.dumps({"code": code}), 2
    if isinstance(error, (DatabaseUnavailable, psycopg.OperationalError)):
        return json.dumps({"code": "database_unavailable"}), 2
    if isinstance(error, (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn)):
        return json.dumps({"code": "database_schema_not_current"}), 2
    if isinstance(error, curses.error):
        return json.dumps({"code": "terminal_unavailable_check_setup"}), 2
    if isinstance(error, OSError):
        reason = errno.errorcode.get(error.errno or 0, type(error).__name__)
        return json.dumps({"code": "operating_system_error", "error": reason, "at": _place(error)}), 2
    kind = f"{type(error).__module__}.{type(error).__qualname__}"
    return json.dumps({"code": "unexpected_error", "error": kind, "at": _place(error)}), 1


def _place(error: Exception) -> str | None:
    """The last line in Panestria that the error came through."""
    place = None
    for frame, line in traceback.walk_tb(error.__traceback__):
        path = Path(frame.f_code.co_filename)
        if path.is_relative_to(_PACKAGE):
            place = f"{path.relative_to(_PACKAGE.parent)}:{line}"
    return place
