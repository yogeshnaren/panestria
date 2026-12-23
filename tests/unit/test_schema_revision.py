"""The revisions read from the text of the migration files are the ones that Alembic loads."""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic.script import ScriptDirectory

from panestria.assets import AssetUnavailable, migrations
from panestria.cli.db import _alembic
from panestria.schema_revision import packaged_revisions, schema_position


def test_the_packaged_revisions_equal_the_ones_of_alembic() -> None:
    script = ScriptDirectory.from_config(_alembic())
    packaged = packaged_revisions(migrations())
    assert packaged.head == script.get_current_head()
    assert packaged.known == {revision.revision for revision in script.walk_revisions()}


def test_a_database_is_behind_current_or_newer() -> None:
    packaged = packaged_revisions(migrations())
    assert schema_position(packaged, packaged.head) == "current"
    assert {schema_position(packaged, known) for known in packaged.known - {packaged.head}} == {"behind"}
    assert schema_position(packaged, None) == "behind"
    # Alembic would take a part of a revision for the whole. The database always holds the whole.
    for unknown in ("9999_from_a_newer_release", packaged.head[:4], "head", ""):
        assert schema_position(packaged, unknown) == "newer"


FIRST = 'revision = "0001_first"\ndown_revision = None\n'
SECOND = 'revision: str = "0002_second"\ndown_revision: str | None = "0001_first"\n'


@pytest.mark.parametrize(
    ("files", "head"),
    [
        ([FIRST, SECOND], "0002_second"),
        ([FIRST.replace('"', "'"), SECOND], "0002_second"),
        ([], None),
        ([SECOND.replace("0001_first", "0003_not_here"), FIRST], None),  # Two heads.
        ([FIRST, 'revision = "0002_second"\ndown_revision = ("0001_first", "0001_other")\n'], None),  # A merge.
        ([FIRST, "# no revision\n"], None),
    ],
)
def test_only_one_line_of_revisions_is_accepted(tmp_path: Path, files: list[str], head: str | None) -> None:
    (tmp_path / "versions").mkdir()
    for number, text in enumerate(files):
        (tmp_path / "versions" / f"{number}.py").write_text(f'"""revision = "not this one"."""\n\n{text}')
    if head is None:
        with pytest.raises(AssetUnavailable, match="packaged_asset_missing"):
            packaged_revisions(tmp_path)
    else:
        assert packaged_revisions(tmp_path).head == head
