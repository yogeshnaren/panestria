"""``pg_dump`` and ``pg_restore`` from the pinned PostgreSQL image, because a user has no matching client installed.

The password is the first line of the program's input. So it is in no command line, in no setting of the container and
in no log.
"""

from __future__ import annotations

import os
import subprocess
import threading
from collections.abc import Generator, Iterable
from contextlib import closing
from dataclasses import dataclass, field
from uuid import uuid4

import psycopg

from panestria.ops.backup_file import CHUNK_BYTES, BackupRejected

POSTGRES_IMAGE = "postgres@sha256:ca0bd484cb98bf4b24eb1010e73fb3fcbd6714d240fbc1a10eea5b7dbecb641d"  # See compose.yaml
_MAJOR_VERSION = 16
# A dump is compressed. One that unpacks to more than this is not one of ours.
_LEAST_TEXT_BYTES, _TEXT_BYTES_PER_BYTE = 1024**3, 100
_READ_PASSWORD = 'IFS= read -r PGPASSWORD; export PGPASSWORD; exec "$@"'


@dataclass(frozen=True)
class Server:
    host: str
    port: int
    user: str
    password: str = field(repr=False)

    @staticmethod
    def of(connection: psycopg.Connection[object]) -> Server:
        info = connection.info
        if info.server_version // 10000 > _MAJOR_VERSION:
            raise BackupRejected("database_version_not_supported")
        if "\n" in info.password:
            raise BackupRejected("database_password_not_supported")
        return Server(info.host, info.port, info.user, info.password)

    def options(self, database: str) -> list[str]:
        return [
            f"--host={self.host}",
            f"--port={self.port}",
            f"--username={self.user}",
            "--no-password",
            f"--dbname={database}",
        ]


def _docker(*arguments: str) -> int:
    try:
        return subprocess.run(["docker", *arguments], capture_output=True, timeout=30, check=False).returncode
    except (OSError, subprocess.TimeoutExpired):
        return -1


def require_image() -> None:
    if _docker("version") != 0:
        raise BackupRejected("docker_unavailable")
    if _docker("image", "inspect", POSTGRES_IMAGE) != 0:
        raise BackupRejected("postgres_image_missing")


def _run(program: list[str], *, server: Server | None, given: Iterable[bytes], refused: str) -> Generator[bytes]:
    """What the program writes. Without a server its container has no network."""
    name = f"panestria-database-copy-{uuid4().hex}"
    command = ["docker", "run", "--rm", "--interactive", "--name", name, "--label", "panestria.purpose=database-copy"]
    # Without "none", Docker would keep the whole database in the container's log.
    command += ["--pull", "never", "--log-driver", "none", "--network", "none" if server is None else "host"]
    command += ["--user", f"{os.getuid()}:{os.getgid()}", "--read-only", "--tmpfs", "/tmp", "--cap-drop", "ALL"]
    command += ["--security-opt", "no-new-privileges", "--entrypoint", "/bin/sh", POSTGRES_IMAGE]
    process = subprocess.Popen(
        [*command, "-c", _READ_PASSWORD, "sh", *program],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,  # Its messages can quote rows.
        start_new_session=True,  # Ctrl-C ends this program first, and then it removes the container.
    )
    assert process.stdin is not None and process.stdout is not None
    entrance, failures = process.stdin, list[BaseException]()

    def feed() -> None:
        try:
            with entrance:
                entrance.write(("" if server is None else server.password).encode() + b"\n")
                for chunk in given:
                    entrance.write(chunk)
        except BrokenPipeError:
            pass  # The program has ended already, and its exit code says why.
        except Exception as error:
            failures.append(error)
            process.kill()

    feeder = threading.Thread(target=feed, daemon=True)
    feeder.start()
    try:
        while chunk := process.stdout.read(CHUNK_BYTES):
            yield chunk
        process.wait()
        feeder.join()
        if failures:
            raise failures[0]
        if process.returncode != 0:
            raise BackupRejected(refused)
    finally:
        if process.returncode != 0:
            process.kill()
            _docker("rm", "--force", "--volumes", name)
        process.wait()
        process.stdout.close()


def dump(server: Server, database: str, snapshot: str) -> Generator[bytes]:
    """The database as the transaction sees it that exported ``snapshot`` and is still open. Close it in any case."""
    program = ["pg_dump", "--format=custom", "--no-owner", "--no-acl", "--lock-wait-timeout=60000"]
    program += [f"--snapshot={snapshot}", *server.options(database)]
    return _run(program, server=server, given=(), refused="database_dump_failed")


def load(server: Server, database: str, dumped: Iterable[bytes]) -> None:
    """All of the dump, or nothing."""
    program = ["pg_restore", "--no-owner", "--no-acl", "--single-transaction", "--exit-on-error"]
    command = [*program, *server.options(database)]
    with closing(_run(command, server=server, given=dumped, refused="database_load_failed")) as output:
        for _ in output:
            pass


def require_readable(dumped: Iterable[bytes], size: int) -> None:
    """Turn the whole dump into SQL and throw it away. It reads every row, and no database is needed."""
    written, most = 0, max(_LEAST_TEXT_BYTES, size * _TEXT_BYTES_PER_BYTE)
    command = ["pg_restore", "--file=-"]
    with closing(_run(command, server=None, given=dumped, refused="backup_dump_unreadable")) as output:
        for chunk in output:
            written += len(chunk)
            if written > most:
                raise BackupRejected("backup_too_large")
