"""Owner-private local state: private directories, atomic JSON writes and run locks.

Product state stores (owner Build, native plans, qualification journals,
background runs, build metrics) share these helpers. They import only the
standard library, so any layer may use them.
"""

from __future__ import annotations

import fcntl
import json
import os
import stat
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from itertools import chain, count
from pathlib import Path
from typing import IO


class LocalStateUnavailable(Exception):
    """A private state directory or run lock cannot be used safely.

    The codes predate this module and are kept unchanged for compatibility:
    ``unsafe_demo_root``, ``private_demo_root_required`` and
    ``demo_operation_running``.
    """


def make_private_folders(path: Path) -> None:
    """Create ``path`` and every missing folder above it, each with the mode 0700.

    ``mkdir(parents=True, mode=0o700)`` gives the ones above the mode of the umask. One of them can be the folder of
    another part of Panestria, which then refuses it. Folders that exist keep their mode.
    """
    missing = [folder for folder in path.parents if not folder.exists()]
    for folder in (*reversed(missing), path):
        folder.mkdir(mode=0o700, exist_ok=True)  # Another process may have been faster. A file is an error.


def make_removable(folder: Path) -> None:
    """Nothing can be deleted from a read-only folder, not even by its owner. What is behind a link stays as it is."""
    with suppress(OSError):  # Of another user. Whoever deletes it says so, if that fails.
        folder.chmod(0o700)
    if not folder.is_dir():
        return
    for _, names, _, inside in os.fwalk(folder):  # From folder to folder, because a whole path can be too long.
        for name in names:
            with suppress(OSError):
                if not stat.S_ISLNK(os.stat(name, dir_fd=inside, follow_symlinks=False).st_mode):
                    os.chmod(name, 0o700, dir_fd=inside)  # Before ``fwalk`` looks into it.


def private_dir(path: Path) -> Path:
    """Create ``path`` 0700 if missing; require it resolved, owner-owned and private."""
    if path.is_symlink():
        raise LocalStateUnavailable("unsafe_demo_root")
    make_private_folders(path)
    if path.resolve() != path or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
        raise LocalStateUnavailable("private_demo_root_required")
    return path


def atomic_write_json(path: Path, body: object) -> None:
    """Replace ``path`` with ``body`` as sorted-key JSON, fsynced, via a sibling temp file."""
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(body, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def move_away(path: Path, into: Path | None = None) -> str:
    """The command that an owner is told to run. ``mv`` would replace a file of an earlier time, or move into a folder
    of that time, so the new name is always a free one."""
    endings = chain([""] if into else [], [".old"], (f".old{number}" for number in count(2)))
    names = ((into or path.parent) / (path.name + ending) for ending in endings)
    free = next(name for name in names if not os.path.lexists(name))
    old, new = (str(name).replace("'", "'\\''") for name in (path, free))
    return f"mv '{old}' '{new}'"


def staged(path: Path) -> Path:
    """The name under which ``write_private`` prepares ``path``. After an interruption it can be left over."""
    return path.with_name(f".{path.name}.new")


def write_private(path: Path, body: bytes) -> None:
    """Write ``path`` as a whole, for its owner only. An interruption or a power loss leaves the old or the new one."""
    new = staged(path)
    new.unlink(missing_ok=True)
    descriptor = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(body)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(new, path)
    sync_folder(path.parent)


def sync_folder(folder: Path) -> None:
    """Names in a folder last through a power loss only after this."""
    descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


@contextmanager
def exclusive_lock(path: Path) -> Iterator[None]:
    """Hold a non-blocking exclusive ``flock`` on ``path``; refuse if another holder exists."""
    with path.open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LocalStateUnavailable("demo_operation_running") from None
        try:
            yield
        finally:
            # Closing the file is not enough. A process that was forked meanwhile has it open too, and keeps the lock.
            fcntl.flock(stream, fcntl.LOCK_UN)


@contextmanager
def waiting_lock(path: Path, *, shared: bool = False, seconds: float = 60) -> Iterator[IO[str]]:
    """Hold a ``flock`` on ``path``, alone or together with other shared ones. Refuse after waiting for ``seconds``."""
    until = time.monotonic() + seconds
    with path.open("a") as stream:
        while True:
            try:
                fcntl.flock(stream, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= until:
                    raise LocalStateUnavailable("demo_operation_running") from None
                time.sleep(0.005)
        try:
            yield stream
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)  # See above.
