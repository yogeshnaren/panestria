"""E33: a candidate stays for as long as somebody may need it, and the repository stays small."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_git_snapshot import FILES, commit, fill, git

from panestria.verification import repository as build_repository
from panestria.verification.candidate import capture_candidate
from panestria.verification.git_snapshot import SnapshotRejected, materialize
from panestria.verification.repository import tidy, tidy_afterwards


def everything(repository: Path) -> set[bytes]:
    return set(git(repository, "cat-file", "--batch-all-objects", "--batch-check").splitlines())


def single(repository: Path) -> int:
    return int(git(repository, "count-objects").split()[0])


@pytest.fixture(params=["main", None], ids=["with a branch", "without a branch"])
def built(tmp_path: Path, request: pytest.FixtureRequest) -> tuple[Path, str, str]:
    repository = tmp_path.resolve() / "protected.git"
    base = commit(repository, {"a.txt": b"a"})
    if request.param:
        git(repository, "update-ref", "refs/heads/main", base)
    return repository, base, capture_candidate(repository, base, fill(tmp_path / "workspace", FILES))


def test_git_keeps_a_candidate_even_when_somebody_prunes_at_once(built: tuple[Path, str, str], tmp_path: Path) -> None:
    repository, base, candidate = built
    git(repository, "gc", "--quiet", "--prune=now")
    snapshot = materialize(repository, base, candidate, tmp_path / "snapshot")
    assert {name for name, _, _, _ in snapshot.files} == set(FILES)
    branches = git(repository, "for-each-ref", "--format=%(objectname)", "refs/heads").decode().split()
    assert set(branches) <= {base}  # The candidate is on no branch.


def test_tidying_names_older_candidates_and_deletes_no_object(
    built: tuple[Path, str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, base, candidate = built
    git(repository, "update-ref", "-d", f"refs/panestria/candidates/{candidate}")  # As before this change.
    unfinished = git(repository, "hash-object", "-w", "--stdin", data=b"of an interrupted capture").decode().strip()
    before, many = everything(repository), single(repository)

    monkeypatch.setattr(build_repository, "SINGLE_OBJECTS", many + 1)
    assert tidy(repository) is False and single(repository) == many

    monkeypatch.setattr(build_repository, "SINGLE_OBJECTS", many)
    assert tidy(repository) is True and single(repository) == 0
    assert everything(repository) == before and any(line.startswith(unfinished.encode()) for line in before)
    git(repository, "gc", "--quiet", "--prune=now")
    assert materialize(repository, base, candidate, tmp_path / "snapshot").changed_paths
    assert tidy(repository) is False


def test_a_damaged_repository_is_left_alone_and_does_not_fail_the_build(
    built: tuple[Path, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, _, candidate = built
    tree = git(repository, "rev-parse", candidate + "^{tree}").decode().strip()
    (repository / "objects" / tree[:2] / tree[2:]).unlink()
    monkeypatch.setattr(build_repository, "SINGLE_OBJECTS", 1)
    files = {path for path in repository.rglob("*") if path.is_file()}
    with pytest.raises(SnapshotRejected, match="protected_git_failed"):
        tidy(repository)
    with tidy_afterwards(repository):
        pass
    assert {path for path in repository.rglob("*") if path.is_file()} == files


def test_a_build_that_fails_says_why_it_failed(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="the reason"), tidy_afterwards(tmp_path / "missing.git"):
        raise ValueError("the reason")
