"""Materialize an exact protected Git tree without checkout hooks, filters or .git."""

from __future__ import annotations

import hashlib
import json
import os
import re
import selectors
import signal
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path, PurePosixPath
from uuid import uuid4

from panestria.contracts.private_paths import folded_name
from panestria.fsutil import waiting_lock

# The largest file in a snapshot, and the most content that one `git cat-file` returns.
MAX_FILE_BYTES = 8 * 1024 * 1024


class SnapshotRejected(Exception):
    """The message is a fixed reason, never content or a path."""

    @property
    def code(self) -> str:
        return str(self)


@dataclass(frozen=True)
class GitSnapshot:
    directory: Path
    tree: str
    manifest_sha256: str
    changed_paths: tuple[str, ...]
    files: tuple[tuple[str, str, int, str], ...]


def protected_git(
    repository: Path,
    args: tuple[str, ...],
    *,
    limit: int = 4 * 1024 * 1024,
    input_data: bytes | None = None,
    deadline: float | None = None,
) -> bytes:
    if input_data is not None and (type(input_data) is not bytes or len(input_data) > 8 * 1024 * 1024):
        raise SnapshotRejected("git_input_limit")
    deadline = min(time.monotonic() + 10, deadline) if deadline is not None else time.monotonic() + 10
    if deadline <= time.monotonic():
        raise SnapshotRejected("git_timeout")
    env = {
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "HOME": str(repository.parent),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_ALLOW_PROTOCOL": "file",
    }
    # A private seekable input avoids pipe deadlocks and never exposes candidate
    # bytes as argv, shell syntax, filters or repository-owned commands.
    with tempfile.TemporaryFile() as source:
        if input_data is not None:
            source.write(input_data)
            source.seek(0)
        process = subprocess.Popen(
            (
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.fsmonitor=false",
                "--git-dir",
                str(repository),
                *args,
            ),
            env=env,
            stdin=source if input_data is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    assert process.stdout is not None and process.stderr is not None
    output = bytearray()
    total = 0
    with selectors.DefaultSelector() as selector:
        for stream in (process.stdout, process.stderr):
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, selectors.EVENT_READ, stream is process.stdout)
        try:
            while selector.get_map():
                if time.monotonic() >= deadline:
                    raise SnapshotRejected("git_timeout")
                for key, _ in selector.select(min(0.05, deadline - time.monotonic())):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    total += len(chunk)
                    if total > limit:
                        raise SnapshotRejected("git_output_limit")
                    if key.data:
                        output.extend(chunk)
            process.wait(timeout=max(0.001, deadline - time.monotonic()))
            if process.returncode:
                raise SnapshotRejected("protected_git_failed")
            return bytes(output)
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=2)
            process.stdout.close()
            process.stderr.close()


def _safe_path(raw: bytes) -> str:
    try:
        name = raw.decode("utf-8")
    except UnicodeError:
        raise SnapshotRejected("unsupported_path_encoding") from None
    path = PurePosixPath(name)
    folded = [folded_name(part) for part in path.parts]
    if (
        not name
        or path.is_absolute()
        or path.as_posix() != name
        or any(part in {".", ".."} for part in path.parts)
        or any(part in {".git", ".ssh", ".aws", ".claude", "secrets"} or part.startswith(".env") for part in folded)
        or any(ord(character) < 32 for character in name)
        or "\\" in name
        or (folded and folded[-1] == ".mcp.json")
    ):
        raise SnapshotRejected("unsafe_candidate_path")
    return name


