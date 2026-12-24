"""Cached hashes of public trusted runtime artifacts, never private content."""

import hashlib
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=4096)
def _file_hash(path: str, identity: tuple[int, ...]) -> str:
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def file_identity(path: Path) -> tuple[int, ...]:
    """Inode/size/mtime/ctime: another one means that the bytes may be others."""
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def artifact_hash(path: Path) -> str:
    identity = file_identity(path)
    if not path.is_file():
        raise ValueError("runtime_artifact_unavailable")
    return _file_hash(str(path), identity)
