"""E29: Builds share one copy of a base commit, and none can use a changed one. Deleting never leaves the folder."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from test_git_snapshot import FILES, commit

from panestria.execution.build_files import _delete, attempt_folder, base_copies, build_files
from panestria.verification import git_snapshot
from panestria.verification.git_snapshot import (
    GitSnapshot,
    SnapshotRejected,
    materialize,
    protected_git,
    shared_base,
    verify_snapshot,
)


@pytest.fixture
def base(tmp_path: Path) -> tuple[Path, str, Path]:
    repository = tmp_path.resolve() / "protected.git"
    return repository, commit(repository, FILES, tuple(FILES)[::5]), base_copies(tmp_path.resolve())


def facts(snapshot: GitSnapshot) -> tuple[object, ...]:
    return snapshot.tree, snapshot.manifest_sha256, snapshot.changed_paths, snapshot.files


def test_the_shared_copy_is_made_once_and_equals_a_new_one(base: tuple[Path, str, Path], tmp_path: Path) -> None:
    repository, name, copies = base
    own = materialize(repository, name, name, tmp_path / "own")
    first = shared_base(repository, name, copies)
    made = {path: path.stat().st_ino for path in first.directory.rglob("*")}
    second = shared_base(repository, name, copies)
    assert facts(first) == facts(second) == facts(own) and first.directory == second.directory == copies / name
    verify_snapshot(second)
    assert {path: path.stat().st_ino for path in second.directory.rglob("*")} == made
    assert {path.name for path in copies.iterdir()} == {name, "lock"}


def change(path: Path) -> None:
    path.chmod(0o600)
    path.write_bytes(path.read_bytes().swapcase() + b"x")


def same_length(path: Path) -> None:
    path.chmod(0o600)
    path.write_bytes(b"\0" * path.stat().st_size)


def link(path: Path) -> None:
    content = path.with_name("elsewhere")
    path.rename(content)
    path.symlink_to(content)


DAMAGES: dict[str, Callable[[Path], object]] = {
    "changed": change,
    "zeros, as after a power cut": same_length,
    "missing": Path.unlink,
    "another file": lambda path: path.with_name("new.txt").write_bytes(b""),
    "a link": link,
    "a second name": lambda path: path.with_name("hard").hardlink_to(path),
    "a second name elsewhere": lambda path: (path.parents[1] / "hard").hardlink_to(path),
    "unreadable": lambda path: path.chmod(0),
    "a folder instead": lambda path: (path.unlink(), path.mkdir(), (path / "inside").touch()),
}


@pytest.mark.requires_nonroot
@pytest.mark.parametrize("damage", DAMAGES.values(), ids=DAMAGES.keys())
def test_a_copy_that_differs_from_git_is_never_used(
    base: tuple[Path, str, Path], damage: Callable[[Path], object]
) -> None:
    repository, name, copies = base
    first = shared_base(repository, name, copies)
    used = first.directory.stat().st_ino
    damage(first.directory / "no newline at the end.txt")
    second = shared_base(repository, name, copies)
    assert facts(second) == facts(first) and second.directory == first.directory
    assert second.directory.stat().st_ino != used
    verify_snapshot(second)
    for path, content in FILES.items():
        assert (second.directory / path).read_bytes() == content


def test_a_link_in_place_of_the_copy_is_replaced(base: tuple[Path, str, Path], tmp_path: Path) -> None:
    repository, name, copies = base
    elsewhere = shared_base(repository, name, copies).directory.rename(tmp_path / "elsewhere")
    (copies / name).symlink_to(elsewhere)
    assert not shared_base(repository, name, copies).directory.is_symlink() and elsewhere.is_dir()


def test_workers_that_ask_at_the_same_time_get_the_same_copy(
    base: tuple[Path, str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, name, copies = base
    made = []

    def counted(*args: object, **options: object) -> GitSnapshot:
        made.append(1)
        return materialize(*args, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(git_snapshot, "materialize", counted)

    def use(_: int) -> None:
        verify_snapshot(shared_base(repository, name, copies))

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(use, range(24)))
    assert made == [1]


def test_a_database_that_does_not_answer_is_the_builds_to_report(tmp_path: Path) -> None:
    """Asking for the time is only for the cleaning up. Afterwards nothing is deleted without the database."""

    def gone() -> psycopg.Connection[Any]:
        raise psycopg.OperationalError("the database is not here")

    repository = tmp_path.resolve() / "protected.git"
    protected_git(repository, ("update-ref", "refs/heads/main", commit(repository, FILES)))
    settings: Any = SimpleNamespace(root=tmp_path, repository=repository)
    folder = attempt_folder(tmp_path, str(uuid4()))
    with pytest.raises(ZeroDivisionError), build_files(settings, gone):
        raise ZeroDivisionError  # The Build's own error is the one that is seen.
    done = []
    with build_files(settings, gone):
        done.append(True)
    assert done and folder.is_dir()


def test_a_commit_that_git_does_not_have_leaves_nothing(base: tuple[Path, str, Path]) -> None:
    repository, _, copies = base
    for name in ("ab" * 20, "main", "../" + "a" * 37):
        with pytest.raises(SnapshotRejected):
            shared_base(repository, name, copies)
    assert list(copies.iterdir()) == []


@pytest.mark.requires_nonroot
def test_deleting_a_folder_follows_no_link_and_needs_no_permission(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o500)
    (outside.parent / "kept.txt").write_text("kept")
    folder = attempt_folder(tmp_path.resolve(), str(uuid4()))
    closed = folder / "work/closed/deeper"
    closed.mkdir(parents=True)
    (closed / "file").touch()
    (folder / "work/link").symlink_to(outside)
    (folder / "work/file link").symlink_to(tmp_path / "kept.txt")
    for path in (closed, closed.parent, folder / "work"):
        path.chmod(0)
    _delete(folder)
    assert not folder.exists() and (tmp_path / "kept.txt").read_text() == "kept"
    assert outside.stat().st_mode & 0o777 == 0o500
    link_to_folder = folder.parent / "link"
    link_to_folder.symlink_to(outside)
    _delete(link_to_folder)
    assert outside.is_dir() and not link_to_folder.is_symlink()


def test_an_attempt_has_a_private_folder_that_only_its_id_can_name(tmp_path: Path) -> None:
    folder = attempt_folder(tmp_path.resolve(), str(uuid4()))
    assert folder.stat().st_mode & 0o777 == 0o700 == folder.parent.stat().st_mode & 0o777
    for name in ("", "..", "../../elsewhere", "/tmp/elsewhere"):
        with pytest.raises(ValueError):
            attempt_folder(tmp_path.resolve(), name)
