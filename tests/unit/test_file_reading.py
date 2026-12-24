"""What a program has read may be remembered only if every later change would show."""

from __future__ import annotations

import os
import signal
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from panestria import file_reading
from panestria.file_reading import Reading, file_state


@pytest.fixture
def path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A file as if it had been written long ago."""
    monkeypatch.setattr(file_reading, "SETTLED_SECONDS", -60.0)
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
    with path.open("rb"):  # Other readers do not matter, and nothing is left behind that would stop a later writer.
        assert Reading(descriptor).can_be_remembered()
    path.write_bytes(b"other")
    assert Reading(descriptor).can_be_remembered()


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
    import mmap

    writer = os.open(path, os.O_RDWR)
    assert not Reading(descriptor).can_be_remembered()
    with mmap.mmap(writer, 0):
        os.close(writer)
        assert not Reading(descriptor).can_be_remembered()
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


def test_a_writer_that_comes_at_the_wrong_moment_does_not_end_the_program(path: Path, descriptor: int) -> None:
    """The kernel sends a signal to the holder of a lease. The usual one would end the process."""
    assert signal.getsignal(signal.SIGURG) == signal.SIG_DFL
    stop = threading.Event()

    def write() -> None:
        while not stop.is_set():
            os.close(os.open(path, os.O_WRONLY))

    writers = [threading.Thread(target=write) for _ in range(2)]
    for writer in writers:
        writer.start()
    try:
        for _ in range(3000):
            Reading(descriptor)
    finally:
        stop.set()
        for writer in writers:
            writer.join()
