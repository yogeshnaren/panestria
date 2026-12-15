"""Where a database's schema stands against the migrations this package ships.

``panestria db status`` and readiness (``api/health.py``) both use this. A
database is ``current`` at the packaged head and ``behind`` below it, or when it
has no revision yet. It is ``newer`` when its revision is not one this package
ships: a newer release migrated it, and this package cannot read it.
"""

from __future__ import annotations

import sys
from argparse import Namespace
from functools import cache
from pathlib import Path
from typing import Literal

from alembic.config import Config
from alembic.script import ScriptDirectory
from alembic.util import CommandError

from panestria.assets import AssetUnavailable, migrations

SchemaPosition = Literal["current", "behind", "newer"]


def migrations_config(script: Path, *, lock_timeout: str | None = None, statement_timeout: str | None = None) -> Config:
    """An alembic configuration for the script directory ``script`` (``env.py`` and ``versions/``)."""
    given = (("lock_timeout", lock_timeout), ("statement_timeout", statement_timeout))
    config = Config(cmd_opts=Namespace(x=[f"{name}={value}" for name, value in given if value is not None]))
    config.set_main_option("script_location", str(script))
    # Revisions import the shared guard from the script directory itself.
    config.set_main_option("path_separator", "os")
    config.set_main_option("prepend_sys_path", str(script))
    # migrations/env.py reads PANESTRIA_DATABASE_URL; this placeholder is never used.
    config.set_main_option("sqlalchemy.url", "postgresql+psycopg://invalid:invalid@127.0.0.1:1/invalid")
    return config


def packaged_head(script: ScriptDirectory) -> str:
    head = script.get_current_head()
    if head is None:
        raise AssetUnavailable("packaged_asset_missing")
    return head


def schema_position(script: ScriptDirectory, current: str | None) -> SchemaPosition:
    """Compare a database's revision (``None`` when it has none) with the packaged head."""
    if current == packaged_head(script):
        return "current"
    if current is not None:
        try:
            script.get_revision(current)
        except CommandError:
            return "newer"
    return "behind"


@cache
def packaged_script() -> ScriptDirectory:
    """The packaged script directory with every revision loaded, once per process.

    Readiness loads it before it forks its probe child, so the child never
    imports alembic or the revision files against a readiness deadline.
    Loading the revisions puts the script directory on ``sys.path``; it is
    taken off again, so a long-running server's imports are unchanged.
    """
    saved = list(sys.path)
    try:
        script = ScriptDirectory.from_config(migrations_config(migrations()))
        packaged_head(script)
    finally:
        sys.path[:] = saved
    return script
