"""Can Ask run on this computer, and if not, what does its owner have to do? This only looks.

It changes and downloads nothing. The only program that it runs is ``docker``, with two commands that only read. Every
look has a time limit, because Docker and a database can accept a connection and then never answer.

The texts are for people who do not know Panestria. They never contain a password, a token or the database's address.
"""

from __future__ import annotations

import contextlib
import json
import os
import platform
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypeVar

import httpx2 as httpx
import psycopg
from pydantic import ValidationError

from panestria import installation
from panestria.assets import AssetUnavailable, migrations, mission_control
from panestria.brokers.harness.event_parser import CLAUDE_VERSION
from panestria.config import ProfileRejected, Settings
from panestria.config_local import (
    LocalApplicationRejected,
    LocalApplicationSettings,
    load_local_settings,
    read_private,
)
from panestria.contracts.hardware import HostCapacity
from panestria.contracts.inference import InferenceUnavailable
from panestria.inference import runtime
from panestria.inference.file_hashes import FileHashes
from panestria.kernel.errors import KernelDenied
from panestria.kernel.goals import Actor
from panestria.kernel.local_setup import ask_policy
from panestria.kernel.uow import UnitOfWork
from panestria.ops import database
from panestria.resources.admission import admit
from panestria.resources.hardware import read_host_capacity
from panestria.resources.primary import state_directory
from panestria.resources.storage import GIB, capacity
from panestria.sandbox.profiles import DEFAULT_IMAGE
from panestria.schema_revision import packaged_revisions, schema_position

T = TypeVar("T")
Status = Literal["OK", "PROBLEM", "OPTIONAL"]

PORT = 8768  # Of a new installation, as for `panestria local init`.
OLDEST_DOCKER = 25
# Docker and the database get less than the whole, so that their own line can say what is wrong.
ANSWER_SECONDS, ALL_SECONDS = 5.0, 8.0

RUNNING = "Panestria is running"  # The beginning of what the port check finds then.
SETUP = "Run `panestria setup`."
INSTALL_DOCKER = (
    "Install Docker Engine with `curl -fsSL https://get.docker.com | sudo sh`, allow yourself to use it with"
    ' `sudo usermod -aG docker "$USER"`, then log out and in again.'
)
# Panestria is tested with this version of Ollama. Its installer takes the newest one unless it is told which.
INSTALL_OLLAMA = "Install Ollama with `curl -fsSL https://ollama.com/install.sh | OLLAMA_VERSION=0.7.1 sh`."
# What to say and to do if there is no place for an installation, for each code of installation.NoFolder.
NO_FOLDER = {
    "panestria_home_must_be_absolute": (
        "PANESTRIA_HOME does not begin with /", "Run `unset PANESTRIA_HOME`, or give it the whole path of the folder."
    ),
    "home_folder_unknown": (
        "This user has no home folder", "Name another folder with `export PANESTRIA_HOME=/a/folder`."
    ),
}  # fmt: skip
INSTALL_CLAUDE = f"Only for Builds: `curl -fsSL https://claude.ai/install.sh | bash -s {CLAUDE_VERSION}`."


@dataclass(frozen=True)
class Check:
    name: str
    status: Status
    found: str
    advice: str = ""  # One sentence that says what to do, with the exact command.


def _run(*command: str) -> subprocess.CompletedProcess[str]:
    """Run a program that only reads. TimeoutError ends it, together with everything that it has started."""
    process = subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env={**os.environ, "LC_ALL": "C"}, start_new_session=True,
    )  # fmt: skip
    with process:
        try:
            out, err = process.communicate(timeout=ANSWER_SECONDS)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            raise TimeoutError from None
    return subprocess.CompletedProcess(command, process.returncode, out, err)


def _within(seconds: float, function: Callable[[], T]) -> T:
    """The result, or TimeoutError. A function that hangs is left behind: its thread cannot keep the program alive."""
    results: list[T] = []
    errors: list[Exception] = []

    def call() -> None:
        try:
            results.append(function())
        except Exception as error:
            errors.append(error)

    thread = threading.Thread(target=call, daemon=True)
    thread.start()
    thread.join(seconds)
    if errors:
        raise errors[0]
    if not results:
        raise TimeoutError
    return results[0]


def own_settings() -> LocalApplicationSettings | None:
    """The settings of this installation. None if there are none, or if they are damaged; ``files`` says which."""
    try:
        return LocalApplicationSettings.model_validate_json(read_private(installation.settings_file(), 8192))
    except (LocalApplicationRejected, ValidationError, installation.NoFolder):
        return None


