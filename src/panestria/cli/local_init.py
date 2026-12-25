"""Private first-run files, stable identities and explicit offline-only setup."""

import fcntl
import json
import os
import secrets
import shlex
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
from uuid import UUID, uuid4

from panestria.config_local import (
    LocalApplicationRejected,
    LocalApplicationSettings,
    load_local_settings,
)
from panestria.fsutil import staged, write_private


@contextmanager
def first_run_files(
    directory: Path, model_cache: Path, port: int, owner_and_project: tuple[UUID, UUID] | None = None
) -> Iterator[LocalApplicationSettings]:
    """Hold one initialization lock through DB commit; never replace existing files.

    With ``owner_and_project``, the folder is one of an installation, and only its settings are lost.
    """
    if (
        not directory.is_absolute()
        or directory.resolve() != directory
        or not model_cache.is_absolute()
        or model_cache.is_symlink()
        or not 1 <= port <= 65535
    ):
        raise LocalApplicationRejected("local_init_path_or_port_invalid")
    if not model_cache.is_dir() or {p.name for p in model_cache.iterdir()} != {"blobs", "manifests"}:
        raise LocalApplicationRejected("dedicated_model_cache_required")
    if directory.is_relative_to(model_cache.resolve()) or model_cache.resolve().is_relative_to(directory):
        raise LocalApplicationRejected("local_path_overlap")
    # Linux takes at most 107 bytes for the name of a socket, so no question would ever reach the model.
    model_socket = os.fsencode(directory / "runtime/model/model.sock")
    if len(model_socket) > 107 and not (directory / "local.json").exists():
        raise LocalApplicationRejected("local_runtime_path_too_long")
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise LocalApplicationRejected("local_directory_must_be_private")
    descriptor = os.open(directory / ".init.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise LocalApplicationRejected("local_file_must_be_private")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LocalApplicationRejected("local_initialization_busy") from None
        path, token = directory / "local.json", directory / "local.token"
        if not path.exists():
            # An interrupted first run leaves only these. Nothing knows its token yet, so it can be used.
            left = {".init.lock", token.name, staged(token).name, staged(path).name}
            if owner_and_project is None and not {p.name for p in directory.iterdir()} <= left:
                raise LocalApplicationRejected("local_initialization_directory_not_empty")
            owner_id, project_id = owner_and_project or (uuid4(), uuid4())
            config = LocalApplicationSettings(
                schema_version=1,
                owner_id=owner_id,
                project_id=project_id,
                bind_port=port,
                token_file=token,
                model_cache=model_cache,
                runtime_directory=directory / "runtime",
            )
            if not os.path.lexists(token):
                write_private(token, secrets.token_urlsafe(32).encode() + b"\n")
            # The settings come last, and before any effect in the database. So they are complete once they exist,
            # and are never replaced by another random identity.
            write_private(path, config.model_dump_json(indent=2).encode() + b"\n")
        config, _ = load_local_settings(path)
        if (
            config.model_cache != model_cache
            or config.bind_port != port
            or config.bind_host != "127.0.0.1"
            or config.token_file != directory / "local.token"
            or config.runtime_directory != directory / "runtime"
        ):
            raise LocalApplicationRejected("local_initialization_configuration_conflict")
        yield config
    finally:
        os.close(descriptor)


def configured_message(directory: Path, receipt: dict[str, object]) -> str:
    config = shlex.quote(str(directory / "local.json"))
    return json.dumps(
        {
            "schema_version": 1,
            "status": "CONFIGURED",
            **receipt,
            "server_started": False,
            "next_steps": [
                "panestria local serve --config " + config,
                "panestria tui --config " + config,
            ],
        }
    )
