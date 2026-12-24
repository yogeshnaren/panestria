"""Keep the Build repository small, without deleting anything from it."""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path

from panestria.verification.candidate import CANDIDATES
from panestria.verification.git_snapshot import SnapshotRejected, protected_git

# Far below the 6,700 at which Git itself tidies a repository, for example after a push. Git would then delete old
# candidates that have no name.
SINGLE_OBJECTS = 500


def tidy(repository: Path) -> bool:
    """Pack objects that are files of their own, once there are many of them. True if it did.

    Candidates from before they had names get one first. No object is deleted, only the file of an object that is
    also in a pack.
    """
    git = partial(protected_git, repository)
    counted = re.match(rb"(\d+) objects", git(("count-objects",)))
    if counted is None:
        raise SnapshotRejected("protected_git_failed")
    if int(counted[1]) < SINGLE_OBJECTS:
        return False
    # Fails if the repository is damaged. Then nothing is changed.
    found = git(("fsck", "--connectivity-only", "--unreachable", "--no-reflogs", "--no-progress")).decode("ascii")
    # It says "dangling" in a repository without any branch.
    commits = re.findall(r"^(?:unreachable|dangling) commit ([0-9a-f]{40})$", found, re.MULTILINE)
    names = "".join(f"update {CANDIDATES}{commit} {commit}\n" for commit in commits)
    git(("update-ref", "--stdin"), input_data=names.encode())
    git(("maintenance", "run", "--quiet", "--task=loose-objects"))
    git(("prune-packed", "--quiet"))
    git(("pack-refs", "--all"))
    return True


@contextmanager
def tidy_afterwards(repository: Path) -> Iterator[None]:
    """For one Build. A foreground and a background Build may do this at the same time.

    A Build that is done does not fail because the repository stays untidy.
    """
    try:
        yield
    finally:
        try:
            tidy(repository)
        except Exception:
            pass
