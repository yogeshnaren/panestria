"""The database of an installation: a PostgreSQL container that setup makes, with a volume of its own.

- Its name comes from the folder of the installation. A label in it proves that setup has made it; anything else with
  the same name is left alone.
- It runs as the user ``postgres``, without any capability and with a file system that it cannot change, apart from its
  volume. Only programs on this computer reach it, and only with the password.
- The password is only in ``database.url``. It is set through the container's own socket, so it is not in a process
  list, and not in what ``docker inspect`` shows.
- The port is chosen once, and is a part of the container. So it stays the same when the computer starts again.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import socket
import subprocess
import time
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path
from typing import Any

import psycopg
from psycopg.conninfo import conninfo_to_dict

from panestria import installation
from panestria.fsutil import write_private
from panestria.ops.folder import AGAIN, RECORD, Folder, SetupStopped

# The same as in compose.yaml, which an installed package does not have.
IMAGE = "postgres@sha256:ca0bd484cb98bf4b24eb1010e73fb3fcbd6714d240fbc1a10eea5b7dbecb641d"
USER = DATABASE = "panestria"
LABEL = "panestria.installation"
# PostgreSQL needs about 60 MB for one person. This is a limit for a small computer, not what it takes.
MEMORY = 512 * 1024 * 1024
HEALTHY_SECONDS = 120.0
_PSQL = ("psql", "--no-psqlrc", "--quiet", "--set", "ON_ERROR_STOP=1", "--username", USER, "--dbname", DATABASE)
_PASSWORD = re.compile(r"[A-Za-z0-9_-]{32,128}")
_PORT_IS_TAKEN = re.compile(r"port is already allocated|address already in use", re.IGNORECASE)


def name(folder: Path) -> str:
    """Of the container, and of its volume."""
    return "panestria-db-" + hashlib.sha256(str(folder).encode()).hexdigest()[:12]


def _docker(*command: str, text: str | None = None, **environment: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["docker", *command], input=text, stdin=None if text is not None else subprocess.DEVNULL,
            env={**os.environ, "LC_ALL": "C", **environment}, capture_output=True, text=True, timeout=60, check=False,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired):
        raise SetupStopped("docker_unavailable", "Docker does not answer", "Run `panestria doctor`.") from None


def _must(*command: str, **options: str) -> str:
    done = _docker(*command, **options)
    if done.returncode != 0:
        # What psql says could repeat its input, which is the password.
        why = "" if command[0] == "exec" else (done.stderr.strip().splitlines() or [""])[-1][:300]
        found = f"`docker {' '.join(command[: 1 if command[0] == 'exec' else 2])}` has failed for the database. {why}"
        raise SetupStopped("database_not_made", found.strip(), AGAIN)
    return done.stdout


def _inspect(folder: Path, kind: str) -> dict[str, Any] | None:
    """Our container or volume. None if there is none; an exception if somebody else has made it."""
    done = _docker(kind, "inspect", name(folder))
    if done.returncode != 0:
        if "no such" in done.stderr.lower():
            return None
        raise SetupStopped("docker_unavailable", "Docker does not answer", "Run `panestria doctor`.")
    found: dict[str, Any] = json.loads(done.stdout)[0]
    labels = (found["Config"] if kind == "container" else found)["Labels"] or {}
    if labels.get(LABEL) != str(folder):
        raise SetupStopped(
            "database_name_taken", f"There is a Docker {kind} with the name {name(folder)} that setup has not made",
            f"Look at it with `docker {kind} inspect {name(folder)}`, and rename or remove it if you do not need it.",
        )  # fmt: skip
    return found


def container(folder: Path) -> dict[str, Any] | None:
    return _inspect(folder, "container")


def volume(folder: Path) -> dict[str, Any] | None:
    return _inspect(folder, "volume")


def _own_address(address: str | None) -> tuple[str, int] | None:
    """Password and port, if this is an address as setup writes it."""
    host = r"(?:127\.0\.0\.1|localhost)"
    match = re.fullmatch(rf"postgresql://{USER}:({_PASSWORD.pattern})@{host}:(\d+)/{DATABASE}", address or "")
    return None if match is None else (match[1], int(match[2]))


def _published_port(found: dict[str, Any]) -> int:
    return int(found["HostConfig"]["PortBindings"]["5432/tcp"][0]["HostPort"])


def _names_port_of(found: dict[str, Any], address: str) -> bool:
    """Whether the address names the port of this container, however the owner has written it."""
    with suppress(psycopg.Error, OSError, ValueError):
        parts = conninfo_to_dict(address)
        host, port = parts.get("hostaddr") or parts.get("host"), int(parts.get("port") or 5432)
        if host and port == _published_port(found):
            places = socket.getaddrinfo(str(host), port, socket.AF_INET, socket.SOCK_STREAM)
            return any(place[4][0] in ("127.0.0.1", "0.0.0.0") for place in places)
    return False


def _leads_to(found: dict[str, Any], address: str) -> bool:
    """Whether this is the address of this container. While it does not run, another program can have its port."""
    is_certain = found["State"]["Running"] or _own_address(address) is not None
    return is_certain and _names_port_of(found, address)


def belongs_to_setup(folder: Folder, address: str | None) -> bool:
    """False if the owner has stored the address of another database. Setup then uses that one, and makes none."""
    if address is None:
        return True
    found = container(folder.path)
    if found is not None and _leads_to(found, address):
        return True
    return folder.has_written(address) and (found is not None or volume(folder.path) is not None)


def may_be_here(folder: Path, address: str) -> bool:
    """Whether an address that is not surely one of setup can still name the database of setup, which does not run."""
    found = container(folder)
    if found is None:
        return volume(folder) is not None
    return not found["State"]["Running"] and _names_port_of(found, address)


def _of_every_folder(kind: str) -> Iterator[tuple[Path, dict[str, Any]]]:
    """The containers or volumes that setup has made, each with the folder of its installation."""
    every = ("--all",) if kind == "container" else ()
    if names := _must(kind, "ls", *every, "--quiet", "--filter", f"label={LABEL}").split():
        # One can be gone by now. Docker then still shows the others.
        for found in json.loads(_docker(kind, "inspect", *names).stdout or "[]"):
            yield Path((found["Config"] if kind == "container" else found)["Labels"][LABEL]), found


def folder_at(address: str) -> Path | None:
    """The folder for which setup has made the database at this address. None if that is not known."""
    for folder, found in _of_every_folder("container"):
        if _leads_to(found, address):
            return folder
    # Without a container, the record in that folder says it.
    return next((folder for folder, _ in _of_every_folder("volume") if _has_written(folder, address)), None)


def _has_written(folder: Path, address: str) -> bool:
    try:
        return Folder(folder).has_written(address)
    except (SetupStopped, OSError):  # Damaged, or of another user.
        return False


def is_installation(folder: Path) -> bool:
    try:
        (folder / RECORD).lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:  # Of another user, who can use the same Docker.
        pass
    return True


def left_behind() -> list[Path]:
    """Folders for which there still is a database of setup, but in which there is no installation any more."""
    return sorted(folder for folder, _ in _of_every_folder("volume") if not is_installation(folder))


def _free_port() -> int:
    """Not one of the ports that Linux gives to any program that asks. One of those could have it after a restart."""
    for _ in range(200):
        port = 20000 + secrets.randbelow(12000)
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
        return port
    raise SetupStopped("database_not_made", "There is no free port for the database", AGAIN)


def _create(folder: Path, port: int) -> None:
    ours = name(folder)
    _must(
        *("container", "create", "--name", ours, "--pull", "never", "--restart", "unless-stopped"),
        *("--label", f"{LABEL}={folder}", "--label", "panestria.purpose=database"),
        *("--user", "postgres", "--cap-drop", "ALL", "--security-opt", "no-new-privileges=true", "--read-only"),
        *("--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=64m"),
        *("--tmpfs", "/var/run/postgresql:rw,nosuid,nodev,noexec,size=1m,mode=1777"),
        *("--memory", str(MEMORY), "--memory-swap", str(MEMORY), "--pids-limit", "256"),
        *("--log-driver", "local"),  # It limits its own size.
        *("--mount", f"type=volume,src={ours},dst=/var/lib/postgresql/data"),
        *("--publish", f"127.0.0.1:{port}:5432"),
        *("--env", f"POSTGRES_USER={USER}", "--env", f"POSTGRES_DB={DATABASE}", "--env", "POSTGRES_PASSWORD"),
        # As in compose.yaml.
        *("--health-cmd", f"pg_isready -h 127.0.0.1 -U {USER} -d {DATABASE}", "--health-start-period", "60s"),
        *("--health-start-interval", "1s", "--health-interval", "30s", "--health-timeout", "2s"),
        *("--health-retries", "3", IMAGE),
        # The image requires a password for a new database. Nobody ever knows this one; see _set_password.
        POSTGRES_PASSWORD=secrets.token_urlsafe(32),
    )


def _start(folder: Path, wanted: int | None) -> int:
    """Create the container if it is missing, start it, and wait until PostgreSQL answers. Its port."""
    ours, port = name(folder), wanted or _free_port()
    for _ in range(5):
        found = container(folder)
        if found is None:
            _create(folder, port)
        else:
            port = _published_port(found)
        started = _docker("container", "start", ours)
        if started.returncode == 0:
            break
        if not _PORT_IS_TAKEN.search(started.stderr):
            raise SetupStopped("database_not_started", "The database does not start", f"See `docker logs {ours}`.")
        # Another program has it now. The data is in the volume, so the container can be made again with another port.
        _must("container", "rm", ours)
        port = _free_port()
    else:
        raise SetupStopped("database_not_started", "There is no free port for the database", AGAIN)
    until = time.monotonic() + HEALTHY_SECONDS
    while _must("container", "inspect", "--format", "{{.State.Health.Status}}", ours).strip() != "healthy":
        if time.monotonic() > until:
            advice = f"See `docker logs {ours}`, then run the same command again."
            raise SetupStopped("database_not_started", "The database does not become ready", advice)
        time.sleep(0.25)
    return port


def _accepts(address: str) -> bool:
    try:
        psycopg.connect(address, connect_timeout=5).close()
    except psycopg.Error:
        return False
    return True


def _set_password(folder: Path, password: str) -> None:
    """From inside the container, where PostgreSQL trusts its own user. The password goes there through a pipe."""
    assert _PASSWORD.fullmatch(password)
    # PostgreSQL would write the text of a statement that fails into its log.
    text = f"SET log_min_error_statement = panic;\nALTER ROLE {USER} PASSWORD '{password}';\n"
    _must("exec", "--interactive", name(folder), *_PSQL, text=text)


def is_used(folder: Path) -> bool:
    """Whether a program is connected with the database of setup now. The container looks at its own health, too."""
    others = (
        "SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend'"
        " AND pid <> pg_backend_pid() AND application_name <> 'pg_isready'"
    )
    found = container(folder)
    if found is None or not found["State"]["Running"]:
        return False
    answer = _docker("exec", name(folder), *_PSQL, "--tuples-only", "--no-align", "--command", others)
    if answer.returncode != 0:
        raise SetupStopped(
            "database_use_unknown", "The database does not say whether a program is connected with it",
            f"Run the command again in a minute. If that does not help, run `docker stop {name(folder)}` first.",
        )  # fmt: skip
    return int(answer.stdout) > 0


def provide(folder: Folder) -> str:
    """The address of a database that runs. Every step looks first whether it is done already."""
    path, stored = folder.path, installation.stored_database()
    if stored is not None and not belongs_to_setup(folder, stored):
        return stored
    if stored is None and folder.database_unfinished:
        remove_container(path)
        remove_volume(path)
    if volume(path) is None:
        folder.database_unfinished = True
        _must("volume", "create", "--label", f"{LABEL}={path}", name(path))
    known = _own_address(stored)
    wanted = None if stored is None else int(conninfo_to_dict(stored).get("port") or 5432)
    port = _start(path, wanted)
    if stored is not None and known is None and port == wanted:
        return stored  # The owner uses the database of setup in another way, for example with a role of their own.
    password = known[0] if known else secrets.token_urlsafe(32)
    address = f"postgresql://{USER}:{password}@127.0.0.1:{port}/{DATABASE}"
    if not _accepts(address):
        _set_password(path, password)
        if not _accepts(address):
            raise SetupStopped("database_not_started", "The database does not accept its password", AGAIN)
    if address != stored:
        folder.note_address(address)
        folder.will_make(path / installation.database_file().name)
        write_private(path / installation.database_file().name, address.encode() + b"\n")
    folder.database_unfinished = False
    return address


def remove_container(folder: Path) -> None:
    if container(folder) is not None:
        _must("container", "stop", name(folder))
        _must("container", "rm", name(folder))


def remove_volume(folder: Path) -> None:
    if volume(folder) is not None:
        _must("volume", "rm", name(folder))
