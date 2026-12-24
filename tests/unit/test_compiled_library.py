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
from panestria.sandbox import compiled, images
from panestria.sandbox.compiled import CompiledLibraryUnavailable, compiled_library, prepare_compiled_library
from panestria.sandbox.profiles import DEFAULT_IMAGE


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


def test_it_is_made_once_and_only_for_the_pinned_image(library: Path) -> None:
    assert compiled_library(DEFAULT_IMAGE) is None
    assert prepare_compiled_library() == "compiled" and prepare_compiled_library() == "present"
    assert compiled_library(DEFAULT_IMAGE) == library
    assert compiled_library("python@sha256:" + "0" * 64) is None
    assert [path.name for path in library.parent.iterdir()] == ["library"]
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


def _replace_by_a_link(library: Path) -> None:
    (library.parent / "elsewhere.py").write_text("A = 1\n")
    (library / "abc.py").unlink()
    (library / "abc.py").symlink_to(library.parent / "elsewhere.py")


def _make_writable(library: Path) -> None:
    (library / "abc.py").chmod(0o666)


def _open_to_others(library: Path) -> None:
    library.chmod(0o775)


def _link_the_folder(library: Path) -> None:
    library.rename(library.with_name("moved"))
    library.symlink_to(library.with_name("moved"), target_is_directory=True)


@pytest.fixture
def settled(monkeypatch: pytest.MonkeyPatch) -> None:
    """As if every file had been written long ago."""
    monkeypatch.setattr(compiled, "_SETTLED_SECONDS", -60.0)


@pytest.mark.parametrize(
    "change", [_write, _add, _remove, _replace_by_a_link, _make_writable, _open_to_others, _link_the_folder]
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
    assert prepare_compiled_library() == "compiled" and (library / "abc.py").read_text() == "A = 1\n"
    assert [path.name for path in library.parent.iterdir()] == ["library"]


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
    assert list(library.parent.iterdir()) == []


def test_a_disk_that_may_not_hold_programs_is_not_used(library: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prepare_compiled_library()
    monkeypatch.setattr(compiled.os, "statvfs", lambda _path: SimpleNamespace(f_flag=os.ST_NOEXEC))
    assert compiled_library(DEFAULT_IMAGE) is None  # The library has compiled C modules, too.


def test_what_a_stopped_process_left_is_removed_after_an_hour(library: Path) -> None:
    library.parent.mkdir(mode=0o700)
    for name, age in ((".new-old", 4000), (".new-now", 10)):
        write_library(library.parent / name / "library")
        os.utime(library.parent / name, (time.time() - age,) * 2)
    prepare_compiled_library()
    assert sorted(path.name for path in library.parent.iterdir()) == [".new-now", "library"]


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
        if isinstance(outcome, Exception) and command[1] == "run":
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