def models_folder() -> Path:
    settings = own_settings()
    return installation.folder() / "models" if settings is None else settings.model_cache


def _system() -> Check:
    found = f"{platform.system()} {platform.machine()}"
    if found != "Linux x86_64":
        return Check("system", "PROBLEM", found, "Use a computer with 64-bit Linux and an Intel or AMD processor.")
    return Check("system", "OK", found)


def _user() -> Check:
    if os.geteuid() == 0:
        return Check("user", "PROBLEM", "You are root", "Log in as a normal user and run the command without `sudo`.")
    return Check("user", "OK", "A normal user, not root")


def _python() -> Check:
    found = "Python " + platform.python_version()
    if sys.version_info < (3, 12):
        return Check("python", "PROBLEM", found, "Install Panestria with Python 3.12: `uv venv --python 3.12`.")
    return Check("python", "OK", found)


def _docker() -> Check:
    if shutil.which("docker") is None:
        return Check("docker", "PROBLEM", "Docker is not installed", INSTALL_DOCKER)
    restart = "Restart Docker with `sudo systemctl restart docker`."
    try:
        answer = _run("docker", "info", "--format", "{{json .}}")
    except TimeoutError:
        return Check("docker", "PROBLEM", "Docker does not answer", restart)
    try:
        info = json.loads(answer.stdout)
        version = str(info["ServerVersion"])
    except (ValueError, KeyError, TypeError):
        info, version = {}, ""
    if not version:
        if "permission denied" in answer.stdout + answer.stderr:
            return Check(
                "docker", "PROBLEM", "You may not use Docker",
                'Run `sudo usermod -aG docker "$USER"`, then log out and in again; this makes your account as powerful'
                " as root.",
            )  # fmt: skip
        return Check("docker", "PROBLEM", "Docker does not run", "Start it with `sudo systemctl enable --now docker`.")
    major = re.match(r"\d+", version)
    if major is None or int(major[0]) < OLDEST_DOCKER:
        found = f"Docker {version[:40]} is too old, {OLDEST_DOCKER} is the oldest that works"
        return Check("docker", "PROBLEM", found, "Update Docker, see https://docs.docker.com/engine/install/.")
    if any("rootless" in str(option) for option in info.get("SecurityOptions") or ()):
        found = "This is rootless Docker, in which Panestria's containers cannot use their files"
        return Check("docker", "PROBLEM", found, "Use the usual Docker with `docker context use default`.")
    # Docker Desktop, or a Docker on another computer: the folders and sockets of this one are not there.
    if info.get("KernelVersion") != platform.release():
        found = "Docker runs in a virtual machine or on another computer"
        return Check("docker", "PROBLEM", found, "Use the Docker of this computer with `docker context use default`.")
    return Check("docker", "OK", f"Docker {version[:40]}. Who can use Docker is as powerful as root on this computer")


def missing_images() -> list[str]:
    """Which of the pinned images are not on this computer. TimeoutError: Docker does not answer."""
    wanted = dict.fromkeys((runtime.IMAGE, DEFAULT_IMAGE, database.IMAGE))
    return [image for image in wanted if _run("docker", "image", "inspect", "--format", "-", image).returncode != 0]


def _images() -> Check:
    try:
        missing = missing_images()
    except (OSError, TimeoutError):
        found = "Not known, because Docker does not answer"
        return Check("images", "PROBLEM", found, "First repair Docker, then run `panestria doctor` again.")
    # An own database, for which somebody has given the address, needs no image.
    if missing == [database.IMAGE] and os.environ.get(installation.DATABASE_URL):
        missing = []
    if missing:
        names = " and ".join(image.replace("@sha256:", " ")[:20] for image in missing)
        return Check("images", "PROBLEM", f"Not on this computer: {names}", SETUP)
    return Check("images", "OK", "The pinned images are on this computer")


def _ollama() -> Check:
    if not runtime.OLLAMA_BINARY.is_file() or not runtime.OLLAMA_LIBRARIES.is_dir():
        found = f"Ollama is not in {runtime.OLLAMA_BINARY} and {runtime.OLLAMA_LIBRARIES}"
        return Check("ollama", "PROBLEM", found, INSTALL_OLLAMA)
    return Check("ollama", "OK", f"{runtime.OLLAMA_BINARY}")


