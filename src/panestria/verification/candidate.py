"""Freeze stopped worker bytes into protected Git objects without using its Git.

No branch is changed here. The candidate only gets a name of its own, so that
Git keeps it. Independent verification and exact protected-ref approval are
separate. Call only after the worker container has been reaped.
"""

from __future__ import annotations

import os
import re
import stat
import tempfile
from functools import partial
from pathlib import Path

from panestria.verification.git_snapshot import SnapshotRejected, _safe_path, protected_git

# Git deletes a commit without a name, two weeks after it was made or at once, whenever somebody tidies or prunes the
# repository. The evidence, an open review and the merge need the candidate for longer.
CANDIDATES = "refs/panestria/candidates/"


def _walk_error(_error: OSError) -> None:
    raise SnapshotRejected("candidate_capture_unavailable")


def _object_names(output: bytes, expected: int) -> list[str] | None:
    names = output.decode("ascii", "replace").splitlines()
    valid = len(names) == expected and all(re.fullmatch(r"[0-9a-f]{40}", name) for name in names)
    return names if valid else None


def capture_candidate(repository: Path, base: str, workspace: Path, *, deadline: float | None = None) -> str:
    git = partial(protected_git, repository, deadline=deadline)
    if (
        not re.fullmatch(r"[0-9a-f]{40}", base)
        or repository.is_symlink()
        or not repository.is_dir()
        or workspace.is_symlink()
        or not workspace.is_absolute()
        or workspace.resolve() != workspace
        or not workspace.is_dir()
        or workspace.is_relative_to(repository)
        or repository.is_relative_to(workspace)
    ):
        raise SnapshotRejected("invalid_candidate_scope")
    if git(("rev-parse", "--is-bare-repository")).strip() != b"true":
        raise SnapshotRejected("candidate_repository_not_bare")
    git(("cat-file", "-e", base + "^{commit}"))
    # Snapshot bytes first. The object importer never runs in the workspace,
    # never reads .git/config or .gitattributes, and never runs worker tests.
    files: list[tuple[str, bytes, str]] = []
    total = entries = 0
    try:
        for parent, directories, names, directory_fd in os.fwalk(workspace, follow_symlinks=False, onerror=_walk_error):
            entries += len(directories) + len(names)
            if entries > 4000:
                raise SnapshotRejected("candidate_entry_limit")
            relative = Path(parent).relative_to(workspace)
            for name in directories:
                _safe_path((relative / name).as_posix().encode())
                if not stat.S_ISDIR(os.stat(name, dir_fd=directory_fd, follow_symlinks=False).st_mode):
                    raise SnapshotRejected("unsupported_candidate_entry")
            for name in names:
                path = _safe_path((relative / name).as_posix().encode())
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
                try:
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise SnapshotRejected("unsupported_candidate_entry")
                    total += info.st_size
                    if info.st_size > 8 * 1024 * 1024 or total > 32 * 1024 * 1024 or len(files) >= 2000:
                        raise SnapshotRejected("candidate_size_limit")
                    with os.fdopen(fd, "rb", closefd=False) as stream:
                        raw = stream.read(info.st_size + 1)
                    current = os.fstat(fd)
                    fields = ("st_dev", "st_ino", "st_mode", "st_nlink", "st_size", "st_mtime_ns", "st_ctime_ns")
                    if len(raw) != info.st_size or any(
                        getattr(current, field) != getattr(info, field) for field in fields
                    ):
                        raise SnapshotRejected("candidate_changed_during_capture")
                    files.append((path, raw, "100755" if info.st_mode & 0o111 else "100644"))
                finally:
                    os.close(fd)
    except (OSError, UnicodeError):
        raise SnapshotRejected("candidate_capture_unavailable") from None
    files.sort()
    try:
        # Git reads private copies, because the workspace may still change. It names and stores
        # all of them in one process, and leaves out what the repository already has.
        with tempfile.TemporaryDirectory(prefix="panestria-candidate-") as copies:
            for number, (_, raw, _) in enumerate(files):
                Path(copies, str(number)).write_bytes(raw)
            paths = b"".join(os.fsencode(f"{copies}/{number}\n") for number in range(len(files)))
            # Git gets a name with each file, so without --no-filters it could run a command that the
            # repository's own settings name for such files.
            stored = git(("hash-object", "-w", "--no-filters", "--stdin-paths"), input_data=paths)
    except OSError:
        raise SnapshotRejected("candidate_capture_unavailable") from None
    blobs = _object_names(stored, len(files))
    if blobs is None:
        raise SnapshotRejected("invalid_candidate_object")
    trees: dict[str, list[tuple[str, str, str, str]]] = {"": []}
    for (path, _, mode), oid in zip(files, blobs, strict=True):
        file_path = Path(path)
        parent = "" if file_path.parent.as_posix() == "." else file_path.parent.as_posix()
        trees.setdefault(parent, []).append((mode, "blob", oid, file_path.name))
        while parent:
            trees.setdefault(parent, [])
            parent = "" if Path(parent).parent.as_posix() == "." else Path(parent).parent.as_posix()
    # Deepest directories first, then their parent entries, with one process per level. Git mktree
    # validates object kinds/modes; no index, checkout, hooks, filters or host shell exists.
    levels: dict[int, list[str]] = {}
    for directory in sorted(trees):
        levels.setdefault(len(Path(directory).parts), []).append(directory)
    tree = ""
    for _, level in sorted(levels.items(), reverse=True):
        # An empty entry ends each directory.
        listing = b"".join(
            b"".join(f"{mode} {kind} {oid}\t{name}".encode() + b"\0" for mode, kind, oid, name in trees[directory])
            + b"\0"
            for directory in level
        )
        made = _object_names(git(("mktree", "-z", "--batch"), input_data=listing), len(level))
        if made is None:
            raise SnapshotRejected("invalid_candidate_tree")
        for directory, tree in zip(level, made, strict=True):
            if directory:
                directory_path = Path(directory)
                parent = "" if directory_path.parent.as_posix() == "." else directory_path.parent.as_posix()
                trees[parent].append(("040000", "tree", tree, directory_path.name))
    candidate = (
        git(
            (
                "-c",
                "user.name=Panestria worker candidate",
                "-c",
                "user.email=worker@panestria.invalid",
                "commit-tree",
                tree,
                "-p",
                base,
                "-m",
                "Build candidate awaiting independent verification",
            ),
        )
        .decode()
        .strip()
    )
    if not re.fullmatch(r"[0-9a-f]{40}", candidate):
        raise SnapshotRejected("invalid_candidate_commit")
    git(("update-ref", CANDIDATES + candidate, candidate))
    return candidate
