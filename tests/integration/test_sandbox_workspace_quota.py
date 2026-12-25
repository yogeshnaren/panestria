"""SEC-M1: a writable workspace cannot grow past its profile quota."""

from __future__ import annotations

import os
import subprocess
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from panestria.sandbox import runner
from panestria.sandbox.profiles import SandboxProfile
from panestria.sandbox.runner import DockerSandbox, workspace_usage

pytestmark = pytest.mark.usefixtures("docker_way")
QUOTA = 4 * 1024**2


def _worker(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "attempts"
    worker = root / "worker"
    worker.mkdir(parents=True)
    return root, worker


def _profile() -> SandboxProfile:
    # Ample memory: dirty page cache from the writer must not trip the memory
    # limit (an OOM kill correctly reports memory_limit) before the quota does.
    return SandboxProfile(
        uid=os.getuid(), gid=os.getgid(), wall_seconds=30, workspace_bytes=QUOTA, memory_bytes=1024**3
    )


@pytest.mark.docker_boundary
def test_sec_m1_many_file_writer_is_stopped(tmp_path: Path) -> None:
    root, worker = _worker(tmp_path)
    program = """import itertools
for index in itertools.count():
    with open(f'/workspace/fill-{index}', 'wb') as stream:
        stream.write(b'x' * 262144)
"""
    receipt = DockerSandbox(root).run(worker, ("/usr/local/bin/python", "-u", "-c", program), _profile())
    assert receipt.reason == "workspace_quota_exceeded", receipt
    assert receipt.elapsed_seconds < 25
    # Not a hard filesystem quota: the writer gets on for some milliseconds.
    # That is a few MiB on a fast disk, but a busy computer can take longer.
    usage = workspace_usage(worker)
    assert usage is not None and QUOTA < usage < QUOTA + 256 * 1024**2
    assert subprocess.run(["docker", "inspect", receipt.container_id], capture_output=True).returncode != 0


@pytest.mark.docker_boundary
def test_sec_m1_space_is_taken_only_by_writing(tmp_path: Path) -> None:
    root, worker = _worker(tmp_path)
    program = """import itertools, os
for index in itertools.count():
    stream = os.open(f'/workspace/fill-{index}', os.O_CREAT | os.O_WRONLY)
    os.posix_fallocate(stream, 0, 4 * 1024**2)
"""
    receipt = DockerSandbox(root).run(worker, ("/usr/local/bin/python", "-u", "-c", program), _profile())
    assert receipt.reason == "workspace_quota_exceeded", receipt
    usage = workspace_usage(worker)
    assert usage is not None and QUOTA < usage < QUOTA + 256 * 1024**2


@pytest.mark.docker_boundary
def test_sec_m1_a_worker_leaves_space_on_the_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, worker = _worker(tmp_path)
    # A disk that only this worker uses. The real one can win or lose hundreds of MiB meanwhile through other programs.
    # The worker may take 16 MiB of it, and its folder may have 64 MiB. If nothing stops it, it ends by itself after 48.
    space = runner.FREE_DISK_BYTES + 16 * 1024**2
    monkeypatch.setattr(runner._WorkspaceWatch, "_free", lambda watch: space - (workspace_usage(watch.root) or 0))
    program = """import time
for index in range(12):
    with open(f'/workspace/fill-{index}', 'wb') as stream:
        stream.write(bytes(4 * 1024**2))
    time.sleep(0.1)
print('all')
"""
    profile = replace(_profile(), workspace_bytes=64 * 1024**2)
    receipt = DockerSandbox(root).run(worker, ("/usr/local/bin/python", "-u", "-c", program), profile)
    assert receipt.reason == "disk_space_low" and receipt.output == b"", receipt


@pytest.mark.docker_boundary
def test_sec_m1_a_worker_does_not_start_when_the_disk_is_nearly_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, worker = _worker(tmp_path)
    monkeypatch.setattr(runner, "FREE_DISK_BYTES", 1 << 60)
    monkeypatch.setattr(DockerSandbox, "_attach", lambda *_, **__: pytest.fail("started"))
    argv = ("/usr/local/bin/python", "-c", "pass")
    receipt = DockerSandbox(root).run(worker, argv, _profile())
    assert (receipt.reason, receipt.exit_code, receipt.output) == ("disk_space_low", None, b"")
    assert subprocess.run(["docker", "inspect", receipt.container_id], capture_output=True).returncode != 0
    # Cancelled at the last moment. That is the reason then, not the disk.
    cancel = threading.Event()
    sandbox = DockerSandbox(root, before_start=cancel.set)
    assert sandbox.run(worker, argv, _profile(), cancel=cancel).reason == "cancelled"
    # A worker that cannot write needs no space.
    with pytest.raises(pytest.fail.Exception, match="started"):
        DockerSandbox(root).run(worker, argv, replace(_profile(), name="restricted-offline"))


@pytest.mark.docker_boundary
def test_sec_m1_single_file_is_capped_by_the_size_limit(tmp_path: Path) -> None:
    root, worker = _worker(tmp_path)
    program = """import errno
try:
    with open('/workspace/big', 'wb') as stream:
        for _ in range(64):
            stream.write(b'x' * 262144)
            stream.flush()
except OSError as exc:
    print('blocked', exc.errno == errno.EFBIG)
"""
    receipt = DockerSandbox(root).run(worker, ("/usr/local/bin/python", "-u", "-c", program), _profile())
    assert b"blocked True" in receipt.output, receipt
    assert (worker / "big").stat().st_size <= QUOTA
    assert receipt.reason == "completed"


@pytest.mark.docker_boundary
def test_sec_m1_writes_within_quota_complete(tmp_path: Path) -> None:
    root, worker = _worker(tmp_path)
    program = "open('/workspace/small', 'wb').write(b'x' * 1024)"
    receipt = DockerSandbox(root).run(worker, ("/usr/local/bin/python", "-c", program), _profile())
    assert receipt.reason == "completed" and receipt.exit_code == 0, receipt
    assert (worker / "small").stat().st_size == 1024
