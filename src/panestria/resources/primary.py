"""One owner-managed primary model per host, including across API process restarts."""

from __future__ import annotations

import fcntl
import os
from contextlib import suppress
from pathlib import Path

from panestria.contracts.inference import InferenceUnavailable
from panestria.fsutil import make_private_folders

_LOCK = "primary.lock"


def state_directory() -> Path:
    """The lock says who owns the model of this user. The owner's socket for other programs is beside it."""
    return Path.home() / ".local/state/panestria"


def _has_open(pid: str, file: os.stat_result) -> bool:
    with suppress(OSError):
        for number in os.listdir(f"/proc/{pid}/fd"):
            with suppress(OSError):  # It has just been closed. The others count.
                if os.path.samestat(os.stat(f"/proc/{pid}/fd/{number}"), file):
                    return True
    return False


def lease_holder(directory: Path) -> int | None:
    """The process that holds the lease in this directory. This only looks, so it never stops a start."""
    with suppress(OSError):
        lock = (directory / _LOCK).stat()
        for _ in range(3):  # Linux gives a long list in pieces. A line can be missing if others change between them.
            for line in Path("/proc/locks").read_text().splitlines():
                _, kind, _, _, pid, place, *_ = line.split()  # Who only waits for a lock has "->" as the kind.
                # Another disk can have a file with the same number.
                if kind == "FLOCK" and place.rsplit(":", 1)[1] == str(lock.st_ino) and _has_open(pid, lock):
                    return int(pid)
    return None


class PrimaryLease:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.descriptor: int | None = None

    def acquire(self) -> None:
        if self.descriptor is not None:
            raise InferenceUnavailable("primary_already_owned")
        make_private_folders(self.directory)
        info = self.directory.stat()
        if self.directory.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise InferenceUnavailable("primary_lock_directory_not_private")
        descriptor = os.open(self.directory / _LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        info = os.fstat(descriptor)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            os.close(descriptor)
            raise InferenceUnavailable("primary_lock_not_private")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(descriptor)
            raise InferenceUnavailable("primary_in_use") from None
        self.descriptor = descriptor

    def release(self) -> None:
        if self.descriptor is not None:
            os.close(self.descriptor)
            self.descriptor = None
