"""Shared private-state helpers keep the behaviour product stores relied on in the demo."""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from panestria.fsutil import (
    LocalStateUnavailable,
    atomic_write_json,
    exclusive_lock,
    make_private_folders,
    private_dir,
    waiting_lock,
)
from panestria.kernel.build import BuildEvidenceStore
from panestria.resources.manifests import ManifestStore
from panestria.resources.primary import PrimaryLease
from panestria.resources.storage_history import StorageHistory
from panestria.telemetry import ask_metrics, overview, performance
from panestria_devkit.execution.proposal_demo import DemoUnavailable


def test_private_dir_creates_an_owner_only_directory(tmp_path: Path) -> None:
    target = tmp_path / "state" / "nested"
    assert private_dir(target) == target
    assert target.is_dir() and target.stat().st_mode & 0o777 == 0o700
    assert private_dir(target) == target  # Idempotent on an existing private directory.


def test_private_dir_refuses_a_symlink(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir(mode=0o700)
    (tmp_path / "link").symlink_to(tmp_path / "real")
    with pytest.raises(LocalStateUnavailable, match="^unsafe_demo_root$"):
        private_dir(tmp_path / "link")


@pytest.mark.parametrize("mode", [0o750, 0o705, 0o770])
def test_private_dir_refuses_group_or_other_access(tmp_path: Path, mode: int) -> None:
    target = tmp_path / "shared"
    target.mkdir()
    target.chmod(mode)
    with pytest.raises(LocalStateUnavailable, match="^private_demo_root_required$"):
        private_dir(target)


def test_private_dir_refuses_an_unresolved_path(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir(mode=0o700)
    with pytest.raises(LocalStateUnavailable, match="^private_demo_root_required$"):
        private_dir(tmp_path / "a" / ".." / "a")


@pytest.fixture(params=[0o022, 0o002], ids=["umask 022", "umask 002"])
def usual_umask(request: pytest.FixtureRequest) -> Iterator[None]:
    before = os.umask(request.param)
    yield
    os.umask(before)


@pytest.mark.usefixtures("usual_umask")
def test_every_missing_folder_is_private_and_the_others_stay_as_they_are(tmp_path: Path) -> None:
    (tmp_path / "home").mkdir(mode=0o755)
    wanted = tmp_path / "home/.local/state/panestria/metrics"
    make_private_folders(wanted)
    make_private_folders(wanted)
    modes = [folder.stat().st_mode & 0o777 for folder in (wanted, *wanted.parents)][:5]
    assert modes[:4] == [0o700] * 4 and modes[4] & 0o055


@pytest.mark.usefixtures("usual_umask")
def test_private_dir_opens_no_folder_above_it(tmp_path: Path) -> None:
    private_dir(tmp_path.resolve() / "state/builds")
    assert (tmp_path / "state").stat().st_mode & 0o777 == 0o700


def _lock(folder: Path) -> None:
    lease = PrimaryLease(folder)
    lease.acquire()
    lease.release()


def _history(folder: Path) -> None:
    settings: Any = SimpleNamespace(
        history_directory=folder, notifications_enabled=True, filesystem=folder, model_dump_json=lambda: "{}"
    )
    with StorageHistory(settings) as history:
        assert history.state == "READY"


STORES: dict[str, Callable[[Path], object]] = {
    "lock of the primary": _lock,
    "model manifests": lambda folder: ManifestStore(folder, b"k" * 32),
    "evidence of Builds": BuildEvidenceStore,
    "storage history": _history,
}


@pytest.mark.usefixtures("usual_umask")
@pytest.mark.parametrize("store", STORES.values(), ids=STORES.keys())
def test_no_store_opens_a_folder_above_its_own(tmp_path: Path, store: Callable[[Path], object]) -> None:
    folder = tmp_path.resolve() / "state/more/store"
    store(folder)
    assert [each.stat().st_mode & 0o777 for each in (folder, *folder.parents[:2])] == [0o700] * 3


@pytest.mark.parametrize("name", ["file", "link"])
def test_a_file_in_the_place_of_a_folder_is_an_error(tmp_path: Path, name: str) -> None:
    (tmp_path / "file").touch()
    (tmp_path / "link").symlink_to(tmp_path / "file")
    with pytest.raises(FileExistsError):
        make_private_folders(tmp_path / name)


def test_another_process_may_make_the_same_folders_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "a/b").mkdir(parents=True)
    monkeypatch.setattr(Path, "exists", lambda path: path not in (tmp_path / "a", tmp_path / "a/b"))  # Just before.
    make_private_folders(tmp_path / "a/b/c")
    assert (tmp_path / "a/b/c").is_dir()


@pytest.mark.requires_nonroot
@pytest.mark.usefixtures("usual_umask")
@pytest.mark.parametrize("kind", ["performance", "overview", "ask"])
def test_saved_measurements_do_not_stop_the_model(tmp_path: Path, kind: str) -> None:
    """Both are in ~/.local/state/panestria. The model refuses that folder if others may open it."""
    state = tmp_path.resolve() / ".local/state/panestria"
    report = SimpleNamespace(model_dump_json=lambda **_: "{}")
    if kind == "performance":
        performance.save_snapshot(state / "metrics", report)  # type: ignore[arg-type]
    elif kind == "overview":
        overview.save_overview(state / "metrics", report)  # type: ignore[arg-type]
    else:
        ask_metrics._private(state / "metrics")  # Every receipt goes through it first.
        (state / "metrics/one.json").touch()
    assert list((state / "metrics").glob("*.json"))
    lease = PrimaryLease(state)
    lease.acquire()
    lease.release()


def test_atomic_write_json_replaces_with_sorted_json_and_leaves_no_temp(tmp_path: Path) -> None:
    target = tmp_path / "state.json"
    target.write_text("old")
    atomic_write_json(target, {"b": 1, "a": [2]})
    assert target.read_text() == json.dumps({"a": [2], "b": 1}, sort_keys=True)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["state.json"]
    assert target.stat().st_mode & 0o077 == 0  # mkstemp creates 0600 and the rename keeps it.


def test_atomic_write_json_leaves_the_old_file_when_encoding_fails(tmp_path: Path) -> None:
    target = tmp_path / "state.json"
    target.write_text("old")
    with pytest.raises(TypeError):
        atomic_write_json(target, {"bad": object()})
    assert target.read_text() == "old"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["state.json"]


def test_exclusive_lock_refuses_a_second_holder_and_releases(tmp_path: Path) -> None:
    lock = tmp_path / "operation.lock"
    with exclusive_lock(lock):
        with pytest.raises(LocalStateUnavailable, match="^demo_operation_running$"):
            with exclusive_lock(lock):
                pass
        # A separate open file description in another process sees the same lock.
        pid = os.fork()
        if pid == 0:
            try:
                with exclusive_lock(lock):
                    os._exit(1)
            except LocalStateUnavailable:
                os._exit(0)
            os._exit(2)
        _, status = os.waitpid(pid, 0)
        assert os.waitstatus_to_exitcode(status) == 0
    with exclusive_lock(lock):
        pass


def test_a_waiting_lock_waits_a_limited_time(tmp_path: Path) -> None:
    lock = tmp_path / "files.lock"
    began = time.monotonic()
    with waiting_lock(lock, shared=True), waiting_lock(lock, shared=True):
        assert time.monotonic() - began < 0.1
        with pytest.raises(LocalStateUnavailable, match="^demo_operation_running$"), waiting_lock(lock, seconds=0.2):
            pass
        assert 0.2 <= time.monotonic() - began < 2
    got = threading.Event()

    def wait() -> None:
        with waiting_lock(lock):
            got.set()

    waiting = threading.Thread(target=wait)
    with exclusive_lock(lock):
        waiting.start()
        assert not got.wait(0.2)
    assert got.wait(5)
    waiting.join()


def test_demo_refusals_are_local_state_errors() -> None:
    # Handlers that catch the base class keep catching both, as they did when
    # the helpers raised DemoUnavailable.
    assert issubclass(DemoUnavailable, LocalStateUnavailable)
