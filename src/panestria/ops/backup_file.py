"""The one file of a backup: a ZIP archive without compression, with a manifest of everything in it.

The last 64 bytes are the SHA-256 of all bytes before them, so a change anywhere is found. That protects against damage,
not against somebody who makes a wrong backup on purpose: restore only a backup that you made yourself.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import os
import secrets
import stat
import zipfile
from collections.abc import Iterable, Iterator
from pathlib import Path, PurePosixPath
from typing import IO, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

CHUNK_BYTES = 1024 * 1024
MANIFEST, DUMP = "manifest.json", "database.dump"
_MOST_PARTS, _MOST_MANIFEST_BYTES = 500_000, 256 * 1024 * 1024
_SEAL = b"sha256:"
_UNFINISHED = ".panestria-backup-"


class BackupRejected(Exception):
    """``details`` tells the owner where to look: paths, never contents."""

    def __init__(self, code: str, **details: str) -> None:
        self.code, self.details = code, details
        super().__init__(code)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class Part(_Model):
    name: str
    size: int = Field(ge=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    mode: int = Field(ge=0, le=0o700)


class Folder(_Model):
    name: str
    mode: int = Field(ge=0, le=0o700)


class Manifest(_Model):
    format: Literal[1] = 1
    panestria_version: str
    schema_revision: str
    created_at: str
    # Where the parts were, so that a restore puts them there again.
    installation: str
    build_config: str | None = None
    research_config: str | None = None
    rows: dict[str, int]
    folders: list[Folder]
    parts: list[Part]


def _name(name: str) -> str:
    """A path inside the archive that stays inside the folder where it is unpacked."""
    if (
        not name
        or name != str(PurePosixPath(name))
        or name.startswith("/")
        or ".." in PurePosixPath(name).parts
        or "\0" in name
        or not (name == DUMP or name.startswith(("local/", "build/", "research/")))
    ):
        raise BackupRejected("backup_unsafe_name")
    return name


def _write_failed(error: OSError) -> BackupRejected:
    full = error.errno in {errno.ENOSPC, errno.EDQUOT, errno.EFBIG}
    return BackupRejected("backup_disk_full" if full else "backup_write_failed")


def _digest(stream: IO[bytes], size: int) -> str:
    stream.seek(0)
    digest = hashlib.sha256()
    while size > 0:
        chunk = stream.read(min(CHUNK_BYTES, size))
        if not chunk:
            raise BackupRejected("backup_damaged")
        digest.update(chunk)
        size -= len(chunk)
    return digest.hexdigest()


def _remove_unfinished(folder: Path) -> None:
    """What a killed backup left. One that is still being written holds its lock."""
    for path in folder.glob(_UNFINISHED + "*"):
        try:
            descriptor = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            continue
        try:
            if stat.S_ISREG(os.fstat(descriptor).st_mode) and os.fstat(descriptor).st_uid == os.getuid():
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                path.unlink(missing_ok=True)
        except OSError:
            pass
        finally:
            os.close(descriptor)


class BackupWriter:
    """Write under another name. The file gets its own name only when ``publish`` finds that it is complete."""

    def __init__(self, target: Path) -> None:
        self.target = target
        if os.path.lexists(target):
            raise BackupRejected("backup_file_exists")
        self.path = target.parent / f"{_UNFINISHED}{secrets.token_hex(8)}"
        self.parts: list[Part] = []
        self.folders: list[Folder] = []
        try:
            _remove_unfinished(target.parent)
            descriptor = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except OSError:
            raise BackupRejected("backup_folder_unavailable") from None
        self._stream = os.fdopen(descriptor, "w+b")
        self._archive: zipfile.ZipFile | None = None
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            if stat.S_IMODE(os.fstat(descriptor).st_mode) != 0o600:  # A USB stick, for example, has no permissions.
                raise BackupRejected("backup_folder_not_private")
            self._archive = zipfile.ZipFile(self._stream, "w", zipfile.ZIP_STORED)
        except BaseException:
            self.discard()
            raise

    def folder(self, name: str, mode: int) -> None:
        self.folders.append(Folder(name=_name(name), mode=mode & 0o700))

    def add(self, name: str, chunks: Iterable[bytes], mode: int = 0o600) -> None:
        if len(self.parts) >= _MOST_PARTS:
            raise BackupRejected("backup_too_many_files")
        digest, size = self._put(_name(name), chunks)
        self.parts.append(Part(name=name, size=size, sha256=digest, mode=mode & 0o700))

    def _put(self, name: str, chunks: Iterable[bytes]) -> tuple[str, int]:
        info = zipfile.ZipInfo(name)
        info.external_attr = (stat.S_IFREG | 0o600) << 16
        digest, size = hashlib.sha256(), 0
        source = iter(chunks)  # Its own errors are about what it reads, not about this file.
        assert self._archive is not None
        try:
            entry = self._archive.open(info, "w", force_zip64=True)
        except OSError as error:
            raise _write_failed(error) from None
        try:
            while (chunk := next(source, None)) is not None:
                digest.update(chunk)
                size += len(chunk)
                try:
                    entry.write(chunk)
                except OSError as error:
                    raise _write_failed(error) from None
        finally:
            try:
                entry.close()
            except OSError as error:
                raise _write_failed(error) from None
        return digest.hexdigest(), size

    def close(self, manifest: Manifest) -> None:
        body = manifest.model_dump_json().encode()
        if len(body) > _MOST_MANIFEST_BYTES:
            raise BackupRejected("backup_too_many_files")
        self._put(MANIFEST, [body])
        assert self._archive is not None
        try:
            self._archive.comment = _SEAL + b"0" * 64
            self._archive.close()
            size = self._stream.seek(0, os.SEEK_END) - 64
            digest = _digest(self._stream, size)
            self._stream.seek(size)
            self._stream.write(digest.encode())
            self._stream.flush()
            os.fsync(self._stream.fileno())
        except OSError as error:
            raise _write_failed(error) from None

    def publish(self) -> None:
        try:
            os.link(self.path, self.target)  # Unlike a rename, this never replaces a file.
        except FileExistsError:
            raise BackupRejected("backup_file_exists") from None
        except OSError as error:
            raise _write_failed(error) from None
        self.discard()
        folder = os.open(self.target.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)

    def discard(self) -> None:
        self.path.unlink(missing_ok=True)
        if self._archive is not None:
            self._archive.fp = None  # Or it would write its end when Python deletes it.
        try:
            self._stream.close()
        except OSError:
            pass  # The disk is full, and what was not written yet is not wanted.


class BackupFile:
    """A complete backup. Opening it refuses one that is damaged, incomplete or not made by Panestria."""

    def __init__(self, path: Path) -> None:
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            raise BackupRejected("backup_file_unavailable") from None
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            os.close(descriptor)
            raise BackupRejected("backup_file_unavailable")
        self._stream = os.fdopen(descriptor, "rb")
        try:
            self.size = os.fstat(descriptor).st_size
            self._require_seal()
            self._archive = zipfile.ZipFile(self._stream)
            self.manifest = self._read_manifest()
            self.parts = {part.name: part for part in self.manifest.parts}
        except BackupRejected:
            self.close()
            raise
        except (zipfile.BadZipFile, ValidationError, ValueError, OSError, NotImplementedError):
            self.close()
            raise BackupRejected("backup_damaged") from None

    def __enter__(self) -> BackupFile:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._stream.close()

    def _require_seal(self) -> None:
        length = len(_SEAL) + 64
        if self.size <= length:
            raise BackupRejected("backup_damaged")
        self._stream.seek(self.size - length)
        seal = self._stream.read(length)
        self.sha256 = _digest(self._stream, self.size - 64)
        if seal != _SEAL + self.sha256.encode():
            raise BackupRejected("backup_damaged")

    def _read_manifest(self) -> Manifest:
        entries = self._archive.infolist()
        # Nothing is compressed. So the parts cannot be larger than the file, also if two of them share the same bytes.
        if len(entries) > _MOST_PARTS + 1 or sum(entry.file_size for entry in entries) > self.size:
            raise BackupRejected("backup_too_large")
        for entry in entries:
            kind = stat.S_IFMT(entry.external_attr >> 16)
            if entry.compress_type != zipfile.ZIP_STORED or entry.is_dir() or kind != stat.S_IFREG:
                raise BackupRejected("backup_unsafe_entry")  # Also a link or a device.
        names = [entry.filename for entry in entries]
        if names.count(MANIFEST) != 1 or self._archive.getinfo(MANIFEST).file_size > _MOST_MANIFEST_BYTES:
            raise BackupRejected("backup_damaged")
        manifest = Manifest.model_validate_json(self._archive.read(MANIFEST))
        promised = [_name(part.name) for part in manifest.parts]
        for folder in manifest.folders:
            _name(folder.name)
        if len(set(names)) != len(names) or sorted([MANIFEST, *promised]) != sorted(names) or DUMP not in promised:
            raise BackupRejected("backup_damaged")
        return manifest

    def read(self, name: str) -> Iterator[bytes]:
        """The part, and at its end an error if it is not the one that the manifest promises."""
        part, digest, size = self.parts[name], hashlib.sha256(), 0
        try:
            with self._archive.open(name) as stream:
                while chunk := stream.read(CHUNK_BYTES):
                    digest.update(chunk)
                    size += len(chunk)
                    yield chunk
        except (zipfile.BadZipFile, OSError, EOFError):
            raise BackupRejected("backup_damaged") from None
        if (size, digest.hexdigest()) != (part.size, part.sha256):
            raise BackupRejected("backup_damaged")

    def content(self, name: str, limit: int = 16 * 1024) -> bytes:
        """A small part: settings or a token."""
        if name not in self.parts or self.parts[name].size > limit:
            raise BackupRejected("backup_damaged")
        return b"".join(self.read(name))

    def check_parts(self) -> None:
        for name in self.parts:
            for _ in self.read(name):
                pass
