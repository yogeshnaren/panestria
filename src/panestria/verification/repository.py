"""Keep the Build repository small, without deleting anything from it."""

from __future__ import annotations

import re
import shutil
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
AT_ONCE = 8 * 1024 * 1024
FREE_DISK = 1024**3


def tidy(repository: Path) -> int:
    """Pack small objects that are files of their own, once there are many of them. Returns how many it packed.

    Candidates from before they had names get one first. No object is deleted, only the file of an object that is
    also in a pack.
    """
    git = partial(protected_git, repository)
    if (
        repository.resolve() != repository  # A link, or behind one.
        or git(("rev-parse", "--is-bare-repository")).strip() != b"true"
    ):
        raise SnapshotRejected("build_repository_scope_mismatch")
    if len(_small_objects(repository)) < MANY_OBJECTS or shutil.disk_usage(repository).free < FREE_DISK:
        return 0
    # A foreground and a background Build can end at the same time. One of them is enough.
    with exclusive_lock(repository / "panestria-tidy.lock"):
        return _tidy(repository, git)


def _tidy(repository: Path, git: Callable[..., bytes]) -> int:
    # Fails if an object is missing. Then nothing is changed.
    found = git(("fsck", "--connectivity-only", "--unreachable", "--no-reflogs", "--no-progress")).decode("ascii")
    # It says "dangling" in a repository without any branch.
    commits = re.findall(r"^(?:unreachable|dangling) commit ([0-9a-f]{40})$", found, re.MULTILINE)
    names = "".join(f"update {CANDIDATES}{commit} {commit}\n" for commit in commits)
    try:
        git(("update-ref", "--stdin"), input_data=names.encode())
        git(("pack-refs", "--all"))
    finally:
        # Not with "git maintenance": when it is killed, it leaves a lock that stops it for good without an error.
        packed = _pack(repository, git)
    return packed


def _small_objects(repository: Path) -> list[tuple[str, int]]:
    found = []
    for path in (repository / "objects").glob("[0-9a-f][0-9a-f]/*"):
        if re.fullmatch("[0-9a-f]{38}", path.name) and (size := path.stat().st_size) <= LARGEST_OBJECT:
            found.append((path.parent.name + path.name, size))
    return found


def _pack(repository: Path, git: Callable[..., bytes]) -> int:
    names, total = [], 0
    for name, size in _small_objects(repository):
        total += size
        if total > AT_ONCE:
            break
        names.append(name)
    packs = repository / "objects/pack"
    # Git leaves such a file when it is killed or the disk is full. If a Git command of the owner began to write one
    # in this moment, that command fails, and no object is lost.
    before = set(packs.glob("tmp_*"))
    try:
        git(("pack-objects", "--quiet", "--threads=2", str(packs / "pack")), input_data="\n".join(names).encode())
    finally:
        for path in set(packs.glob("tmp_*")) - before:
            path.unlink(missing_ok=True)
    git(("prune-packed", "--quiet"))
    return len(names)


@contextmanager
def tidy_afterwards(repository: Path) -> Iterator[None]:
    """For one Build that ended without an error. It does not fail because the repository stays untidy."""
    yield
    try:
        tidy(repository)
    except Exception:
        pass