def _model() -> Check:
    models, pull = models_folder(), "Run `panestria model pull`."
    try:
        files = runtime.model_files(models)
    except (InferenceUnavailable, OSError, ValueError, KeyError, TypeError):
        return Check("model", "PROBLEM", f"{runtime.MODEL} is not complete", pull)
    if {entry.name for entry in models.iterdir()} != {"blobs", "manifests"}:
        found = f"There is more than the model in {models}"
        return Check("model", "PROBLEM", found, f"Move everything except `blobs` and `manifests` out of `{models}`.")
    # What the last start of Ask has read need not be read again. This look does not write that record.
    hashes = FileHashes(state_directory())
    try:
        right = _within(ALL_SECONDS - 2, lambda: all(hashes.of(path) == sha256 for path, sha256 in files))
    except TimeoutError:
        found = f"{runtime.MODEL}, all files with the right size. Ask reads them when it starts; now that took too long"
        return Check("model", "OK", found)
    if not right:
        return Check("model", "PROBLEM", f"A file of {runtime.MODEL} is damaged", pull)
    return Check("model", "OK", f"{runtime.MODEL}, complete")


# Each rule of the admission alone, so that every line names its own problem.
_ENOUGH = HostCapacity(logical_cores=64, ram_available_gib=64.0, disk_free_gib=64.0, on_ac_power=True)


def _allowed(*, require_ac_power: bool = False, **observed: float | bool | None) -> bool:
    capacity_with = _ENOUGH.model_copy(update=observed)
    return admit(capacity_with, gpu=False, require_ac_power=require_ac_power).decision == "PERMIT"


def _processor() -> Check:
    cores = read_host_capacity().logical_cores
    if not _allowed(logical_cores=cores):
        return Check("processor", "PROBLEM", f"{cores} processor threads", "Use a computer with 4 or more of them.")
    return Check("processor", "OK", f"{cores} processor threads")


def _memory() -> Check:
    free, whole = read_host_capacity().ram_available_gib, os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") / GIB
    found = f"{free} GiB of {whole:.1f} GiB of memory available"
    if _allowed(ram_available_gib=free):
        return Check("memory", "OK", found)
    # A model that runs already has its memory.
    if (settings := own_settings()) is not None and port_check(settings).found.startswith(RUNNING):
        return Check("memory", "OK", f"{found}, and Panestria is running")
    if whole < 6:
        return Check("memory", "PROBLEM", found, "Use a computer with 8 GiB of memory or more.")
    return Check("memory", "PROBLEM", found, "Close other programs until 4.5 GiB are available; see `free -h`.")


def free_gib(folder: Path) -> float | None:
    """On the disk of this folder, or of the folder in which it will be made."""
    present = next((path for path in (folder, *folder.parents) if path.is_dir()), Path("/"))
    available = capacity(present).available_bytes
    return None if available is None else available / GIB


def _disk() -> Check:
    settings = own_settings()
    folders = [models_folder(), installation.folder() if settings is None else settings.runtime_directory]
    free = [free_gib(folder) for folder in folders]
    if any(value is None or not _allowed(disk_free_gib=value) for value in free):
        found = "Less than 2 GiB of disk space free"
        return Check("disk", "PROBLEM", found, f"Delete files on the disk of `{installation.folder()}`; see `df -h`.")
    return Check("disk", "OK", f"{min(value for value in free if value is not None):.0f} GiB of disk space free")


def _power() -> Check:
    power, settings = read_host_capacity().on_ac_power, own_settings()
    required = settings is not None and settings.require_ac_power
    if _allowed(on_ac_power=power, require_ac_power=required):
        return Check("power", "OK", "Mains power" if power else "No battery found")
    if power is None:
        found = "The power supply cannot be seen, and your settings require mains power"
        advice = f"Set `require_ac_power` to `false` in `{installation.settings_file()}`."
        return Check("power", "PROBLEM", found, advice)
    return Check("power", "PROBLEM", "On battery", "Connect the charger, because Ask does not run on battery.")


def _not_private() -> Check | None:
    """The first file or folder of the installation that others can read or change."""
    settings, folder = own_settings(), installation.folder().resolve()
    # Others may see the names in the folder itself, but must not put other files there.
    wanted = {folder: 0o022, folder / "local": 0o077, state_directory(): 0o077}
    wanted |= {folder / name: 0o077 for name in ("database.url", "local/local.json", "local/local.token")}
    if settings is not None:
        wanted |= {settings.token_file: 0o077, settings.runtime_directory: 0o077}
    for path, forbidden in wanted.items():
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode):
            return Check("files", "PROBLEM", f"{path} is a link", f"Put the real one there, see `ls -l '{path}'`.")
        if info.st_uid != os.getuid():
            command = f"""`sudo chown -R "$USER" '{path}'`"""
            return Check("files", "PROBLEM", f"{path} belongs to another user", f"Take it back with {command}.")
        if info.st_mode & forbidden:
            command = f"`chmod {'go-w' if forbidden == 0o022 else 'go='} '{path}'`"
            return Check("files", "PROBLEM", f"Other users can use {path}", f"Run {command}.")
    return None


