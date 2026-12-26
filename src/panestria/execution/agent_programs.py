"""Panestria's own copies of the vendors' programs. An agent only ever runs these, and only with a tested hash.

The owner installs and updates the vendor's program as always. That one is never changed and never run.
"""

from __future__ import annotations

import hashlib
import re
import shutil
import stat
import tempfile
import time
from collections.abc import Collection, Mapping
from pathlib import Path

from panestria.fsutil import private_dir
from panestria.kernel.errors import KernelDenied

_KILLED_SECONDS = 3600.0  # Nobody copies for so long. It was killed.


class AgentPrograms:
    """`folder` is private and only for them. Each copy has its SHA-256 as its name."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder
        self._known: dict[str, tuple[int, ...]] = {}  # Those whose hash was right, and what they looked like.

    def paths(self, files: Mapping[str, str]) -> dict[str, Path]:
        """Where these are. Each is read once, and again when anything about the file has changed."""
        paths = {name: self._folder / sha256 for name, sha256 in files.items()}
        for path in paths.values():
            try:
                info = path.lstat()
                looks = (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                if self._known.get(path.name) != looks:
                    if not stat.S_ISREG(info.st_mode) or _sha256(path) != path.name:
                        raise KernelDenied("agent_program_missing")
                    self._known[path.name] = looks
            except OSError:
                raise KernelDenied("agent_program_missing") from None
        return paths

    def keep(self, files: Mapping[str, str], installed: Path) -> None:
        """Copy these from a folder of the owner. The copy is what is checked, because only the copy is used."""
        private_dir(self._folder)
        for name, sha256 in files.items():
            with tempfile.TemporaryDirectory(prefix=".new-", dir=self._folder) as new:
                copy = Path(new, name)
                try:
                    shutil.copyfile(installed / name, copy)
                except (FileNotFoundError, NotADirectoryError):
                    raise KernelDenied("agent_program_not_installed") from None
                copy.chmod(0o500)
                if _sha256(copy) != sha256:
                    raise KernelDenied("agent_program_not_tested")
                copy.rename(self._folder / sha256)

    def forget_others(self, tested: Collection[str]) -> None:
        """Remove what this Panestria does not use any more. A program that runs from such a copy goes on."""
        for path in self._folder.iterdir():
            if re.fullmatch("[0-9a-f]{64}", path.name) and path.name not in tested:
                path.unlink()
            elif path.name.startswith(".new-") and time.time() - path.stat().st_mtime > _KILLED_SECONDS:
                shutil.rmtree(path)


def folder_of(command: str) -> Path:
    """Where the owner has installed the program that this command starts."""
    found = shutil.which(command)
    if found is None:
        raise KernelDenied("agent_program_not_installed")
    return Path(found).resolve().parent


def _sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()
