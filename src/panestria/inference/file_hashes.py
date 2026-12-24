"""Hashes of the local model's and its engine's files, which outlast this program. Never of private content.

These files have up to 4 GB together and hardly ever change, but every start of the model has to check them. So the
hash of a file is remembered, together with everything that shows a change (see panestria.file_reading). The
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

from panestria.file_reading import FileState, Reading, file_state

RECORD = "model-files.json"
# Read everything again once a week: a damaged disk changes bytes, but no times.
_SECONDS = 7 * 24 * 3600
_MAXIMUM_BYTES = 4 * 1024 * 1024


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _File(_Strict):
    state: FileState
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    read_at: float


class _Record(_Strict):
    # Raise this number after a change here that makes older entries doubtful. They are then ignored.
    schema_version: int = Field(default=1, ge=1, le=1)
    files: dict[str, _File] = {}


def _is_recent(file: _File) -> bool:
    return 0 <= time.time() - file.read_at < _SECONDS


def _is_on_the_disk(descriptor: int) -> bool:
    """What was read can still be only in memory. After a power loss, the file would be another one with this state."""
    try:
        os.fsync(descriptor)
    except OSError:
        return False
    return True


class FileHashes:
    """Use it while you hold the model's lock. ``directory`` is the folder of the lock."""

    def __init__(self, directory: Path) -> None:
        self._path = directory / RECORD
        self._files: dict[str, _File] | None = None

    def of(self, path: Path) -> str:
        """The SHA-256 of a file. It is read only if it has changed, or was last read more than a week ago."""
        if self._files is None:
            self._files = self._load()
        with path.open("rb") as stream:
            descriptor = stream.fileno()
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ValueError("model_file_not_regular")
            known = self._files.get(str(path))
            if known is not None and known.state == file_state(descriptor) and _is_recent(known):
                return known.sha256
            reading = Reading(descriptor)
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if reading.can_be_remembered() and _is_on_the_disk(descriptor):
                self._files[str(path)] = _File(state=reading.state, sha256=digest, read_at=reading.began)
            else:
                self._files.pop(str(path), None)
        return digest

    def _load(self) -> dict[str, _File]:
        """The record, or nothing if it is missing, damaged, or open to other users."""
        try:
            # A link is refused, and something that is no file does not make the start wait.
            flags = os.O_NOFOLLOW | os.O_NONBLOCK
            with open(self._path, "rb", opener=lambda path, usual: os.open(path, usual | flags)) as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                    return {}
                return dict(_Record.model_validate_json(stream.read(_MAXIMUM_BYTES)).files)
        except (OSError, ValidationError):
            return {}

    def save(self) -> None:
        """Replace the record as a whole. Without it, the next start only takes longer, so errors do not matter."""
        if self._files is None:
            return  # Nobody asked for a hash, so the record was not even read.
        files = {path: file for path, file in self._files.items() if _is_recent(file)}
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