def _files() -> Check:
    folder = installation.folder()
    if (problem := _not_private()) is not None:
        return problem
    if not installation.settings_file().exists():
        return Check("files", "PROBLEM", "Panestria is not set up yet", SETUP)
    try:
        installation.stored_database()
    except ValueError:
        file = installation.database_file()
        advice = f"Move it away with `mv '{file}' '{file}.old'`, then run `panestria setup`."
        return Check("files", "PROBLEM", f"There is no address of a database in {file}", advice)
    try:
        settings, _ = load_local_settings(installation.settings_file())
    except LocalApplicationRejected as error:
        code = error.code
        if code != "dedicated_model_cache_required":  # The line of the model says this.
            advice = (
                f"Bring `{folder}/local` back from a backup, or move it away and start anew with `panestria setup`."
            )
            return Check("files", "PROBLEM", f"The settings are damaged ({code})", advice)
    else:
        socket_path = settings.runtime_directory / "model/model.sock"
        if len(os.fsencode(socket_path)) > 107:  # Linux allows no longer name for a socket.
            found = "The name of the folder is too long for the model"
            return Check("files", "PROBLEM", found, "Choose a shorter one: `export PANESTRIA_HOME=/a/short/folder`.")
    return Check("files", "OK", f"{folder}, private")


def _look_into_database(url: str, actor: Actor | None) -> str:
    """Empty if Ask can use it. Otherwise one word for the problem."""
    read_only = "-c statement_timeout=3000 -c default_transaction_read_only=on"
    with psycopg.connect(url, connect_timeout=3, options=read_only) as connection:
        try:
            row = connection.execute("SELECT version_num FROM alembic_version").fetchone()
        except psycopg.errors.UndefinedTable:
            return "empty"
        position = schema_position(packaged_revisions(migrations()), None if row is None else str(row[0]))
        if position != "current":
            return "empty" if row is None else position
        if actor is not None:
            try:
                ask_policy(UnitOfWork(connection), actor, accept_successor=True)
            except KernelDenied:
                return "without owner"
    return ""


def _database() -> Check:
    address, settings = os.environ.get(installation.DATABASE_URL), own_settings()
    if address == "":
        found = "PANESTRIA_DATABASE_URL is empty, which means no database"
        return Check("database", "PROBLEM", found, "Run `unset PANESTRIA_DATABASE_URL`.")
    if address is None:
        if os.path.lexists(installation.database_file()):
            found = "Its stored address was refused"
            return Check("database", "PROBLEM", found, "First repair the files, then run `panestria doctor` again.")
        return Check("database", "PROBLEM", "There is no database yet", SETUP)
    try:
        own = address == installation.stored_database()
    except ValueError:
        own = False
    actor = None if settings is None else Actor(str(settings.owner_id), str(settings.project_id))
    try:
        url = Settings(database_url=address).validate_profile().database_url.get_secret_value()
        problem = _within(ANSWER_SECONDS, lambda: _look_into_database(url, actor))
    except (ProfileRejected, ValueError):
        found, advice = "Its address is not valid", "Correct or unset `PANESTRIA_DATABASE_URL`."
        return Check("database", "PROBLEM", found, SETUP if own else advice)
    except (psycopg.Error, TimeoutError):
        advice = "Start the database that `PANESTRIA_DATABASE_URL` names, or run `unset PANESTRIA_DATABASE_URL`."
        return Check("database", "PROBLEM", "The database does not answer", SETUP if own else advice)
    if problem == "empty":
        return Check("database", "PROBLEM", "The database is still empty", SETUP)
    if problem == "behind":
        found = "The database belongs to an older version of Panestria"
        return Check("database", "PROBLEM", found, "Make a backup of it, then run `panestria db upgrade`.")
    if problem == "newer":
        found = "A newer version of Panestria has changed the database"
        return Check("database", "PROBLEM", found, "Install that version again; `panestria version` shows this one.")
    if problem:
        return Check("database", "PROBLEM", "The owner of this installation is not in the database", SETUP)
    return Check("database", "OK", "Reachable, with the tables of this version")


def _users_listening(port: int) -> set[int]:
    """Whose programs listen on this port of this computer."""
    users = set()
    for table in (Path("/proc/net/tcp"), Path("/proc/net/tcp6")):
        with contextlib.suppress(OSError):
            for line in table.read_text().splitlines()[1:]:
                _, local, _, state, _, _, _, user, *_ = line.split()
                if state == "0A" and int(local.rsplit(":", 1)[1], 16) == port:
                    users.add(int(user))
    return users


