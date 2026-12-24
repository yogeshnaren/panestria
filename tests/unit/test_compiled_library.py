"""E11: which copy of the sandbox's Python library is trusted. Docker is replaced here; see the integration test."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from panestria.cli.main import app
from panestria.resources.primary import PrimaryLease
from panestria.sandbox import compiled, images
from panestria.sandbox.compiled import CompiledLibraryUnavailable, compiled_library, prepare_compiled_library
from panestria.sandbox.profiles import DEFAULT_IMAGE

library_directory = compiled.library_directory  # The real one. The fixture below replaces it.


def write_library(root: Path) -> None:
    (root / "json" / "__pycache__").mkdir(parents=True)
    (root / "abc.py").write_text("A = 1\n")
    (root / "json" / "decoder.py").write_text("B = 2\n")
    (root / "json" / "__pycache__" / "decoder.cpython-312.pyc").write_bytes(b"compiled")
    for path in sorted(root.rglob("*"), reverse=True):
        path.chmod(0o555 if path.is_dir() else 0o444)
    root.chmod(0o755)


@pytest.fixture
def library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The folder of the copy. It does not exist yet, and "compiling" writes three small files."""
    monkeypatch.setattr(compiled, "_verified", {})
    monkeypatch.setattr(compiled, "_compile", lambda folder: write_library(folder / "library"))
    write_library(tmp_path / "expected")
    monkeypatch.setattr(compiled, "LIBRARY_SHA256", compiled.library_sha256(tmp_path / "expected"))
    monkeypatch.setattr(compiled, "library_directory", lambda: tmp_path / "state" / "library")
    return tmp_path / "state" / "library"


def names(folder: Path) -> list[str]:
    """What is in the folder, without the lock file and the random part of the names."""
    return sorted(path.name[:5] if path.name[0] == "." else path.name for path in folder.iterdir() if path.is_dir())


def test_it_is_made_once_and_only_for_the_pinned_image(library: Path) -> None:
    assert compiled_library(DEFAULT_IMAGE) is None
    assert prepare_compiled_library() == "compiled" and prepare_compiled_library() == "present"
    assert compiled_library(DEFAULT_IMAGE) == library
    assert compiled_library("python@sha256:" + "0" * 64) is None
    assert names(library.parent) == ["library"]
    assert library.parent.stat().st_mode & 0o777 == 0o700


def _write(library: Path) -> None:
    path = library / "abc.py"
    info = path.stat()
    path.chmod(0o644)
    path.write_text("A = 9\n")
    path.chmod(0o444)
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))


def _add(library: Path) -> None:
    (library / "sitecustomize.py").write_text("")  # Python would run it at every start.


def _remove(library: Path) -> None:
    (library / "abc.py").unlink()


def _rename(library: Path) -> None:
    (library / "abc.py").rename(library / "abd.py")


def _add_a_name_that_is_not_text(library: Path) -> None:
    Path(os.fsdecode(os.fsencode(library) + b"/\xff.py")).write_text("")


def _replace_by_a_link(library: Path) -> None:
    (library.parent / "elsewhere.py").write_text("A = 1\n")
    (library / "abc.py").unlink()
    (library / "abc.py").symlink_to(library.parent / "elsewhere.py")


def _make_writable(library: Path) -> None:
    (library / "abc.py").chmod(0o666)


def _open_to_others(library: Path) -> None:
    library.chmod(0o775)


def _open_the_folder_above(library: Path) -> None:
    library.parent.chmod(0o777)  # Another user could put another folder in its place.


def _open_the_folder_above_that(library: Path) -> None:
    library.parent.parent.chmod(0o770)


def _link_the_folder(library: Path) -> None:
    library.rename(library.with_name("moved"))
    library.symlink_to(library.with_name("moved"), target_is_directory=True)


@pytest.fixture
def settled(monkeypatch: pytest.MonkeyPatch) -> None:
    """As if every file had been written long ago."""
    monkeypatch.setattr(compiled, "_SETTLED_SECONDS", -60.0)


@pytest.mark.parametrize(
    "change",
    [
        *(_write, _add, _remove, _rename, _add_a_name_that_is_not_text, _replace_by_a_link, _make_writable),
        *(_open_to_others, _open_the_folder_above, _open_the_folder_above_that, _link_the_folder),
    ],
)
def test_any_change_is_noticed_at_the_next_use(library: Path, change, settled: None) -> None:
    prepare_compiled_library()
    assert compiled_library(DEFAULT_IMAGE) == library and library in compiled._verified
    time.sleep(0.05)  # More than one tick of the file system's clock.
    change(library)
    assert compiled_library(DEFAULT_IMAGE) is None


