"""E33: a candidate stays for as long as somebody may need it, and the repository stays small."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from test_git_snapshot import FILES, commit, fill, git

from panestria.fsutil import exclusive_lock
from panestria.verification import repository as build_repository
from panestria.verification.candidate import capture_candidate
from panestria.verification.git_snapshot import SnapshotRejected, materialize, protected_git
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
    git(repository, "config", "core.logAllRefUpdates", "always")  # An old name in a log does not protect it for good.
    git(repository, "update-ref", "refs/heads/dropped", candidate)
    git(repository, "update-ref", "refs/heads/dropped", base)
    unfinished = git(repository, "hash-object", "-w", "--stdin", data=b"of an interrupted capture").decode().strip()
    before, many = everything(repository), single(repository)

    monkeypatch.setattr(build_repository, "MANY_OBJECTS", many + 1)
    assert tidy(repository) == 0 and single(repository) == many

    monkeypatch.setattr(build_repository, "MANY_OBJECTS", many)
    assert tidy(repository) == many and single(repository) == 0
    assert everything(repository) == before and any(line.startswith(unfinished.encode()) for line in before)
    names = [path for path in (repository / "refs/panestria").rglob("*") if path.is_file()]
    assert names == [] and candidate in (repository / "packed-refs").read_text()  # All names are in one file.
    git(repository, "reflog", "expire", "--expire=now", "--expire-unreachable=now", "--all")
    git(repository, "gc", "--quiet", "--prune=now")
    assert materialize(repository, base, candidate, tmp_path / "snapshot").changed_paths
    assert tidy(repository) == 0


def test_one_build_packs_a_bounded_amount_and_leaves_large_files_alone(
    built: tuple[Path, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, _, _ = built
    small = single(repository)
    git(repository, "hash-object", "-w", "--stdin", data=os.urandom(5000))
    monkeypatch.setattr(build_repository, "MANY_OBJECTS", 2)
    monkeypatch.setattr(build_repository, "LARGEST_OBJECT", 4000)
    monkeypatch.setattr(build_repository, "AT_ONCE", 1500)
    first = tidy(repository)
    assert 0 < first < small and single(repository) == small + 1 - first
    while tidy(repository):
        pass
    assert single(repository) in (1, 2)  # The large file, and perhaps one that is not "many".


def test_nothing_is_tidied_while_another_build_does_or_when_the_disk_is_nearly_full(
    built: tuple[Path, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, _, _ = built
    monkeypatch.setattr(build_repository, "MANY_OBJECTS", 1)
    before = single(repository)
    with exclusive_lock(repository / "panestria-tidy.lock"), tidy_afterwards(repository):
        pass
    assert single(repository) == before
    monkeypatch.setattr(build_repository, "FREE_DISK", 1 << 62)
    assert tidy(repository) == 0 and single(repository) == before


def test_a_pack_that_git_could_not_finish_does_not_stay(
    built: tuple[Path, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, _, _ = built
    monkeypatch.setattr(build_repository, "MANY_OBJECTS", 1)
    packs, many = repository / "objects/pack", single(repository)
    (packs / "tmp_pack_other").write_bytes(b"of another program")
    # As left by a killed "git maintenance", with which this stopped for good and without an error.
    (repository / "objects/maintenance.lock").touch()

    def killed(repository: Path, args: tuple[str, ...], **options: object) -> bytes:
        if "pack-objects" in args:
            (packs / "tmp_pack_mine").write_bytes(b"half")
            raise SnapshotRejected("git_timeout")
        return protected_git(repository, args, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(build_repository, "protected_git", killed)
    with pytest.raises(SnapshotRejected, match="git_timeout"):
        tidy(repository)
    assert [path.name for path in packs.glob("tmp_*")] == ["tmp_pack_other"] and single(repository) == many
    monkeypatch.setattr(build_repository, "protected_git", protected_git)
    unfinished = repository / "panestria-tidy.unfinished"
    for hours in (0, 23.9):  # Not every Build waits for the next failure.
        os.utime(unfinished, (time.time() - hours * 3600,) * 2)
        assert tidy(repository) == 0
    os.utime(unfinished, (time.time() + 3600,) * 2)  # The computer's clock was wrong.
    assert tidy(repository) == many and single(repository) == 0
    assert not unfinished.exists()


@pytest.mark.parametrize("problem", ["protected_git_failed", "git_timeout"])
def test_a_second_look_when_another_build_adds_its_candidate_meanwhile(
    built: tuple[Path, str, str], monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    repository, _, _ = built
    monkeypatch.setattr(build_repository, "MANY_OBJECTS", 1)
    looks = []

    def stumbles(repository: Path, args: tuple[str, ...], **options: object) -> bytes:
        if args[0] == "fsck":
            looks.append(args)
            if len(looks) == 1:
                raise SnapshotRejected(problem)
        return protected_git(repository, args, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(build_repository, "protected_git", stumbles)
    if problem == "git_timeout":  # Another ten seconds would not help.
        with pytest.raises(SnapshotRejected, match="git_timeout"):
            tidy(repository)
        assert len(looks) == 1
    else:
        assert tidy(repository) > 0 and len(looks) == 2


def a_day_later(repository: Path) -> None:
    yesterday = time.time() - 24 * 60 * 60 - 1
    os.utime(repository / "panestria-tidy.unfinished", (yesterday, yesterday))


@pytest.mark.requires_nonroot
def test_it_pauses_too_when_nothing_became_less(built: tuple[Path, str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    repository, _, _ = built
    monkeypatch.setattr(build_repository, "MANY_OBJECTS", 1)
    folders = list((repository / "objects").glob("[0-9a-f][0-9a-f]"))
    for folder in folders:
        folder.chmod(0o500)  # As if "sudo git" had made them.
    assert tidy(repository) == 0
    packs = set((repository / "objects/pack").iterdir())
    assert packs and tidy(repository) == 0 and set((repository / "objects/pack").iterdir()) == packs
    for folder in folders:
        folder.chmod(0o700)
    a_day_later(repository)
    assert tidy(repository) > 0 and single(repository) == 0


def test_large_contents_are_not_compared_with_each_other(
    built: tuple[Path, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """They can be small on the disk. Sixty tables of 1 MB took more than the ten seconds that Git has."""
    repository, _, _ = built
    monkeypatch.setattr(build_repository, "MANY_OBJECTS", 1)
    names = {}
    for size in (1_000, 40_000):  # Lines of 5 bytes.
        lines = [f"{line % 9973:04}" for line in range(size)]
        for change in range(2):
            lines[change] = "here"
            content = "\n".join(lines).encode()
            names[git(repository, "hash-object", "-w", "--stdin", data=content).decode().strip()] = size
    assert tidy(repository) > 0
    listing = git(repository, "verify-pack", "-v", *map(str, (repository / "objects/pack").glob("*.idx"))).decode()
    deltas = [names[line.split()[0]] for line in listing.splitlines() if line[:40] in names and len(line.split()) == 7]
    assert deltas == [1_000]


def test_a_name_that_cannot_be_written_stops_neither_the_others_nor_the_packing(
    built: tuple[Path, str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, base, candidate = built
    other = capture_candidate(repository, base, fill(tmp_path / "other", {"b.txt": b"b"}))
    monkeypatch.setattr(build_repository, "MANY_OBJECTS", 1)
    name = repository / "refs/panestria/candidates" / candidate
    name.rename(name.with_suffix(".lock"))  # As left by a killed Git.
    name.with_name(other).unlink()
    with pytest.raises(SnapshotRejected, match="protected_git_failed"):
        tidy(repository)
    named = git(repository, "for-each-ref", "--format=%(refname:lstrip=-1)", "refs/panestria").decode().split()
    assert named == [other] and single(repository) == 0


def test_the_repository_of_somebody_else_is_never_changed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(build_repository, "MANY_OBJECTS", 1)
    home = tmp_path.resolve()
    commit(home / "bare.git", FILES)
    commit(home / "project.git", FILES)
    git(home / "project.git", "config", "core.bare", "false")
    (home / "link.git").symlink_to(home / "bare.git")
    (home / "folder").symlink_to(home)
    files = {path for path in home.rglob("*") if path.is_file()}
    for repository in ("link.git", "folder/bare.git", "project.git"):
        with pytest.raises(SnapshotRejected, match="invalid_candidate_scope"):
            tidy(home / repository)
    assert {path for path in home.rglob("*") if path.is_file()} == files


def test_an_older_candidate_that_misses_an_object_gets_no_name(
    built: tuple[Path, str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With one, "git gc" would fail from then on."""
    repository, base, candidate = built
    broken = capture_candidate(repository, base, fill(tmp_path / "broken", {"b.txt": b"b"}))
    for name in (candidate, broken):  # As before candidates had names.
        git(repository, "update-ref", "-d", f"refs/panestria/candidates/{name}")
    lost = git(repository, "rev-parse", broken + ":b.txt").decode().strip()
    (repository / "objects" / lost[:2] / lost[2:]).unlink()
    monkeypatch.setattr(build_repository, "MANY_OBJECTS", 1)
    assert tidy(repository) > 0 and single(repository) == 0
    named = git(repository, "for-each-ref", "--format=%(refname:lstrip=-1)", "refs/panestria").decode().split()
    assert named == [candidate]
    git(repository, "gc", "--quiet")
    assert git(repository, "cat-file", "-t", broken).strip() == b"commit"


