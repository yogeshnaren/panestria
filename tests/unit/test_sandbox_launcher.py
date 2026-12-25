"""The launcher's filter, installed in a process of this computer. No container is needed for that."""

from __future__ import annotations

import errno
import json
import platform
import subprocess
import sys

import pytest

from panestria.sandbox import no_network

pytestmark = pytest.mark.skipif(platform.machine() != "x86_64", reason="the filter is for x86-64")

CALLS = """
import ctypes, fcntl, os, socket, sys
libc = ctypes.CDLL(None, use_errno=True)
def call(number, *arguments):
    ctypes.set_errno(0)
    libc.syscall(ctypes.c_long(number), *map(ctypes.c_long, arguments))
    return ctypes.get_errno()
def error(function, *arguments):
    try:
        function(*arguments)
    except OSError as failed:
        return failed.errno
    return 0
file = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600)
"""


def launched(target, program: str) -> object:
    command = [sys.executable, "-I", no_network.__file__, sys.executable, "-I", "-c", CALLS + program, str(target)]
    done = subprocess.run(command, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.parametrize("mode", [0, 1, 3, 16])
def test_space_cannot_be_reserved(tmp_path, mode):
    assert launched(tmp_path / "file", f"print(call(285, file, {mode}, 0, 1 << 20))") == errno.EOPNOTSUPP
    assert (tmp_path / "file").stat().st_blocks == 0


# FS_IOC_RESVSP, FS_IOC_RESVSP64, FS_IOC_ZERO_RANGE, FS_IOC_FSSETXATTR. The kernel ignores the high half of a request.
@pytest.mark.parametrize("request_", [0x40305828, 0x4030582A, 0x40305839, 0x401C5820, 1 << 32 | 0x4030582A])
def test_space_cannot_be_reserved_with_an_ioctl(tmp_path, request_):
    # struct space_resv: from the start of the file, 1 MiB.
    program = "space = ctypes.create_string_buffer(bytes(16) + (1 << 20).to_bytes(8, 'little') + bytes(24))\n"
    program += f"print(call(16, file, {request_}, ctypes.addressof(space)))"
    assert launched(tmp_path / "file", program) == errno.EOPNOTSUPP
    assert (tmp_path / "file").stat().st_blocks == 0


def test_the_c_library_writes_instead(tmp_path):
    assert launched(tmp_path / "file", "print(error(os.posix_fallocate, file, 0, 1 << 20))") == 0
    status = (tmp_path / "file").stat()
    assert status.st_size == 1 << 20 and status.st_blocks > 0


def test_other_calls_are_not_changed(tmp_path):
    program = """
os.write(file, b"text")
reading, writing = os.pipe()
os.write(writing, b"abc")
waiting = int.from_bytes(fcntl.ioctl(reading, 0x541B, bytes(4)), "little")  # FIONREAD
print([error(os.ftruncate, file, 9), waiting, call(284, 0)])  # eventfd comes just before fallocate.
"""
    assert launched(tmp_path / "file", program) == [0, 3, 0]
    assert (tmp_path / "file").stat().st_size == 9


def test_no_socket_reaches_a_network_and_io_uring_is_refused(tmp_path):
    program = "print([error(socket.socket, family) for family in (socket.AF_INET, socket.AF_INET6, socket.AF_UNIX)]"
    program += " + [call(425, 8, 0)])"
    assert launched(tmp_path / "file", program) == [errno.EPERM, errno.EPERM, 0, errno.EPERM]