def test_a_damaged_copy_is_replaced(library: Path) -> None:
    prepare_compiled_library()
    _write(library)
    _add_a_name_that_is_not_text(library)
    assert prepare_compiled_library() == "compiled" and (library / "abc.py").read_text() == "A = 1\n"
    # A sandbox may still use the damaged one. An hour later none can.
    assert names(library.parent) == [".old-", "library"]
    aside = next(library.parent.glob(".old-*"))
    assert (aside / "library" / "abc.py").read_text() == "A = 9\n"
    os.utime(aside, (time.time() - 4000,) * 2)
    assert prepare_compiled_library() == "present" and names(library.parent) == ["library"]


def test_many_processes_make_it_only_once(library: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Threads stand for processes here: each of them opens the lock file for itself."""
    made, results = [], []

    def slowly(folder: Path) -> None:
        made.append(folder)
        time.sleep(0.3)
        write_library(folder / "library")

    monkeypatch.setattr(compiled, "_compile", slowly)
    threads = [threading.Thread(target=lambda: results.append(prepare_compiled_library())) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert len(made) == 1 and sorted(results) == ["compiled", "present", "present", "present"]
    assert names(library.parent) == ["library"]


def test_nobody_waits_forever_for_another_process(library: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prepare_compiled_library()
    monkeypatch.setattr(compiled, "COMPILE_TIMEOUT_SECONDS", -60)
    with (
        compiled._only_one_process(library.parent),
        pytest.raises(CompiledLibraryUnavailable, match="compiled_library_timeout"),
    ):
        prepare_compiled_library()


@pytest.mark.parametrize("umask", [0o002, 0o022, 0o077])
def test_the_model_can_start_after_a_preparation_in_an_empty_home(
    library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, umask: int
) -> None:
    """Both use ~/.local/state/panestria, and the model refuses it if others can read it."""
    monkeypatch.setattr(compiled, "library_directory", library_directory)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    before = os.umask(umask)
    try:
        assert prepare_compiled_library() == "compiled"
    finally:
        os.umask(before)
    lease = PrimaryLease(tmp_path / "home/.local/state/panestria")
    lease.acquire()
    lease.release()


@pytest.mark.parametrize("home", ["/{0}/home", "{0}/other/../home", "{0}/linked"])
def test_docker_gets_an_address_in_normal_form(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: str) -> None:
    (tmp_path / "home").mkdir()
    (tmp_path / "other").mkdir()
    (tmp_path / "linked").symlink_to(tmp_path / "home")
    monkeypatch.setenv("HOME", home.format(tmp_path))
    assert str(library_directory().parent) == f"{tmp_path.resolve()}/home/.local/state/panestria/worker-python"


def test_a_user_without_a_home_folder_works_without_the_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_home() -> Path:
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(compiled.Path, "home", no_home)
    assert compiled_library(DEFAULT_IMAGE) is None
    with pytest.raises(CompiledLibraryUnavailable, match="compiled_library_not_written"):
        prepare_compiled_library()


def test_the_copy_of_another_user_is_not_used(library: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prepare_compiled_library()
    another = os.getuid() + 1
    monkeypatch.setattr(compiled.os, "getuid", lambda: another)
    assert compiled_library(DEFAULT_IMAGE) is None


def test_docker_would_misread_a_comma(tmp_path: Path, library: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(compiled, "library_directory", lambda: tmp_path / "state,readonly=false" / "library")
    with pytest.raises(CompiledLibraryUnavailable, match="compiled_library_folder_unsafe"):
        prepare_compiled_library()


def test_a_change_while_it_is_read_is_noticed(library: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prepare_compiled_library()
    read = compiled.library_sha256

    def change_at_the_end(root: Path) -> str:
        whole = read(root)
        time.sleep(0.05)
        _write(root)
        return whole

    monkeypatch.setattr(compiled, "library_sha256", change_at_the_end)
    assert compiled_library(DEFAULT_IMAGE) is None


def test_a_copy_that_has_just_changed_is_read_every_time(library: Path) -> None:
    prepare_compiled_library()
    assert compiled_library(DEFAULT_IMAGE) == library and library not in compiled._verified


def test_an_unchanged_copy_is_read_once(library: Path, monkeypatch: pytest.MonkeyPatch, settled: None) -> None:
    prepare_compiled_library()
    monkeypatch.setattr(compiled, "library_sha256", lambda _root: pytest.fail("read again"))
    assert compiled_library(DEFAULT_IMAGE) == library


def test_a_copy_with_another_hash_is_thrown_away(library: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(compiled, "LIBRARY_SHA256", "f" * 64)
    with pytest.raises(CompiledLibraryUnavailable, match="compiled_library_unexpected"):
        prepare_compiled_library()
    assert names(library.parent) == []


def test_a_disk_that_may_not_hold_programs_is_not_used(library: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prepare_compiled_library()
    monkeypatch.setattr(compiled.os, "statvfs", lambda _path: SimpleNamespace(f_flag=os.ST_NOEXEC))
    assert compiled_library(DEFAULT_IMAGE) is None  # The library has compiled C modules, too.


def test_what_a_stopped_process_left_is_removed_after_an_hour(library: Path) -> None:
    prepare_compiled_library()  # It is also removed if there is a good copy.
    for name, age in ((".new-before", 4000), (".new-now", 10)):
        write_library(library.parent / name / "library")
        os.utime(library.parent / name, (time.time() - age,) * 2)
    assert prepare_compiled_library() == "present"
    assert sorted(path.name for path in library.parent.iterdir()) == [".lock", ".new-now", "library"]


@pytest.mark.parametrize(
    "outcome,code",
    [
        (FileNotFoundError("docker"), "docker_unavailable"),
        (subprocess.TimeoutExpired("docker", 1), "compiled_library_timeout"),
        (subprocess.CompletedProcess([], 125), "compiled_library_failed"),
    ],
)
def test_docker_failures_have_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: object, code: str
) -> None:
    commands = []

    def run(command: list[str], **_: object) -> object:
        commands.append(command)
        if isinstance(outcome, Exception):  # A Docker that hangs also hangs when the container is to be removed.
            raise outcome
        return outcome

    monkeypatch.setattr(compiled.subprocess, "run", run)
    with pytest.raises(CompiledLibraryUnavailable, match=code):
        compiled._compile(tmp_path)
    started = commands[0]
    for needed in (["--network", "none"], ["--pull", "never"], ["--cap-drop", "ALL"], ["--read-only"]):
        assert any(started[i : i + len(needed)] == needed for i in range(len(started)))
    assert started.count("--mount") == 1 and DEFAULT_IMAGE in started
    removed = [command for command in commands[1:] if command[1] == "rm"]
    assert len(removed) == (code == "compiled_library_timeout")
    assert all(command[-1] == started[started.index("--name") + 1] for command in removed)


def test_a_build_prepares_it_once_and_never_fails_because_of_it(monkeypatch: pytest.MonkeyPatch) -> None:
    called, done = [], threading.Event()

    def fail() -> None:
        called.append(threading.current_thread().name)
        done.set()
        raise CompiledLibraryUnavailable("docker_unavailable")

    monkeypatch.setattr(compiled, "_background", [])
    monkeypatch.setattr(compiled, "prepare_compiled_library", fail)
    compiled.prepare_in_background()
    compiled.prepare_in_background()
    assert done.wait(5)
    compiled._background[0].join(5)
    assert called == ["panestria-compiled-library"]


def test_a_build_without_a_thread_to_spare_goes_on(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(_thread: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(compiled, "_background", [])
    monkeypatch.setattr(threading.Thread, "start", refuse)
    compiled.prepare_in_background()
    assert compiled._background == []  # The next Build tries again.


@pytest.mark.parametrize("problem", [None, "compiled_library_failed"])
def test_the_setup_command_reports_it(monkeypatch: pytest.MonkeyPatch, problem: str | None) -> None:
    def prepare() -> str:
        if problem:
            raise CompiledLibraryUnavailable(problem)
        return "compiled"

    monkeypatch.setattr(images, "_docker", lambda *_args, **_options: subprocess.CompletedProcess([], 0))
    monkeypatch.setattr("panestria.cli.sandbox.prepare_compiled_library", prepare)
    result = CliRunner().invoke(app, ["sandbox", "prepare-image"])
    assert result.exit_code == 0  # The image is what workers need.
    assert json.loads(result.stdout) == {
        "status": "present",
        "image": DEFAULT_IMAGE,
        "compiled_library": problem or "compiled",
    }
