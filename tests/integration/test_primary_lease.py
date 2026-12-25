"""Separate processes cannot load a second owner-managed primary model."""

from __future__ import annotations

import fcntl
import os
import subprocess
import sys
from pathlib import Path

import pytest

from panestria.contracts.inference import InferenceUnavailable
from panestria.resources.primary import PrimaryLease, lease_holder


def test_primary_shared_across_processes_and_release(tmp_path: Path) -> None:
    location = tmp_path / "private"
    first, second = PrimaryLease(location), PrimaryLease(location)
    first.acquire()
    with pytest.raises(InferenceUnavailable, match="primary_in_use"):
        second.acquire()
    code = """
import sys
from pathlib import Path
from panestria.resources.primary import PrimaryLease
from panestria.contracts.inference import InferenceUnavailable
lease=PrimaryLease(Path(sys.argv[1]))
try: lease.acquire()
except InferenceUnavailable as error:
 print(error.code)
else:
 lease.release();sys.exit(1)
"""
    result = subprocess.run([sys.executable, "-c", code, str(location)], capture_output=True, text=True, timeout=5)
    assert result.returncode == 0 and result.stdout.strip() == "primary_in_use"
    first.release()
    second.acquire()
    second.release()
    assert location.stat().st_mode & 0o077 == 0


def test_the_holder_is_found_without_taking_the_lease(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    location = tmp_path / "private"
    assert lease_holder(location) is None and not location.exists()
    lease = PrimaryLease(location)
    lease.acquire()
    assert lease_holder(location) == os.getpid()
    lease.release()
    assert lease_holder(location) is None
    lock = location / "primary.lock"
    with lock.open("r+") as file:
        fcntl.lockf(file, fcntl.LOCK_EX)  # Another kind of lock, which does not stop a lease.
        assert lease_holder(location) is None
    # On another disk, a file can have the same number.
    line = f"1: FLOCK  ADVISORY  WRITE {os.getpid()} 00:01:{lock.stat().st_ino} 0 EOF\n"
    read = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda self: line if str(self) == "/proc/locks" else read(self))
    assert lease_holder(location) is None
    with lock.open():
        assert lease_holder(location) == os.getpid()
