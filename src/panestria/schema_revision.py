"""Where a database's schema stands against the migrations this package ships.

``panestria db status`` and readiness (``api/health.py``) both use this. A
database is ``current`` at the packaged head and ``behind`` below it, or when it
has no revision yet. It is ``newer`` when its revision is not one this package
ships: a newer release migrated it, and this package cannot read it.

The revisions are read from the text of the migration files. Loading the files
with Alembic would add about 0.2 s to the start of every server, and only
``panestria db upgrade`` runs them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Literal

from panestria.assets import AssetUnavailable

SchemaPosition = Literal["current", "behind", "newer"]
# As every file in migrations/versions declares them, also with the type that Alembic's template adds.
_REVISION = re.compile(r"""^revision(?:: [^=]+)? = ["']([^"']+)["']$""", re.MULTILINE)
_PARENT = re.compile(r"""^down_revision(?:: [^=]+)? = (?:["']([^"']+)["']|None)$""", re.MULTILINE)


@dataclass(frozen=True)
class PackagedRevisions:
    head: str
    known: frozenset[str]


@cache
def packaged_revisions(script: Path) -> PackagedRevisions:
    """Every revision in the script directory ``script``, read once per process.

    Readiness reads them before it forks its probe child, so the child need not
    do it against a readiness deadline.
    """
    parents: dict[str, str | None] = {}
    for path in sorted((script / "versions").glob("*.py")):
        if path.name.startswith((".#", "__init__")):  # Alembic skips these too.
            continue
        text = path.read_text(encoding="utf-8")
        revisions, down = _REVISION.findall(text), _PARENT.findall(text)
        if len(revisions) != 1 or len(down) != 1 or revisions[0] in parents:
            raise AssetUnavailable("packaged_asset_missing")
        parents[revisions[0]] = down[0] or None
    heads = parents.keys() - parents.values()
    absent = set(parents.values()) - {None, *parents}
    if len(heads) != 1 or absent:
        raise AssetUnavailable("packaged_asset_missing")
    return PackagedRevisions(heads.pop(), frozenset(parents))


def schema_position(packaged: PackagedRevisions, current: str | None) -> SchemaPosition:
    """Compare a database's revision (``None`` when it has none) with the packaged head."""
    if current == packaged.head:
        return "current"
    return "behind" if current is None or current in packaged.known else "newer"