def _contents(git: Callable[..., bytes], records: list[tuple[str, str, int, str]]) -> Iterator[bytes]:
    """Every blob of ``records``, in order, read with one git process for each 8 MiB.

    Reading everything at once would hold up to 32 MiB in memory. Each blob must have the kind
    and the size that the listing gave, and its content must belong to its name. A damaged
    object can therefore not shift the rest of the reply into another file.
    """
    start = 0
    while start < len(records):
        end, size = start, 0
        while end < len(records) and (end == start or size + records[end][2] <= MAX_FILE_BYTES):
            size += records[end][2]
            end += 1
        batch = records[start:end]
        start = end
        request = "".join(f"{oid}\n" for _, oid, _, _ in batch).encode()
        # Each blob follows a line "<name> blob <size>" and ends with a line feed.
        reply = git(("cat-file", "--batch"), input_data=request, limit=size + 64 * len(batch) + 1024)
        position = 0
        for _, oid, count, _ in batch:
            header, _, _ = reply[position : position + 64].partition(b"\n")
            if header == f"{oid} missing".encode():
                raise SnapshotRejected("protected_git_failed")
            if header != f"{oid} blob {count}".encode():
                raise SnapshotRejected("blob_size_mismatch")
            position += len(header) + 1
            content = reply[position : position + count]
            position += count + 1
            if len(content) != count or _blob(content) != oid:
                raise SnapshotRejected("protected_git_failed")
            yield content
        if position != len(reply):
            raise SnapshotRejected("blob_size_mismatch")
        del reply  # Before the next part is read.


def materialize(
    repository: Path, base: str, candidate: str, directory: Path, *, deadline: float | None = None
) -> GitSnapshot:
    git = partial(protected_git, repository, deadline=deadline)
    if directory.exists() or directory.is_symlink():
        raise SnapshotRejected("invalid_snapshot_scope")
    tree, changed, records = _commit(git, repository, base, candidate)
    directory.mkdir(parents=True, mode=0o700)
    return _snapshot(directory, tree, changed, records, _written(directory, records, _contents(git, records)))


def shared_base(repository: Path, base: str, copies: Path, *, deadline: float | None = None) -> GitSnapshot:
    """The one copy of the commit ``base`` in the folder ``copies``. Many Builds use it, and none may change it.

    Each use compares all names and contents with Git first. A copy that differs is replaced.
    """
    git = partial(protected_git, repository, deadline=deadline)
    tree, changed, records = _commit(git, repository, base, base)
    directory = copies / base
    with waiting_lock(copies / "lock"):  # Two workers of one plan ask at the same time.
        try:
            if not directory.is_dir() or directory.is_symlink() or _names(directory) != [each[0] for each in records]:
                raise SnapshotRejected("snapshot_changed")
            return _snapshot(directory, tree, changed, records, _read(directory, records))
        except (SnapshotRejected, OSError):
            pass
        fresh = materialize(repository, base, base, copies / str(uuid4()), deadline=deadline)
        if directory.exists() or directory.is_symlink():
            directory.rename(copies / str(uuid4()))
        fresh.directory.rename(directory)
        return replace(fresh, directory=directory)


def _commit(
    git: Callable[..., bytes], repository: Path, base: str, candidate: str
) -> tuple[str, tuple[str, ...], list[tuple[str, str, int, str]]]:
    """The tree, the paths that differ from ``base``, and each file's name, blob, size and mode, in order."""
    if not all(re.fullmatch(r"[0-9a-f]{40}", value) for value in (base, candidate)):
        raise SnapshotRejected("invalid_git_identity")
    if repository.is_symlink() or not repository.is_dir():
        raise SnapshotRejected("invalid_snapshot_scope")
    if git(("rev-parse", "--is-bare-repository")).strip() != b"true":
        raise SnapshotRejected("candidate_repository_not_bare")
    git(("merge-base", "--is-ancestor", base, candidate))
    tree = git(("rev-parse", "--verify", candidate + "^{tree}")).decode().strip()
    if not re.fullmatch(r"[0-9a-f]{40}", tree):
        raise SnapshotRejected("invalid_git_tree")
    changed = tuple(
        sorted(
            _safe_path(name)
            for name in git(
                ("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z", base, candidate),
            ).split(b"\0")
            if name
        )
    )
    records: list[tuple[str, str, int, str]] = []
    size = 0
    listing = git(("ls-tree", "-r", "-l", "-z", candidate))
    for entry in listing.split(b"\0"):
        if not entry:
            continue
        header, raw_name = entry.split(b"\t", 1)
        mode, kind, oid, raw_size = header.split()
        name = _safe_path(raw_name)
        if (
            mode not in {b"100644", b"100755"}
            or kind != b"blob"
            or not re.fullmatch(rb"[0-9a-f]{40}", oid)
            or not raw_size.isdigit()  # Git writes "BAD" for an object that is missing.
        ):
            raise SnapshotRejected("unsupported_git_entry")
        count = int(raw_size)
        size += count
        if count > MAX_FILE_BYTES or size > 32 * 1024 * 1024 or len(records) >= 2000:
            raise SnapshotRejected("snapshot_size_limit")
        records.append((name, oid.decode(), count, mode.decode()))
    records.sort()
    return tree, changed, records


