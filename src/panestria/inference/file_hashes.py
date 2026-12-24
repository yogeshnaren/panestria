"""Hashes of the local model's and its engine's files, which outlast this program. Never of private content.

These files have up to 4 GB together and hardly ever change, but every start of the model has to check them. So the
hash of a file is remembered, together with everything that shows a change: device, inode, size and both times. The
record is in the private folder of the model's lock, and only the holder of that lock uses it.
See docs/design/123-REMEMBERED-MODEL-FILES.md for what this trusts.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import stat
import tempfile
import time
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

RECORD = "model-files.json"
# Read everything again once a week: a damaged disk changes bytes, but no times.
_SECONDS = 7 * 24 * 3600
# A second change within one tick of the clock can keep the ctime, so a file that has just changed is not remembered.
_SETTLED_SECONDS = 2.0
_MAXIMUM_BYTES = 4 * 1024 * 1024
_State = tuple[int, int, int, int, int]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _File(_Strict):
    state: _State
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    read_at: float


class _Record(_Strict):
    # Raise this number after a change here that makes older entries doubtful. They are then ignored.
    schema_version: int = Field(default=1, ge=1, le=1)
    files: dict[str, _File] = {}


def _state(descriptor: int) -> _State:
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("model_file_not_regular")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class FileHashes:
    """Use it while you hold the model's lock. ``directory`` is the folder of the lock."""

    def __init__(self, directory: Path) -> None:
        self._path = directory / RECORD
        self._files: dict[str, _File] | None = None

    def of(self, path: Path) -> str:
        """The SHA-256 of a file. It is read only if it has changed, or was last read more than a week ago."""
        if self._files is None:
            self._files = self._load()
        descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
        with os.fdopen(descriptor, "rb") as stream:
            state, now = _state(descriptor), time.time()
            known = self._files.get(str(path))
            if known is not None and known.state == state and 0 <= now - known.read_at < _SECONDS:
                return known.sha256
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if _state(descriptor) == state and state[-1] / 1e9 + _SETTLED_SECONDS < now:
                self._files[str(path)] = _File(state=state, sha256=digest, read_at=now)
            else:
                self._files.pop(str(path), None)
        return digest

    def _load(self) -> dict[str, _File]:
        """The record, or nothing if it is missing, damaged, or open to other users."""
        try:
            descriptor = os.open(self._path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
            with os.fdopen(descriptor, "rb") as stream:
                info = os.fstat(descriptor)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                    return {}
                return dict(_Record.model_validate_json(stream.read(_MAXIMUM_BYTES)).files)
        except (OSError, ValidationError):
            return {}

    def save(self) -> None:
        """Replace the record as a whole. Without it, the next start only takes longer, so errors do not matter."""
        now = time.time()
        files = {path: file for path, file in (self._files or {}).items() if 0 <= now - file.read_at < _SECONDS}
        body = _Record(files=files).model_dump_json()
        with contextlib.suppress(OSError):
            descriptor, name = tempfile.mkstemp(prefix=f".{RECORD}-", dir=self._path.parent)  # Mode 0600.
            try:
                with os.fdopen(descriptor, "w") as stream:
                    stream.write(body)
                os.replace(name, self._path)
            except BaseException:
                os.unlink(name)
                raise
