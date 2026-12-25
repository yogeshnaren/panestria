"""The one line that ``panestria`` prints when a command ends with an error it did not handle itself.

The error can be an import that fails. So this module needs nothing but the standard library, and not ``curses``,
which some Pythons do not have.
"""

from __future__ import annotations

import errno
import json
import re
import sys
import traceback
from pathlib import Path

_PACKAGE = Path(__file__).resolve().parents[1]
# By SQLSTATE. PostgreSQL gives none when it refuses a connection, for example for a wrong password.
_DATABASE_REASONS = {
    "40001": "database_serialization_failure",
    "40P01": "database_deadlock",
    "42703": "database_schema_not_current",  # A column that does not exist.
    "42P01": "database_schema_not_current",  # A table that does not exist.
    "53100": "database_disk_full",
    "55P03": "database_lock_timeout",
    "57014": "database_statement_timeout",
}


def describe(error: Exception) -> tuple[str, int]:
    """The line and the exit code (docs/testing/CLI_EXIT_CODES.md).

    Never the message of ``error``: it may quote a file, a question, a stored row or the database URL.
    """
    code = getattr(error, "code", None)
    if type(error).__module__.startswith("panestria.") and re.fullmatch(r"[a-z0-9_]{1,80}", str(code)):
        return json.dumps({"code": code}), 2
    if reason := _database_reason(error):
        return json.dumps({"code": reason}), 2
    kind = f"{type(error).__module__}.{type(error).__qualname__}"
    if kind == "_curses.error":
        return json.dumps({"code": "terminal_unavailable_check_setup"}), 2
    if isinstance(error, OSError):
        reason = errno.errorcode.get(error.errno or 0, type(error).__name__)
        return json.dumps({"code": "operating_system_error", "error": reason, "at": _place(error)}), 2
    return json.dumps({"code": "unexpected_error", "error": kind, "at": _place(error)}), 1


def _database_reason(error: Exception) -> str | None:
    if "psycopg" not in sys.modules:  # Then it is no error of the database.
        return None
    import psycopg

    from panestria.api.db import DatabaseUnavailable

    reason = _DATABASE_REASONS.get(error.sqlstate or "") if isinstance(error, psycopg.Error) else None
    if reason is None and isinstance(error, (DatabaseUnavailable, psycopg.OperationalError)):
        return "database_unavailable"
    return reason


def _place(error: Exception) -> str | None:
    """The last line in Panestria that the error came through."""
    place = None
    for frame, line in traceback.walk_tb(error.__traceback__):
        path = Path(frame.f_code.co_filename)
        if path.is_relative_to(_PACKAGE):
            place = f"{path.relative_to(_PACKAGE.parent)}:{line}"
    return place
