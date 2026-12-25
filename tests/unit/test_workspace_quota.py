"""SEC-M1 workspace quota: profile identity, measurement and capped ingress."""

from __future__ import annotations

import os
import shutil
import threading
import time
from pathlib import Path

import pytest

import panestria.sandbox.runner as runner
from panestria.sandbox.artifact_ingress import ArtifactIngress
from panestria.sandbox.profiles import DEFAULT_WORKSPACE_BYTES, SandboxProfile, SandboxRejected
from panestria.sandbox.runner import DockerSandbox, workspace_usage


def test_sec_m1_default_quota_keeps_historical_profile_digest():
    assert SandboxProfile().sha256() == SandboxProfile(workspace_bytes=DEFAULT_WORKSPACE_BYTES).sha256()
    assert SandboxProfile(workspace_bytes=2 * 1024**2).sha256() != SandboxProfile().sha256()


@pytest.mark.parametrize("value", [0, 1024**2 - 1, 16 * 1024**3 + 1, True, 2.0 * 1024**2])
def test_sec_m1_quota_bounds_fail_closed(value):
    with pytest.raises(SandboxRejected, match="invalid_workspace_cap"):
        SandboxProfile(workspace_bytes=value).validate()


def test_sec_m1_usage_counts_whole_blocks_without_following_links(tmp_path):
    (tmp_path / "nested").mkdir()  # 1 block
    (tmp_path / "nested" / "one byte").write_bytes(b"x")  # 1
    (tmp_path / "one block").write_bytes(b"x" * 4096)  # 1
    (tmp_path / "one byte more").write_bytes(b"x" * 4097)  # 2
    (tmp_path / "empty").write_bytes(b"")  # 0
    outside = tmp_path.parent / (tmp_path.name + "-outside")
    outside.mkdir()
    (outside / "large").write_bytes(b"z" * 1000)
    (tmp_path / "link").symlink_to(outside, target_is_directory=True)
    assert workspace_usage(tmp_path) == 5 * 4096


def test_sec_m1_unmeasurable_workspace_counts_as_over(tmp_path, monkeypatch):
    for index in range(4):
        (tmp_path / str(index)).write_bytes(b"")
    monkeypatch.setattr(runner, "MAX_WORKSPACE_ENTRIES", 3)
    assert workspace_usage(tmp_path) is None
    monkeypatch.undo()
    real = os.scandir

    def denied(path):
        if Path(path) != tmp_path:
            raise PermissionError(path)
        return real(path)

    (tmp_path / "private").mkdir()
    monkeypatch.setattr(runner.os, "scandir", denied)
    assert workspace_usage(tmp_path) is None