def port_check(settings: LocalApplicationSettings | None, wanted: int = PORT) -> Check:
    host, port = ("127.0.0.1", wanted) if settings is None else (settings.bind_host, settings.bind_port)
    with socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # As the server does.
        with contextlib.suppress(OSError):
            probe.bind((host, port))
            return Check("port", "OK", f"Port {port} is free for `panestria serve`")
    # This question needs no token, so no other program can get it.
    if os.getuid() in _users_listening(port) and _is_panestria(host, port):
        return Check("port", "OK", f"{RUNNING} on port {port}")
    advice = f"End the program that uses it; `ss -ltnp 'sport = :{port}'` shows its name."
    if settings is None:
        advice = f"Choose another one with `panestria setup --port {port + 1}`."
    return Check("port", "PROBLEM", f"Port {port} is not free", advice)


def _is_panestria(host: str, port: int) -> bool:
    address = f"http://{f'[{host}]' if ':' in host else host}:{port}/healthz"
    try:
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=2) as client:
            with client.stream("GET", address) as response:
                body = json.loads(next(response.iter_bytes(4096)))
        return isinstance(body, dict) and {"schema_version", "status", "version", "profile"} == body.keys()
    except (httpx.HTTPError, ValueError, StopIteration):
        return False


def _dashboard() -> Check:
    try:
        mission_control()
    except AssetUnavailable:
        advice = "Install a released package, or run `npm run build` in `apps/mission-control` of a source checkout."
        return Check("dashboard", "PROBLEM", "This package has no dashboard", advice)
    return Check("dashboard", "OK", "Part of this package")


def _claude() -> Check:
    """Read from the names of the installed files. Claude Code itself is not started."""
    program = shutil.which("claude")
    if program is None:
        return Check("claude", "OPTIONAL", "Claude Code is not installed", INSTALL_CLAUDE)
    path = Path(program).resolve()
    version = path.name if re.fullmatch(r"\d+\.\d+\.\d+", path.name) else ""
    for folder in path.parents[:4]:  # As npm installs it.
        if not version and folder.name == "claude-code" and (folder / "package.json").is_file():
            version = str(json.loads((folder / "package.json").read_text()).get("version", ""))
    if version != CLAUDE_VERSION:
        found = f"Claude Code {version[:40] or 'of an unknown version'}, but Builds need {CLAUDE_VERSION}"
        return Check("claude", "OPTIONAL", found, INSTALL_CLAUDE)
    return Check("claude", "OK", f"Claude Code {version}, for Builds")


# `panestria setup` cannot repair these, so it stops if one is a problem. The port belongs to them too, but a new
# installation can choose it.
BEFORE_SETUP: tuple[tuple[str, Callable[[], Check]], ...] = (
    ("system", _system),
    ("user", _user),
    ("python", _python),
    ("docker", _docker),
    ("ollama", _ollama),
    ("processor", _processor),
    ("memory", _memory),
    ("disk", _disk),
    ("power", _power),
)
EVERYTHING: tuple[tuple[str, Callable[[], Check]], ...] = (
    *BEFORE_SETUP,
    ("images", _images),
    ("model", _model),
    ("files", _files),
    ("database", _database),
    ("port", lambda: port_check(own_settings())),
    ("dashboard", _dashboard),
    ("claude", _claude),
)


def examine(checks: Iterable[tuple[str, Callable[[], Check]]] = EVERYTHING) -> list[Check]:
    """All at the same time, so that what hangs delays nothing else. In the given order."""
    found: dict[str, Check] = {}

    def look(name: str, check: Callable[[], Check]) -> None:
        try:
            result = check()
        except installation.NoFolder as error:
            result = Check(name, "PROBLEM", *NO_FOLDER[str(error)])
        except Exception as error:  # Its text could contain something private.
            result = Check(name, "PROBLEM", f"Not known ({type(error).__name__})", "Run `panestria doctor` again.")
        found.setdefault(name, result)

    names = []
    until = time.monotonic() + ALL_SECONDS
    threads = []
    for name, check in checks:
        names.append(name)
        threads.append(threading.Thread(target=look, args=(name, check), daemon=True))
        threads[-1].start()
    for thread in threads:
        thread.join(max(0.0, until - time.monotonic()))
    late = "Run `panestria doctor` again."
    return [found.setdefault(name, Check(name, "PROBLEM", "Not known, it takes too long", late)) for name in names]


def ask_can_run(checks: Iterable[Check]) -> bool:
    return all(check.status != "PROBLEM" for check in checks)
