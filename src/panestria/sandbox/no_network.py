"""Trusted x86-64 launcher: stack a filter of its own over Docker's seccomp.

This standalone file runs with Python -I inside the container. The filter is
inherited across exec/fork. AF_UNIX remains available; AF_INET/AF_INET6 do not.

Files take disk space only by being written, so the runner can follow their
growth. A request to reserve space gets EOPNOTSUPP, as on a filesystem that
cannot do it. Programs know that answer, and posix_fallocate of the C library
writes instead. For a file opened with O_APPEND it fails with EBADF.
"""

from __future__ import annotations

import ctypes
import os
import platform
import sys


def main() -> None:
    if platform.machine() != "x86_64" or len(sys.argv) < 2:
        raise SystemExit(125)

    class Filter(ctypes.Structure):
        _fields_ = [("code", ctypes.c_ushort), ("jt", ctypes.c_ubyte), ("jf", ctypes.c_ubyte), ("k", ctypes.c_uint32)]

    class Program(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ushort), ("filters", ctypes.POINTER(Filter))]

    # seccomp_data: nr at offset 0, arch at 4, the low halves of the first two syscall arguments at 16 and 24.
    # Reject alternate architectures/x32. Then deny socket(AF_INET/AF_INET6), and io_uring, whose requests pass no
    # filter. fallocate and the ioctls of type "X", with which filesystems reserve space, are not supported.
    instructions = [
        (0x20, 0, 0, 4),
        (0x15, 1, 0, 0xC000003E),
        (0x06, 0, 0, 0x80000000),
        (0x20, 0, 0, 0),
        (0x35, 0, 1, 0x40000000),
        (0x06, 0, 0, 0x00050026),
        (0x15, 11, 0, 285),  # fallocate
        (0x15, 9, 0, 425),  # io_uring_setup
        (0x15, 0, 3, 16),  # ioctl
        (0x20, 0, 0, 24),
        (0x54, 0, 0, 0xFF00),
        (0x15, 6, 4, ord("X") << 8),
        (0x15, 0, 3, 41),  # socket
        (0x20, 0, 0, 16),
        (0x15, 2, 0, 2),
        (0x15, 1, 0, 10),
        (0x06, 0, 0, 0x7FFF0000),
        (0x06, 0, 0, 0x00050001),
        (0x06, 0, 0, 0x0005005F),
    ]
    filters = (Filter * len(instructions))(*(Filter(*row) for row in instructions))
    program = Program(len(instructions), filters)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(38, 1, 0, 0, 0) != 0 or libc.prctl(22, 2, ctypes.byref(program), 0, 0) != 0:
        raise SystemExit(125)
    os.execv(sys.argv[1], sys.argv[1:])


if __name__ == "__main__":
    main()