class Workspace:
    """A workspace with a given size, on a disk with a given free space, and the watch that follows them."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, root: Path, *, slow: float = 0) -> None:
        self.size, self.free, self.measured, self.slow = 0, 100 * 1024**3, 0, slow
        self.stopped, self.reasons = threading.Event(), []
        monkeypatch.setattr(runner, "workspace_usage", self._usage)
        monkeypatch.setattr(runner._WorkspaceWatch, "_free", lambda _: self.free)
        self.watch = runner._WorkspaceWatch(root, 1024**2, self._stop_worker)
        deadline = time.monotonic() + 5
        while not self.measured and time.monotonic() < deadline:
            time.sleep(0.001)

    def _usage(self, _root: Path) -> int:
        size = self.size
        time.sleep(self.slow)
        self.measured += 1
        return size

    def _stop_worker(self) -> None:
        self.reasons.append(self.watch.reason)
        self.stopped.set()


def test_sec_m1_the_tree_is_measured_as_soon_as_the_disk_lost_the_room(tmp_path, monkeypatch):
    # Measuring takes half a second here, so without a sign the next time would be two seconds later.
    workspace = Workspace(monkeypatch, tmp_path, slow=0.5)
    time.sleep(0.55)
    workspace.size = 2 * 1024**2
    workspace.free -= 2 * 1024**2
    began = time.monotonic()
    assert workspace.stopped.wait(5) and time.monotonic() - began < 1.5
    workspace.watch.stop()
    assert workspace.reasons == ["workspace_quota_exceeded"] and workspace.measured == 2


def test_sec_m1_a_growing_workspace_is_noticed_without_a_sign_from_the_disk(tmp_path, monkeypatch):
    workspace = Workspace(monkeypatch, tmp_path)
    workspace.size = 2 * 1024**2
    assert workspace.stopped.wait(5) and workspace.reasons == ["workspace_quota_exceeded"]
    workspace.watch.stop()


def test_sec_m1_what_other_programs_write_does_not_stop_a_worker(tmp_path, monkeypatch):
    workspace = Workspace(monkeypatch, tmp_path, slow=0.02)
    until = time.monotonic() + 0.5
    while time.monotonic() < until:
        workspace.free -= 10 * 1024**2
        time.sleep(0.001)
    workspace.watch.stop()
    assert workspace.watch.reason is None and not workspace.stopped.is_set()
    # The tree is measured more often, but at most half of the time.
    assert workspace.measured <= 0.6 / 0.04 + 1


def test_sec_m1_a_quiet_workspace_is_measured_four_times_a_second(tmp_path, monkeypatch):
    began = time.monotonic()
    workspace = Workspace(monkeypatch, tmp_path)
    while workspace.measured < 3 and time.monotonic() - began < 10:
        time.sleep(0.001)
    assert 0.5 <= time.monotonic() - began < 5  # The upper bound leaves time for a busy computer.
    workspace.watch.stop()


def test_sec_m1_a_worker_stops_when_less_than_512_mib_are_free(tmp_path, monkeypatch):
    workspace = Workspace(monkeypatch, tmp_path)
    workspace.free = 512 * 1024**2
    assert not workspace.stopped.wait(0.5)
    workspace.free -= 1
    assert workspace.stopped.wait(5) and workspace.reasons == ["disk_space_low"]
    workspace.watch.stop()


def test_sec_m1_the_watch_reads_the_free_space_of_the_disk_with_the_workspace(tmp_path, monkeypatch):
    asked, used = [], shutil.disk_usage(tmp_path)

    def disk_usage(path):
        asked.append(path)
        return used._replace(free=512 * 1024**2 - 1)

    monkeypatch.setattr(runner.shutil, "disk_usage", disk_usage)
    stopped = threading.Event()
    watch = runner._WorkspaceWatch(tmp_path, 1024**2, stopped.set)
    assert stopped.wait(5) and watch.reason == "disk_space_low" and set(asked) == {tmp_path}
    watch.stop()


def test_sec_m1_a_disk_that_cannot_be_asked_counts_as_full(tmp_path):
    stopped = threading.Event()
    watch = runner._WorkspaceWatch(tmp_path / "missing", 1024**2, stopped.set)
    assert stopped.wait(5) and watch.reason == "workspace_quota_exceeded"
    watch.stop()


def test_sec_m1_over_quota_workspace_is_refused_before_any_container(tmp_path, monkeypatch):
    root = tmp_path / "attempts"
    worker = root / "worker"
    worker.mkdir(parents=True)
    (worker / "data").write_bytes(b"x" * (1024**2 + 1))

    def forbidden(*_args, **_kwargs):
        raise AssertionError("must not reach the container runtime")

    monkeypatch.setattr(DockerSandbox, "_docker", forbidden)
    with pytest.raises(SandboxRejected, match="workspace_quota_exceeded"):
        DockerSandbox(root).run(
            worker, ("/usr/local/bin/python", "-c", "pass"), SandboxProfile(workspace_bytes=1024**2)
        )


def test_sec_m1_small_files_count_as_whole_blocks_before_any_container_too(tmp_path):
    worker = tmp_path / "attempts" / "worker"
    (worker / "folder").mkdir(parents=True)
    for index in range(255):
        (worker / "folder" / str(index)).write_bytes(b"x")

    def admit():
        profile = SandboxProfile(workspace_bytes=1024**2)
        return DockerSandbox(worker.parent)._admit(worker, ("/usr/local/bin/python",), profile, None, None)

    assert admit() == worker and workspace_usage(worker) == 1024**2
    (worker / "one more").write_bytes(b"x")
    with pytest.raises(SandboxRejected, match="workspace_quota_exceeded"):
        admit()


def test_sec_m1_ingress_refuses_oversized_and_special_sources(tmp_path):
    worktree, store = tmp_path / "worktree", tmp_path / "store"
    worktree.mkdir()
    ingress = ArtifactIngress(store, worktree, max_bytes=8)
    (worktree / "ok").write_bytes(b"12345678")
    assert ingress.finalize(worktree / "ok", "owner", 1).digest
    (worktree / "big").write_bytes(b"123456789")
    with pytest.raises(ValueError, match="artifact_too_large"):
        ingress.finalize(worktree / "big", "owner", 1)
    os.mkfifo(worktree / "pipe")
    with pytest.raises(ValueError, match="not a regular file"):
        ingress.finalize(worktree / "pipe", "owner", 1)
    with pytest.raises(ValueError, match="not a regular file"):
        ingress.finalize(worktree, "owner", 1)
    assert sorted(path.name for path in store.iterdir()) == [ingress.finalize(worktree / "ok", "o", 1).digest]


@pytest.mark.parametrize("value", [0, 256 * 1024**2 + 1, True])
def test_sec_m1_ingress_limit_is_bounded(tmp_path, value):
    with pytest.raises(ValueError, match="invalid artifact size limit"):
        ArtifactIngress(tmp_path / "store", tmp_path / "worktree", max_bytes=value)
