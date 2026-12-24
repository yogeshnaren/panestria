"""When may a program skip reading a file again, because it has already read it?

On a disk, Linux gives a file a new change time (ctime) at every change, and no program can choose that time. So a file
with the same device, inode, size and times is the same file. Three cases need more care, and in each of them the file
is not remembered:

* Two changes within one tick of the clock can have the same ctime.
* A program that has the file open for writing can map it into its memory. The kernel then notices the first change to
  a page, but not the next ones.
* Memory (tmpfs), container layers (overlayfs), networks and FUSE have other rules. Only a file system directly on a
  block device counts as a disk here. That also leaves out btrfs and ZFS, whose files are simply read every time.

What is left: a disk that does not keep a real ctime (vfat, NTFS), whoever can change the clock or the disk itself, and
a file that was given to root while a program still had it mapped for writing.

While the kernel answers who writes to a file, which takes microseconds, a program that opens it for writing waits.
"""

from __future__ import annotations

import fcntl
import os
import signal
import time

# Device, inode, size, mtime and ctime.
FileState = tuple[int, int, int, int, int]
SETTLED_SECONDS = 2.0


def file_state(descriptor: int) -> FileState:
    info = os.fstat(descriptor)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _on_a_disk(info: os.stat_result) -> bool:
    return os.major(info.st_dev) != 0  # Linux gives 0 to all file systems without a block device.


def _nobody_writes(descriptor: int) -> bool:
    """Whether no program has this file open for writing, or mapped after opening it for writing."""
    info = os.fstat(descriptor)
    if not _on_a_disk(info):
        return False
    if info.st_uid != os.getuid():  # The kernel tells only the owner. Without any write permission only root is left.
        return info.st_uid == 0 and not info.st_mode & 0o022
    try:
        # The kernel refuses a read lease while there is a writer. If one comes before the lease is given back, it
        # sends a signal. SIGURG is ignored by default; the signal that it sends otherwise would end this process.
        fcntl.fcntl(descriptor, fcntl.F_SETSIG, signal.SIGURG)
        fcntl.fcntl(descriptor, fcntl.F_SETLEASE, fcntl.F_RDLCK)
        fcntl.fcntl(descriptor, fcntl.F_SETLEASE, fcntl.F_UNLCK)
    except OSError:
        return False
    return True


class Reading:
    """Make one before you read an open file, and ask it afterwards. The descriptor has to be read-only."""

    def __init__(self, descriptor: int) -> None:
        self.descriptor, self.began = descriptor, time.time()
        self.state = file_state(descriptor)
        self._quiet = _nobody_writes(descriptor)

    def can_be_remembered(self) -> bool:
        """Whether what was read belongs to ``state``, and stays true for as long as the file has that state."""
        settled = self.state[-1] / 1e9 + SETTLED_SECONDS < self.began
        return self._quiet and settled and file_state(self.descriptor) == self.state
