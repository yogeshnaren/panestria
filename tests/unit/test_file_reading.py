"""What a program has read may be remembered only if every later change would show."""

from __future__ import annotations

import ctypes
import fcntl
import mmap
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from panestria import file_reading
from panestria.file_reading import Reading, file_state


@pytest.fixture
def path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A file as if it had been written long ago, and to a disk, also if the tests' folder is in memory."""
    monkeypatch.setattr(file_reading, "SETTLED_SECONDS", -60.0)
    monkeypatch.setattr(file_reading, "_on_a_disk", lambda _: True)
    path = tmp_path / "file"
    path.write_bytes(b"content")
    return path


@pytest.fixture
def descriptor(path: Path) -> Iterator[int]:
    descriptor = os.open(path, os.O_RDONLY)
    yield descriptor
    os.close(descriptor)


def test_an_old_file_that_nobody_writes_can_be_remembered(path: Path, descriptor: int) -> None:
    assert Reading(descriptor).can_be_remembered()
    with path.open("rb"):  # Other readers do not matter.
        assert Reading(descriptor).can_be_remembered()
    os.close(os.open(path, os.O_WRONLY | os.O_NONBLOCK))  # It would fail while a lease is left.
    assert fcntl.fcntl(descriptor, fcntl.F_GETLEASE) == fcntl.F_UNLCK
    path.write_bytes(b"other")
    assert Reading(descriptor).can_be_remembered()


def test_only_a_file_on_a_disk_can(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """In memory and in a container's layers, some changes leave no trace."""
    monkeypatch.setattr(file_reading, "SETTLED_SECONDS", -60.0)
    assert not file_reading._on_a_disk(os.stat("/proc/self/status"))
    path = tmp_path / "file"
    path.write_bytes(b"content")
    monkeypatch.setattr(file_reading.os, "major", lambda _: 0)
    with path.open("rb") as stream:
        assert not Reading(stream.fileno()).can_be_remembered()
    monkeypatch.setattr(file_reading.os, "major", lambda _: 259)
    with path.open("rb") as stream:
        assert Reading(stream.fileno()).can_be_remembered()


def test_a_file_that_changed_less_than_two_seconds_ago_cannot(
    path: Path, descriptor: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    changed = path.stat().st_ctime
    for seconds, expected in ((1.9, False), (2.1, True), (-5.0, False)):  # The last one: the clock was set back.
        monkeypatch.setattr(file_reading, "SETTLED_SECONDS", 2.0)
        monkeypatch.setattr(file_reading.time, "time", lambda: changed + seconds)  # noqa: B023
        assert Reading(descriptor).can_be_remembered() is expected


def test_a_change_during_the_reading_shows(path: Path, descriptor: int) -> None:
    reading = Reading(descriptor)
    deadline = time.monotonic() + 5
    while file_state(descriptor) == reading.state and time.monotonic() < deadline:  # Until the clock's next tick.
        path.chmod(0o600)
    assert not reading.can_be_remembered()


def test_a_program_that_can_write_is_noticed_also_after_it_closed_a_mapped_file(path: Path, descriptor: int) -> None:
    # The mmap module keeps a descriptor of its own, so the C library's function is needed here.
    library = ctypes.CDLL(None, use_errno=True)
    library.mmap.restype = ctypes.c_void_p
    library.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, *[ctypes.c_int] * 3, ctypes.c_long]
    library.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    writer = os.open(path, os.O_RDWR)
    assert not Reading(descriptor).can_be_remembered()
    pages = library.mmap(None, mmap.PAGESIZE, mmap.PROT_READ | mmap.PROT_WRITE, mmap.MAP_SHARED, writer, 0)
    os.close(writer)
    assert pages != ctypes.c_void_p(-1).value
    try:
        assert not Reading(descriptor).can_be_remembered()
    finally:
        library.munmap(pages, mmap.PAGESIZE)
    assert Reading(descriptor).can_be_remembered()


def test_the_files_of_others_need_the_right_owner_and_permissions(
    path: Path, descriptor: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The kernel does not tell who writes to them."""
    shipped = os.fstat(descriptor)

    def owned(uid: int, mode: int) -> bool:
        values = list(shipped)
        values[0], values[4] = 0o100000 | mode, uid
        times = {"st_mtime_ns": shipped.st_mtime_ns, "st_ctime_ns": shipped.st_ctime_ns}
        monkeypatch.setattr(file_reading.os, "fstat", lambda _: os.stat_result(values, times))
        return Reading(descriptor).can_be_remembered()

    other = os.getuid() + 1
    assert owned(0, 0o755) and not owned(0, 0o775) and not owned(0, 0o757) and not owned(other, 0o755)


def test_a_writer_that_comes_at_the_wrong_moment_does_not_end_the_program(path: Path) -> None:
    """The kernel sends a signal to the holder of a lease. The usual one would end the process, so this is another."""
    program = """
import os, signal, sys, threading
from panestria import file_reading
from panestria.file_reading import Reading

file_reading._on_a_disk = lambda _: True  # The folder for tests may be in memory.
assert signal.getsignal(signal.SIGURG) == signal.SIG_DFL
stop = threading.Event()


def write():
    while not stop.is_set():
        os.close(os.open(sys.argv[1], os.O_WRONLY))


writers = [threading.Thread(target=write, daemon=True) for _ in range(2)]
for writer in writers:
    writer.start()
descriptor = os.open(sys.argv[1], os.O_RDONLY)
for _ in range(3000):
    Reading(descriptor)
stop.set()
"""
    done = subprocess.run([sys.executable, "-c", program, str(path)], capture_output=True, text=True, timeout=120)
    assert (done.returncode, done.stderr) == (0, "")
