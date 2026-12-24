"""The worker image's own Python library, with ready-compiled files.

The pinned image holds no compiled files, and a sandbox may not write them. So
every Python process in a sandbox compiled all that it imported. This module
copies the library out of the image once, lets the image's own Python compile
it, and gives sandboxes that copy read-only in place of the original.

The copy is outside every workspace. It is used only if every name, file and
permission in it has the hash below, which belongs to ``DEFAULT_IMAGE``.
Without it a sandbox works as before, only slower.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Literal
from uuid import uuid4

from panestria.sandbox.profiles import DEFAULT_IMAGE

LIBRARY = "/usr/local/lib/python3.12"
# Change it only together with DEFAULT_IMAGE or _COMPILE: see docs/design/122-COMPILED-SANDBOX-PYTHON.md.
LIBRARY_SHA256 = "b8f2d588054fc5c5d174566b12f0e4647d73be1443fd2f7fea509eca45ba7acf"
COMPILE_TIMEOUT_SECONDS = 180

# Runs in the image, without a network. One process and a fixed hash seed make the result the same everywhere.
# UNCHECKED_HASH: the hash below covers the sources too, so Python need not compare them at every import.
_COMPILE = f"""
import compileall, os, py_compile, re, shutil
shutil.copytree({LIBRARY!r}, "/out/library", symlinks=True)
compileall.compile_dir("/out/library", quiet=2, workers=1, stripdir="/out/library", prependdir={LIBRARY!r},
    rx=re.compile("/site-packages/"), invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
for folder, _, names in os.walk("/out/library", topdown=False):
    for name in names:
        path = os.path.join(folder, name)
        if not os.path.islink(path):
            os.chmod(path, 0o555 if os.stat(path).st_mode & 0o100 else 0o444)
    os.chmod(folder, 0o755 if folder == "/out/library" else 0o555)
"""

# A second change within one tick of the clock can keep the ctime, so a copy that has just changed is read each time.
_SETTLED_SECONDS = 2.0
# Folders beside the copy, for one that is being made and one that was replaced. A sandbox may still use the second, so
# it stays for longer than any sandbox may run.
_NEW, _OLD, _KEEP_ASIDE_SECONDS = ".new-", ".old-", 3600

CompiledStatus = Literal["present", "compiled"]
_Fingerprint = tuple[tuple[str, int, int, int, int, int, int], ...]
_lock = threading.Lock()
_verified: dict[Path, _Fingerprint] = {}
_background: list[threading.Thread] = []


class CompiledLibraryUnavailable(Exception):
    pass


def library_directory() -> Path:
    """Its address has no links or doubled slashes, because Docker reports a mount that way."""
    return (Path.home() / ".local/state/panestria/worker-python").resolve() / LIBRARY_SHA256[:16]


def _entries(root: Path) -> list[tuple[str, os.stat_result]]:
    """Every name under ``root``, in a fixed order. Raises OSError if something cannot be read."""
    found, pending = [], [""]
    while pending:
        folder = pending.pop()
        with os.scandir(root / folder) as listing:
            for entry in listing:
                name, info = os.path.join(folder, entry.name), entry.stat(follow_symlinks=False)
                found.append((name, info))
                if stat.S_ISDIR(info.st_mode):
                    pending.append(name)
    return sorted(found)


def _fingerprint(root: Path) -> _Fingerprint:
    return tuple(
        (name, info.st_mode, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        for name, info in _entries(root)
    )


def library_sha256(root: Path) -> str:
    """One hash of all names, kinds, permissions and contents."""
    whole = hashlib.sha256()
    for name, info in _entries(root):
        if stat.S_ISREG(info.st_mode):
            with (root / name).open("rb") as stream:
                content = hashlib.file_digest(stream, "sha256").hexdigest()
        elif stat.S_ISLNK(info.st_mode):
            content = os.readlink(root / name)
        else:
            content = ""
        whole.update(os.fsencode(f"{name}\0{info.st_mode:o}\0{content}\0"))
    return whole.hexdigest()


def _private(folder: Path) -> bool:
    """A real folder of this user that no other user can change."""
    info = folder.lstat()
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o022


def _usable_place(folder: Path) -> bool:
    """Nobody else can put something in its place, the disk may hold programs, and Docker accepts the address."""
    return (
        _private(folder)
        and _private(folder.parent)
        and "," not in str(folder)
        and not os.statvfs(folder).f_flag & os.ST_NOEXEC
    )


def _compile(folder: Path) -> None:
    """Let the image's own Python write ``folder``/library. It gets nothing else of the host, and no network."""
    name = f"panestria-compile-{uuid4().hex}"
    command = [
        *("docker", "run", "--rm", "--name", name, "--label", "panestria.purpose=compile-library"),
        *("--pull", "never", "--network", "none", "--read-only", "--log-driver", "none"),
        *("--cap-drop", "ALL", "--security-opt", "no-new-privileges=true", "--user", f"{os.getuid()}:{os.getgid()}"),
        *("--memory", "512m", "--memory-swap", "512m", "--cpus", "1", "--pids-limit", "32"),
        *("--mount", f"type=bind,src={folder},dst=/out", "--env", "PYTHONHASHSEED=0", "--workdir", "/"),
        *("--entrypoint", "/usr/local/bin/python", DEFAULT_IMAGE, "-B", "-S", "-c", _COMPILE),
    ]
    try:
        done = subprocess.run(command, capture_output=True, timeout=COMPILE_TIMEOUT_SECONDS, check=False)
    except OSError:
        raise CompiledLibraryUnavailable("docker_unavailable") from None
    except subprocess.TimeoutExpired:
        with suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run(["docker", "rm", "--force", "--volumes", name], capture_output=True, timeout=30, check=False)
        raise CompiledLibraryUnavailable("compiled_library_timeout") from None
    if done.returncode != 0:
        raise CompiledLibraryUnavailable("compiled_library_failed")


def remove_copy(folder: Path) -> None:
    """Delete a folder that holds copies. Their own folders do not allow that at first."""
    for parent, _, _ in os.walk(folder):
        os.chmod(parent, 0o700)
    shutil.rmtree(folder)


def compiled_library(image: str) -> Path | None:
    """The folder to mount over ``LIBRARY``, or None if this image has no copy that can be trusted.

    A process reads the whole copy once. After that it looks at every file's identity, size and times.
    """
    if image != DEFAULT_IMAGE:
        return None
    began = time.time()
    try:
        root = library_directory()
        with _lock:
            if not _private(root) or not _usable_place(root.parent):
                return None
            found = _fingerprint(root)
            if _verified.get(root) != found:
                _verified.pop(root, None)
                if library_sha256(root) != LIBRARY_SHA256 or _fingerprint(root) != found:
                    return None
                if max(entry[-1] for entry in found) / 1e9 + _SETTLED_SECONDS < began:
                    _verified[root] = found
            return root
    except (OSError, RuntimeError):  # RuntimeError: this user has no home folder.
        return None


@contextmanager
def _only_one_process(folder: Path) -> Iterator[None]:
    """Two processes must not replace each other's copy. The second one waits, and then finds the first one's."""
    descriptor = os.open(folder / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        deadline = time.monotonic() + COMPILE_TIMEOUT_SECONDS + 60
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise CompiledLibraryUnavailable("compiled_library_timeout") from None
                time.sleep(0.1)
        yield
    finally:
        os.close(descriptor)


def _tidy(folder: Path) -> None:
    """Delete replaced copies that no sandbox can still use, and what a stopped process left."""
    for prefix in (_NEW, _OLD):
        for left in folder.glob(prefix + "*"):
            with suppress(OSError):
                if left.lstat().st_mtime < time.time() - _KEEP_ASIDE_SECONDS:
                    remove_copy(left)


def prepare_compiled_library() -> CompiledStatus:
    """Make the copy if there is none that can be used. The image has to be here already; nothing is downloaded."""
    try:
        root = library_directory()
        # Each with its own mode: "parents=True" would open the first one, which also holds the model's lock, to others.
        root.parent.parent.parent.mkdir(parents=True, exist_ok=True)
        root.parent.parent.mkdir(mode=0o700, exist_ok=True)
        root.parent.mkdir(mode=0o700, exist_ok=True)
        if not _usable_place(root.parent):
            raise CompiledLibraryUnavailable("compiled_library_folder_unsafe")
        with _only_one_process(root.parent):
            _tidy(root.parent)
            if compiled_library(DEFAULT_IMAGE) is not None:
                return "present"
            folder = Path(tempfile.mkdtemp(prefix=_NEW, dir=root.parent))
            try:
                _compile(folder)
                if library_sha256(folder / "library") != LIBRARY_SHA256:
                    raise CompiledLibraryUnavailable("compiled_library_unexpected")
                if os.path.lexists(root):  # Damaged, but perhaps in use.
                    root.rename(Path(tempfile.mkdtemp(prefix=_OLD, dir=root.parent)) / "library")
                (folder / "library").rename(root)
            finally:
                remove_copy(folder)
    except (OSError, RuntimeError):
        raise CompiledLibraryUnavailable("compiled_library_not_written") from None
    if compiled_library(DEFAULT_IMAGE) is None:
        raise CompiledLibraryUnavailable("compiled_library_not_usable")
    return "compiled"


def prepare_in_background() -> None:
    """At the start of a Build, once per process. The Build does not wait, and works without the copy until then."""

    def prepare() -> None:
        try:
            prepare_compiled_library()
        except CompiledLibraryUnavailable:
            pass  # `panestria sandbox prepare-image` tells the owner why.

    with _lock:
        if _background:
            return
        thread = threading.Thread(target=prepare, daemon=True, name="panestria-compiled-library")
        try:
            thread.start()
        except RuntimeError:  # The computer has no thread to spare. The next Build tries again.
            return
        _background.append(thread)
