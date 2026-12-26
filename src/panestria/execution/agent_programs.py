"""Panestria's own copies of the vendors' programs. An agent only ever runs these, and only with a tested hash.

The owner installs and updates the vendor's program as always. That one is never changed and never run.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import shutil
import stat
import tempfile
import time
from collections.abc import Collection, Mapping
from pathlib import Path

from panestria.fsutil import LocalStateUnavailable, private_dir
from panestria.kernel.errors import KernelDenied

_MODE = 0o500  # Of a copy: it can be started, and nobody writes in it.
_KILLED_SECONDS = 3600.0  # Nobody copies for so long. It was killed.


class AgentPrograms:
    """`folder` is private and only for them. Each copy has its SHA-256 as its name."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder
        self._known: dict[str, tuple[int, ...]] = {}  # Those whose hash was right, and what they looked like.

    def prepare(self) -> None:
        try:
            private_dir(self._folder)
        except (LocalStateUnavailable, OSError):
            raise KernelDenied("agent_state_not_private") from None

    def have(self, files: Mapping[str, str]) -> bool:
        """Each is read once, and again when anything about the file has changed."""
        return all(self._is_good(self._folder / sha256) for sha256 in files.values())

    def paths(self, files: Mapping[str, str]) -> dict[str, Path]:
        if not self.have(files):
            raise KernelDenied("agent_program_missing")
        return {name: self._folder / sha256 for name, sha256 in files.items()}

    def _is_good(self, path: Path) -> bool:
        try:
            info = path.lstat()
            looks = (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            if self._known.get(path.name) != looks:
                if info.st_mode != stat.S_IFREG | _MODE or _sha256(path) != path.name:
                    return False
                self._known[path.name] = looks
        except OSError:
            return False
        return True

    def keep(self, files: Mapping[str, str], installed: Path) -> None:
        """Copy these from a folder of the owner. The copy is what is checked, because only the copy is used."""
        self.prepare()
        for name, sha256 in files.items():
            with tempfile.TemporaryDirectory(prefix=".new-", dir=self._folder) as new:
                copy = Path(new, name)
                try:
                    shutil.copyfile(installed / name, copy)
                except (FileNotFoundError, NotADirectoryError):
                    raise KernelDenied("agent_program_not_installed") from None
                copy.chmod(_MODE)
                if _sha256(copy) != sha256:
                    raise KernelDenied("agent_program_not_tested")
                copy.rename(self._folder / sha256)

    def forget_others(self, tested: Collection[str]) -> None:
        """Remove what this Panestria does not use any more. A program that runs from such a copy goes on."""
        for path in self._folder.iterdir():
            with contextlib.suppress(FileNotFoundError):  # Somebody else has just removed it.
                if re.fullmatch("[0-9a-f]{64}", path.name) and path.name not in tested:
                    path.unlink()
                elif path.name.startswith(".new-") and time.time() - path.stat().st_mtime > _KILLED_SECONDS:
                    shutil.rmtree(path)


def folder_of(command: str, named: Path | None = None) -> Path:
    """Where the program is that this command starts, or that is in the folder that the owner names."""
    found = shutil.which(command) if named is None else named if named.is_file() else named / command
    if found is None:
        raise KernelDenied("agent_program_not_installed")
    return Path(os.path.realpath(found)).parent  # The vendor may have made a link to it.


def _sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()