def test_few_broken_candidates_among_many_cost_few_looks(
    built: tuple[Path, str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, base, _ = built
    made = [
        capture_candidate(repository, base, fill(tmp_path / str(number), {"b.txt": b"%d" % number}))
        for number in range(32)
    ]
    for name in git(repository, "for-each-ref", "--format=%(refname)", "refs/panestria").decode().split():
        git(repository, "update-ref", "-d", name)
    broken = {made[5], made[20]}
    for commit_id in broken:
        lost = git(repository, "rev-parse", commit_id + ":b.txt").decode().strip()
        (repository / "objects" / lost[:2] / lost[2:]).unlink()
    looks = []

    def counted(repository: Path, args: tuple[str, ...], **options: object) -> bytes:
        looks.append(args[0])
        return protected_git(repository, args, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(build_repository, "MANY_OBJECTS", 1)
    monkeypatch.setattr(build_repository, "protected_git", counted)
    assert tidy(repository) > 0
    named = git(repository, "for-each-ref", "--format=%(refname:lstrip=-1)", "refs/panestria").decode().split()
    assert set(made) - set(named) == broken and base not in named
    assert looks.count("fsck") < 25  # Not one for each of them.


def test_a_git_that_is_too_slow_says_nothing_about_a_candidate(
    built: tuple[Path, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, _, candidate = built
    git(repository, "update-ref", "-d", f"refs/panestria/candidates/{candidate}")

    def slow(repository: Path, args: tuple[str, ...], **options: object) -> bytes:
        if args[0] == "fsck" and candidate in args:
            raise SnapshotRejected("git_timeout")
        return protected_git(repository, args, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(build_repository, "MANY_OBJECTS", 1)
    monkeypatch.setattr(build_repository, "protected_git", slow)
    with pytest.raises(SnapshotRejected, match="git_timeout"):
        tidy(repository)
    assert (repository / "panestria-tidy.unfinished").exists()  # The next attempt is a day later.


def test_a_damaged_repository_is_left_alone_and_does_not_fail_the_build(
    built: tuple[Path, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, _, candidate = built
    tree = git(repository, "rev-parse", candidate + "^{tree}").decode().strip()
    (repository / "objects" / tree[:2] / tree[2:]).unlink()
    monkeypatch.setattr(build_repository, "MANY_OBJECTS", 1)
    for name in ("lock", "unfinished"):
        (repository / f"panestria-tidy.{name}").touch(0o600)
    a_day_later(repository)
    files = {path for path in repository.rglob("*") if path.is_file()}
    with pytest.raises(SnapshotRejected, match="protected_git_failed"):
        tidy(repository)
    a_day_later(repository)
    with tidy_afterwards(repository):
        pass
    assert {path for path in repository.rglob("*") if path.is_file()} == files


def test_a_build_that_fails_says_why_and_tidies_nothing(
    built: tuple[Path, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(build_repository, "MANY_OBJECTS", 1)
    before = single(built[0])
    for reason in (ValueError, KeyboardInterrupt):
        with pytest.raises(reason), tidy_afterwards(built[0]):
            raise reason
    assert single(built[0]) == before