def _written(directory: Path, records: list[tuple[str, str, int, str]], contents: Iterator[bytes]) -> Iterator[bytes]:
    for (name, _, _, _), content in zip(records, contents, strict=True):
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_bytes(content)
        path.chmod(0o444)
        yield content


def _read(directory: Path, records: list[tuple[str, str, int, str]]) -> Iterator[bytes]:
    for name, oid, count, _ in records:
        content = _content(f"{directory}/{name}", count)
        if _blob(content) != oid:
            raise SnapshotRejected("snapshot_changed")
        yield content


def _blob(content: bytes) -> str:
    """The name that Git gives to a file with this content."""
    name = hashlib.sha1(f"blob {len(content)}\0".encode(), usedforsecurity=False)
    name.update(content)
    return name.hexdigest()


def _snapshot(
    directory: Path,
    tree: str,
    changed: tuple[str, ...],
    records: list[tuple[str, str, int, str]],
    contents: Iterator[bytes],
) -> GitSnapshot:
    manifest = []
    files: list[tuple[str, str, int, str]] = []
    for (name, _, count, file_mode), content in zip(records, contents, strict=True):
        content_sha = hashlib.sha256(content).hexdigest()
        manifest.append({"path": name, "sha256": content_sha, "size": count, "git_mode": file_mode})
        files.append((name, content_sha, count, file_mode))
    digest = hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return GitSnapshot(directory, tree, digest, changed, tuple(files))


def _names(directory: Path) -> list[str]:
    """Every file below ``directory``, in order. Only folders may be there as well."""
    names, folders = [], [("", str(directory))]
    while folders:
        above, folder = folders.pop()
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    folders.append((f"{above}{entry.name}/", entry.path))
                elif entry.is_file(follow_symlinks=False):
                    names.append(above + entry.name)
                else:
                    raise SnapshotRejected("snapshot_changed")
    return sorted(names)


def _content(path: str, size: int) -> bytes:
    """What is in an ordinary file with one name. If it is longer than ``size``, one byte more than that."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise SnapshotRejected("snapshot_changed")
        content = os.read(descriptor, size + 1)
        while len(content) <= size and (more := os.read(descriptor, size + 1 - len(content))):
            content += more
        return content
    finally:
        os.close(descriptor)


def verify_snapshot(snapshot: GitSnapshot) -> None:
    """Compare every name and all content. A Build does this at each step, so it makes no ``Path`` for each file."""
    manifest = []
    try:
        if snapshot.directory.is_symlink() or _names(snapshot.directory) != [entry[0] for entry in snapshot.files]:
            raise SnapshotRejected("snapshot_changed")
        for name, digest, size, mode in snapshot.files:
            raw = _content(f"{snapshot.directory}/{name}", size)
            if len(raw) != size or hashlib.sha256(raw).hexdigest() != digest:
                raise SnapshotRejected("snapshot_changed")
            manifest.append({"path": name, "sha256": digest, "size": size, "git_mode": mode})
    except OSError:  # Something is gone or may not be read, or a file became a link since the listing.
        raise SnapshotRejected("snapshot_changed") from None
    actual = hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if actual != snapshot.manifest_sha256:
        raise SnapshotRejected("snapshot_changed")
