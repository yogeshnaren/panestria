"""Keep the Build repository small, without deleting anything from it."""

from __future__ import annotations

import re
import shutil
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path

from panestria.fsutil import exclusive_lock
from panestria.verification.candidate import CANDIDATES
from panestria.verification.git_snapshot import SnapshotRejected, protected_git

# Far below the 6,700 at which Git itself tidies a repository, for example after a push. Git would then delete old
# candidates that have no name.
MANY_OBJECTS = 500
# One Build packs at most this much, so that it neither waits long nor fills the disk. Larger objects stay files of
# their own: there are few of them, and packing them saves nothing.
LARGEST_OBJECT = 256 * 1024
AT_ONCE = 4 * 1024 * 1024
FREE_DISK = 1024**3
PAUSE_SECONDS = 24 * 60 * 60


def tidy(repository: Path) -> int:
    """Pack small objects that are files of their own, once there are many of them. Returns how many fewer there are.

    Candidates from before they had names get one first. No object is deleted, only the file of an object that is
    also in a pack.
    """
    git = partial(protected_git, repository)
    if (
        repository.resolve() != repository  # A link, or behind one.
        or git(("rev-parse", "--is-bare-repository")).strip() != b"true"
    ):
        raise SnapshotRejected("invalid_candidate_scope")
    many = len(_small_objects(repository))
    unfinished = repository / "panestria-tidy.unfinished"
    if (
        many < MANY_OBJECTS
        or shutil.disk_usage(repository).free < FREE_DISK
        # A time in the future comes from a wrong clock. It does not count.
        or (unfinished.exists() and 0 <= time.time() - unfinished.stat().st_mtime < PAUSE_SECONDS)
    ):
        return 0
    # A foreground and a background Build can end at the same time. One of them is enough.
    with exclusive_lock(repository / "panestria-tidy.lock"):
        unfinished.touch()  # It stays after a failure, so that not every Build waits for the next one.
        # Fails if an object is missing. Then nothing is changed.
        look = ("fsck", "--connectivity-only", "--unreachable", "--no-reflogs", "--no-progress")
        try:
            found = git(look).decode("ascii")
        except SnapshotRejected as reason:
            if str(reason) == "git_timeout":
                raise
            found = git(look).decode("ascii")  # It can stumble over a candidate that another Build is just adding.
        # It says "dangling" in a repository without any branch.
        commits = re.findall(r"^(?:unreachable|dangling) commit ([0-9a-f]{40})$", found, re.MULTILINE)
        try:
            _name(git, _complete(git, commits))
            git(("pack-refs", "--all"))
        finally:
            _pack(repository, git)
        fewer = many - len(_small_objects(repository))
        if fewer > 0:
            unfinished.unlink()
    return fewer


def _complete(git: Callable[..., bytes], commits: list[str]) -> list[str]:
    """Without the commits that miss an object. With a name, one of them would make every "git gc" fail."""
    if not commits:
        return []
    try:
        git(("fsck", "--connectivity-only", "--no-dangling", "--no-progress", *commits))
    except SnapshotRejected as reason:
        if str(reason) == "git_timeout":
            raise  # That says nothing about the commits.
        if len(commits) == 1:
            return []
        half = len(commits) // 2  # Few of many are broken, so most groups need only one look.
        return _complete(git, commits[:half]) + _complete(git, commits[half:])
    return commits


def _name(git: Callable[..., bytes], commits: list[str]) -> None:
    updates = [f"update {CANDIDATES}{commit} {commit}\n".encode() for commit in commits]
    try:
        git(("update-ref", "--stdin"), input_data=b"".join(updates))
    except SnapshotRejected:
        # A lock that a killed Git left stops all of them. One by one, it only stops its own.
        failed = 0
        for update in updates:
            try:
                git(("update-ref", "--stdin"), input_data=update)
            except SnapshotRejected:
                failed += 1
        if failed:
            raise


def _small_objects(repository: Path) -> list[tuple[str, int]]:
    found = []
    for path in (repository / "objects").glob("[0-9a-f][0-9a-f]/*"):
        if re.fullmatch("[0-9a-f]{38}", path.name) and (size := path.stat().st_size) <= LARGEST_OBJECT:
            found.append((path.parent.name + path.name, size))
    return found


def _pack(repository: Path, git: Callable[..., bytes]) -> None:
    names, total = [], 0
    for name, size in _small_objects(repository):
        total += size
        if total > AT_ONCE:
            break
        names.append(name)
    if not names:
        return
    packs = repository / "objects/pack"
    # Git leaves such a file when it is killed or the disk is full. If a Git command of the owner began to write one
    # in this moment, that command fails, and no object is lost.
    before = set(packs.glob("tmp_*"))
    # Larger contents are only compressed. To look for what they have in common can take minutes.
    command = ("-c", "core.bigFileThreshold=64k", "pack-objects", "--quiet", "--threads=2", str(packs / "pack"))
    try:
        git(command, input_data="\n".join(names).encode())
    finally:
        for path in set(packs.glob("tmp_*")) - before:
            path.unlink(missing_ok=True)
    git(("prune-packed", "--quiet"))


@contextmanager
def tidy_afterwards(repository: Path) -> Iterator[None]:
    """For one Build that ended without an error. It does not fail because the repository stays untidy."""
    yield
    try:
        tidy(repository)
    except Exception:
        pass
