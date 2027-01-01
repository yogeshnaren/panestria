"""Can Panestria run on this computer, with or without Ask, and if not, what does its owner have to do?

This only looks. It changes and downloads nothing. The only programs that it runs are ``docker`` and
``ollama --version``, which only read. Every look has a time limit, because Docker and a database can accept a
connection and then never answer.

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
from panestria.fsutil import move_away
from panestria.inference import graphics_card, runtime
from panestria.inference.file_hashes import FileHashes
from panestria.kernel.errors import KernelDenied
from panestria.kernel.goals import Actor
from panestria.kernel.local_setup import ask_policy
from panestria.kernel.uow import UnitOfWork
from panestria.ops import database
from panestria.ops.folder import NO_FOLDER, OWN_FOLDER, RECORD, ROOT
from panestria.resources.admission import MODEL_CORES, MODEL_GIB, OTHERS_GIB, admit, local_model_refusal
from panestria.resources.hardware import read_host_capacity, whole_memory_gib
from panestria.resources.primary import lease_holder, state_directory
from panestria.resources.storage import GIB, capacity
from panestria.sandbox.profiles import DEFAULT_IMAGE
from panestria.schema_revision import packaged_revisions, schema_position

T = TypeVar("T")
Status = Literal["OK", "PROBLEM", "OPTIONAL"]

GB = 1_000_000_000
# On the disk, not as a download.
MODEL_BYTES = 986_000_000
IMAGE_BYTES = {DEFAULT_IMAGE: 120_000_000, database.IMAGE: 452_000_000}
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
NO_ANSWER = "Docker does not answer"
DOCKER_FIRST = "Not known, because Docker does not answer", "First repair Docker, then run `panestria doctor` again."
# Panestria is tested with this version of Ollama. Its installer takes the newest one unless it is told which.
OLLAMA_VERSION = "0.7.1"
INSTALL_OLLAMA = f"Install Ollama with `curl -fsSL https://ollama.com/install.sh | OLLAMA_VERSION={OLLAMA_VERSION} sh`."
INSTALL_CLAUDE = f"Only for Builds: `curl -fsSL https://claude.ai/install.sh | bash -s {CLAUDE_VERSION}`."


@dataclass(frozen=True)
class Check:
    name: str
    status: Status
    found: str
    advice: str = ""  # One sentence that says what to do, with the exact command.
    stops_setup: bool = True  # As a problem. False: setup repairs it, or only questions have to wait for its end.


def _run(*command: str, seconds: float | None = None, **environment: str) -> subprocess.CompletedProcess[str]:
    """Run a program that only reads. TimeoutError ends it, together with everything that it has started."""
    process = subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env={**os.environ, "LC_ALL": "C", **environment}, start_new_session=True,
    )  # fmt: skip
    with process:
        try:
            out, err = process.communicate(timeout=ANSWER_SECONDS if seconds is None else seconds)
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


def runtime_folder() -> Path:
    settings = own_settings()
    return installation.folder() / "local/runtime" if settings is None else settings.runtime_directory


def is_running() -> bool:
    """Whether the server of this installation runs. Its lock is in the installation's own folder."""
    return lease_holder(runtime_folder()) is not None


def _system() -> Check:
    found = f"{platform.system()} {platform.machine()}"
    if found != "Linux x86_64":
        return Check("system", "PROBLEM", found, "Use a computer with 64-bit Linux and an Intel or AMD processor.")
    return Check("system", "OK", found)


def _user() -> Check:
    if os.geteuid() == 0:
        return Check("user", "PROBLEM", *ROOT)
    return Check("user", "OK", "A normal user, not root")


def _python() -> Check:
    found = "Python " + platform.python_version()
    if sys.version_info < (3, 12):
        return Check("python", "PROBLEM", found, "Install Panestria with Python 3.12: `uv venv --python 3.12`.")
    return Check("python", "OK", found)


def _named_docker() -> str:
    """The variables that name another Docker than the usual one."""
    return " ".join(name for name in ("DOCKER_HOST", "DOCKER_CONTEXT") if os.environ.get(name))


def _usual_docker() -> str:
    """How to come back to the Docker of this computer. A variable counts more than the context."""
    if named := _named_docker():
        return f"Run `unset {named}`, and remove it from the start files of your shell, for example `~/.bashrc`."
    return "Use the Docker of this computer with `docker context use default`."


def docker_check(seconds: float | None = None) -> Check:
    """NO_ANSWER is found when Docker needs longer than `seconds`. Setup can give it more than a check does."""
    if shutil.which("docker") is None:
        return Check("docker", "PROBLEM", "Docker is not installed", INSTALL_DOCKER)
    restart = "Restart Docker with `sudo systemctl restart docker`."
    try:
        answer = _run("docker", "info", "--format", "{{json .}}", seconds=seconds)
    except TimeoutError:
        return Check("docker", "PROBLEM", NO_ANSWER, _usual_docker() if _named_docker() else restart)
    try:
        info = json.loads(answer.stdout)
        version = str(info["ServerVersion"])
    except (ValueError, KeyError, TypeError):
        info, version = {}, ""
    if not version:
        if named := _named_docker():  # What to do with the Docker of this computer would not help.
            found = f"The Docker that {named.replace(' ', ' and ')} names does not answer"
            return Check("docker", "PROBLEM", found, _usual_docker())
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
        return Check("docker", "PROBLEM", found, _usual_docker())
    # Docker Desktop, or a Docker on another computer: the folders and sockets of this one are not there.
    if info.get("KernelVersion") != platform.release():
        found = "Docker runs in a virtual machine or on another computer"
        return Check("docker", "PROBLEM", found, _usual_docker())
    if str(info.get("DockerRootDir")).startswith("/var/snap/"):
        found = "This Docker is from a snap, which can use only files in home folders, but Ollama is in /usr/local"
        advice = "Install Docker Engine instead, see https://docs.docker.com/engine/install/ubuntu/."
        return Check("docker", "PROBLEM", found, advice)
    return Check("docker", "OK", f"Docker {version[:40]}. Who can use Docker is as powerful as root on this computer")


def missing_images(seconds: float | None = None) -> list[str]:
    """Which of the pinned images are not on this computer. OSError or TimeoutError: Docker does not answer.

    A check has to be quick. Setup can give Docker more `seconds` for each answer.
    """
    missing = []
    for image in dict.fromkeys((runtime.IMAGE, DEFAULT_IMAGE, database.IMAGE)):
        answer = _run("docker", "image", "inspect", "--format", "-", image, seconds=seconds)
        if answer.returncode != 0:
            if "no such" not in answer.stderr.lower():
                raise OSError("docker_unavailable")
            missing.append(image)
    return missing


def _images() -> Check:
    try:
        missing = missing_images()
    except (OSError, TimeoutError):
        return Check("images", "PROBLEM", *DOCKER_FIRST)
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
    version = "of an unknown version"
    with contextlib.suppress(OSError, TimeoutError):
        # Without a server that it could ask, it names only its own version.
        answer = _run(str(runtime.OLLAMA_BINARY), "--version", OLLAMA_HOST="127.0.0.1:1")
        if named := re.search(r"version is (\d[\w.+-]{0,30})", answer.stdout + answer.stderr):
            version = named[1]
    other = "" if version == OLLAMA_VERSION else f". Panestria is tested with {OLLAMA_VERSION}"
    return Check("ollama", "OK", f"Ollama {version} in {runtime.OLLAMA_BINARY}{other}")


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


def _allowed(*, require_ac_power: bool = False, allow_battery: bool = False, **observed: float | bool | None) -> bool:
    capacity_with = _ENOUGH.model_copy(update=observed)
    admission = admit(capacity_with, gpu=False, require_ac_power=require_ac_power, allow_battery=allow_battery)
    return admission.decision == "PERMIT"


def runs_without_model() -> bool:
    """The rule of the server itself."""
    return local_model_refusal() is not None


def _only_for_model(name: str, check: Callable[[], Check]) -> tuple[str, Callable[[], Check]]:
    """A check of what only the local model needs. Without the model, nothing of it can be wrong."""
    return name, lambda: Check(name, "OK", "Not needed without the local model") if runs_without_model() else check()


WITHOUT_MODEL = (
    "Ask and everything else that needs the model is off here. The page, your agents and your memories work."
)


def _processor() -> Check:
    cores = read_host_capacity().logical_cores
    if cores is not None and cores < MODEL_CORES:
        found = f"{cores} processor threads. The local model needs {MODEL_CORES}, so Panestria runs without it"
        return Check("processor", "OPTIONAL", found, WITHOUT_MODEL)
    if not _allowed(logical_cores=cores):
        return Check("processor", "PROBLEM", f"{cores} processor threads", "Use a computer with 4 or more of them.")
    return Check("processor", "OK", f"{cores} processor threads")


def _memory() -> Check:
    free, whole, needed = read_host_capacity().ram_available_gib, whole_memory_gib(), MODEL_GIB + OTHERS_GIB
    found = f"{free} GiB of {whole:.1f} GiB of memory available"
    if whole < needed:
        found += f". The local model needs {needed}, so Panestria runs without it"
        return Check("memory", "OPTIONAL", found, WITHOUT_MODEL)
    if _allowed(ram_available_gib=free) or runs_without_model():
        return Check("memory", "OK", found)
    found += ". Until there is more, Ask refuses each question"
    advice = f"Close other programs until {needed} GiB are available; see `free -h`."
    return Check("memory", "PROBLEM", found, advice, stops_setup=False)


def image_folder(seconds: float | None = None) -> Path:
    """Where Docker keeps its images. Newer versions leave that to containerd, which has a folder of its own."""
    info = json.loads(_run("docker", "info", "--format", "{{json .}}", seconds=seconds).stdout)
    return Path("/var/lib/containerd" if "containerd" in str(info.get("DriverStatus")) else info["DockerRootDir"])


def _present(folder: Path) -> Path:
    """The folder, or the nearest one above it that is there and that this user can see."""
    return next((path for path in (folder, *folder.parents) if os.path.isdir(path)), Path("/"))


def disk_problem(needs: Iterable[tuple[Path, int]]) -> tuple[str, str] | None:
    """What is wrong, and the advice, if a disk has too little space for what will be written to these folders.

    On each disk, the 2 GiB have to stay free that Ask needs to run.
    """
    disks: dict[int, tuple[Path, int]] = {}
    for folder, size in needs:
        present = _present(folder)
        disk = present.stat().st_dev
        first, before = disks.get(disk, (present, 0))
        disks[disk] = first, before + size
    for folder, size in disks.values():
        free = capacity(folder).available_bytes
        if free is None or not _allowed(disk_free_gib=(free - size) / GIB):
            there = "an unknown amount is" if free is None else f"{free / GB:.1f} GB are"
            found = f"{(size + 2 * GIB) / GB:.1f} GB of disk space are needed on the disk of {folder}, and {there} free"
            return found, f"Delete files there; `df -H '{folder}'` shows the space."
    return None


def _disk() -> Check:
    folder, models = installation.folder(), models_folder()
    needs = [(folder, 0), (runtime_folder(), 0), (models, 0)]
    # What `panestria setup` still has to bring.
    try:
        runtime.model_files(models)
    except (InferenceUnavailable, OSError, ValueError, KeyError, TypeError):
        here = sum(path.stat().st_size for path in (models / "blobs").glob("sha256-*"))  # Also of a download.
        needs.append((models, 0 if runs_without_model() else max(0, MODEL_BYTES - here)))
    with contextlib.suppress(OSError, TimeoutError, ValueError, KeyError):  # The line of Docker says this.
        if missing := missing_images():
            needs.append((image_folder(), sum(IMAGE_BYTES[image] for image in missing)))
    if (problem := disk_problem(needs)) is not None:
        return Check("disk", "PROBLEM", *problem)
    free = capacity(_present(folder)).available_bytes or 0
    return Check("disk", "OK", f"{free / GB:.0f} GB of disk space free")


def _power() -> Check:
    power, settings = read_host_capacity().on_ac_power, own_settings()
    required = settings is not None and settings.require_ac_power
    allowed = settings is not None and settings.allow_battery
    if _allowed(on_ac_power=power, require_ac_power=required, allow_battery=allowed):
        if power is False:
            return Check("power", "OK", "On battery, and your settings allow that")
        return Check("power", "OK", "Mains power" if power else "No battery found")
    if power is None:
        found = "The power supply cannot be seen, and your settings require mains power"
        advice = f"Set `require_ac_power` to `false` in `{installation.settings_file()}`."
        return Check("power", "PROBLEM", found, advice)
    advice = "Connect the charger."
    if settings is not None and not required:
        file = installation.settings_file()
        advice += f' Or let Ask answer on battery: add `"allow_battery": true` to `{file}`, and restart Panestria.'
    found = "On battery. Until you connect the charger, Ask refuses each question"
    return Check("power", "PROBLEM", found, advice, stops_setup=False)


def _not_private() -> Check | None:
    """The first file or folder of the installation that others can read or change, or that its owner cannot use."""
    settings, folder = own_settings(), installation.folder().resolve()
    is_set_up = os.path.lexists(installation.settings_file())
    # Others may see the names in the folder itself, but must not put other files there. Before the first setup, it can
    # exist with only the program in it, and setup repairs its mode.
    folders = {folder: 0o022 if is_set_up else 0}
    folders |= {folder / "local": 0o077, state_directory(): 0o077}
    files = [folder / name for name in ("database.url", RECORD, "local/local.json", "local/local.token")]
    if settings is not None:
        folders |= {settings.runtime_directory: 0o077, settings.runtime_directory / "model": 0o077}
        files.append(settings.token_file)
    lock = state_directory() / "primary.lock"
    for path, forbidden in (folders | dict.fromkeys([*files, lock], 0o077)).items():
        try:
            info = path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        except PermissionError:
            advice = f"See whom it belongs to with `ls -ld '{path.parent}'`."
            return Check("files", "PROBLEM", f"You may not look into {path.parent}", advice)
        if stat.S_ISLNK(info.st_mode):
            return Check("files", "PROBLEM", f"{path} is a link", f"Put the real one there, see `ls -l '{path}'`.")
        if info.st_uid != os.getuid():
            advice = OWN_FOLDER.format(path)
            if path != folder or is_set_up:
                # With everything in it only where all is Panestria's. The rest can be a folder like /opt or a disk.
                everything = "-R " if path.is_relative_to(folder / "local") else ""
                advice = f"""Take it back with `sudo chown {everything}"$USER" '{path}'`."""
            return Check("files", "PROBLEM", f"{path} belongs to another user", advice)
        if stat.S_ISDIR(info.st_mode) != (path in folders):
            found = f"Something else is at the place of the {'folder' if path in folders else 'file'} {path}"
            return Check("files", "PROBLEM", found, f"Move it away with `{move_away(path)}`.")
        needed = 0o700 if path in folders else 0o600
        if info.st_mode & needed != needed:
            return Check("files", "PROBLEM", f"You may not use {path}", f"Run `chmod u+rwX '{path}'`.")
        if info.st_mode & forbidden:
            command = f"`chmod {'go-w' if forbidden == 0o022 else 'go='} '{path}'`"
            return Check("files", "PROBLEM", f"Other users can use {path}", f"Run {command}.")
    return None


def files_before_restore() -> Check:
    """Settings that are there already come from an interrupted restore, which goes on with them. Or it refuses them."""
    return _not_usable() or Check("files", "OK", "Private")


def _not_usable() -> Check | None:
    if (problem := _not_private()) is not None:
        return problem
    try:
        installation.stored_database()
    except ValueError:
        address = installation.database_file()
        advice = f"Move it away with `{move_away(address)}`, then run `panestria setup`."
        return Check("files", "PROBLEM", f"There is no address of a database in {address}", advice)
    return None


def _files() -> Check:
    folder, file = installation.folder(), installation.settings_file()
    if (problem := _not_usable()) is not None:
        return problem
    if not file.exists():
        found = f"There is no {file}" if installation.stored_database() else "Panestria is not set up yet"
        return Check("files", "PROBLEM", found, SETUP, stops_setup=False)
    settings = own_settings()
    if settings is None:
        advice = (
            f"Run `{move_away(file)}`, then `panestria setup`. It writes new ones for the same project; your own"
            " changes stay in the old file."
        )
        found = f"The settings in {file} are damaged, or a newer version of Panestria has written them"
        return Check("files", "PROBLEM", found, advice)
    try:
        load_local_settings(file)
    except LocalApplicationRejected as error:
        # If Ask can run here, the line of the model says this.
        if error.code != "dedicated_model_cache_required" or runs_without_model():
            found, advice = _refused_settings(settings, error.code)
            return Check("files", "PROBLEM", found, advice, stops_setup=not advice.startswith(SETUP))
    if len(os.fsencode(settings.runtime_directory / "model/model.sock")) > 107:  # Linux allows no longer one.
        found = "The name of `runtime_directory` is too long for the model"
        return Check("files", "PROBLEM", found, f"Choose a shorter one in `{file}`.")
    return Check("files", "OK", f"{folder}, private")


def model_folder_refused(settings: LocalApplicationSettings) -> tuple[str, str]:
    """The server needs this folder also where it runs without the model. There it may be empty."""
    file, models, own = installation.settings_file(), settings.model_cache, installation.folder().resolve() / "models"
    change = f"Change `model_cache` in `{file}` to `{own}`, then run `panestria setup`."  # Others may use the old one.
    if models.exists() and (not models.is_dir() or {entry.name for entry in models.iterdir()} - {"blobs", "manifests"}):
        move = f"Move it away with `{move_away(models)}`, then run `panestria setup`."
        return f"There is something else than the model in {models}", move if models == own else change
    found = f"The folder {models} of the local model is not complete, and the server does not start without it"
    return found, SETUP if models == own else change


def _refused_settings(settings: LocalApplicationSettings, code: str) -> tuple[str, str]:
    """What is wrong if the settings are valid, but not what they name. Nothing here costs the owner any data."""
    file, token, models = installation.settings_file(), settings.token_file, settings.model_cache
    repair = "panestria setup" if runs_without_model() else "panestria model pull"
    try:
        is_link = stat.S_ISLNK(models.lstat().st_mode)
    except PermissionError:  # For example in the home folder of another user.
        advice = f"Change `model_cache` in `{file}` to a folder of yours, then run `{repair}`."
        return f"You may not look into {models.parent}, where the model should be", advice
    except OSError:
        is_link = False
    if is_link:
        advice = f"Remove the link with `rm '{models}'`, then run `{repair}`. What it points to stays."
        return f"{models} is a link, but Ask needs a folder of its own there", advice
    if code == "dedicated_model_cache_required":
        return model_folder_refused(settings)
    if code == "local_path_invalid":
        return f"A path in {file} does not begin with /", "Correct it there."
    if code == "local_path_overlap":
        return f"Two folders in {file} are inside each other", "Correct `model_cache` or `runtime_directory` there."
    if not os.path.exists(token):
        return f"There is no token in {token}", f"{SETUP} It makes a new one, and each browser then needs a new code."
    advice = f"Run `{move_away(token)}`, then `panestria setup`. Each browser then needs a new code."
    return f"The token in {token} is damaged ({code})", advice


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


def refused_address(address: str) -> tuple[str, str] | None:
    """What is wrong with a stored address that the server would refuse, and what to do."""
    try:
        Settings(database_url=address).validate_profile()
    except (ProfileRejected, ValueError):
        file = installation.database_file()
        return (
            f"The server does not accept the address in {file}",
            "Correct it there. It has the form `postgresql://user:password@127.0.0.1:5432/name`, with a password of 8"
            " characters or more and nothing after the name. If `panestria setup` had made the database, run"
            f" `{move_away(file)}`, then `panestria setup`; the data stays.",
        )
    return None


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
        if own and (refused := refused_address(address)) is not None:
            return Check("database", "PROBLEM", *refused)
        return Check("database", "PROBLEM", "Its address is not valid", "Correct or unset `PANESTRIA_DATABASE_URL`.")
    except (psycopg.Error, TimeoutError):
        advice = "Start the database that `PANESTRIA_DATABASE_URL` names, or run `unset PANESTRIA_DATABASE_URL`."
        return Check("database", "PROBLEM", "The database does not answer", SETUP if own else advice)
    if problem == "empty":
        return Check("database", "PROBLEM", "The database is still empty", SETUP)
    if problem == "behind":
        found = "The database belongs to an older version of Panestria"
        advice = f"{SETUP} It changes nothing, and shows the commands for a backup and for the new tables."
        return Check("database", "PROBLEM", found, advice)
    if problem == "newer":
        found = "A newer version of Panestria has changed the database"
        return Check("database", "PROBLEM", found, "Install that version again; `panestria version` shows this one.")
    if problem:
        return Check("database", "PROBLEM", "The owner of this installation is not in the database", SETUP)
    return Check("database", "OK", "Reachable, with the tables of this version")


def users_listening(port: int) -> set[int]:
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
    if is_running():
        # For a moment after its start, it does not listen yet.
        return Check("port", "OK", RUNNING + (f" on port {port}" if os.getuid() in users_listening(port) else ""))
    with socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # As the server does.
        with contextlib.suppress(OSError):
            probe.bind((host, port))
            return Check("port", "OK", f"Port {port} is free for `panestria serve`")
    advice = f"End the program that uses it; `ss -ltnp 'sport = :{port}'` shows its name."
    if settings is None:
        advice = f"Choose another one with `panestria setup --port {port + 1}`."
    return Check("port", "PROBLEM", f"Port {port} is not free", advice)


def _start() -> Check:
    """What stops the next start of the model, although everything is there. The start itself has the same rules."""
    if is_running():
        return Check("start", "OK", RUNNING)
    if (process := lease_holder(state_directory())) is not None:
        found = f"Another Panestria program of yours uses the model, and only one can (process {process})"
        advice = f"`ps -fp {process}` shows it. If you do not need it, end it with Ctrl+C or with `kill {process}`."
        return Check("start", "PROBLEM", found, advice, stops_setup=False)
    folder = runtime_folder() / "model"
    model = runtime.ModelRuntime(models_folder(), folder, preserve_existing=True, threads=runtime.threads_for())
    try:
        left = _run("docker", "ps", "-a", "-q", "--filter", "label=panestria.purpose=local-model")
        containers = json.loads(_run("docker", "inspect", *left.stdout.split()).stdout) if left.stdout else []
        left.check_returncode()
    except (OSError, TimeoutError, ValueError, subprocess.CalledProcessError):
        return Check("start", "PROBLEM", *DOCKER_FIRST, stops_setup=False)
    for container in containers:
        try:
            model.require_orphan(container)
        except InferenceUnavailable:
            name = str(container["Name"]).lstrip("/")
            found = f"The container {name} has a model that another program, user or computer may use"
            advice = f"If nobody uses it any more, remove it with `docker rm --force {name}`."
            return Check("start", "PROBLEM", found, advice, stops_setup=False)
    if os.path.lexists(model.socket_path) and not stat.S_ISSOCK(model.socket_path.lstat().st_mode):
        found = f"Something else is at the place of the model's socket {model.socket_path}"
        advice = f"Move it away with `{move_away(model.socket_path)}`."
        return Check("start", "PROBLEM", found, advice, stops_setup=False)
    if containers:
        return Check("start", "OK", "The last server was killed. The next start removes its model's container")
    return Check("start", "OK", "Nothing keeps `panestria serve` from starting the model")


def _graphics() -> Check:
    settings = own_settings()
    wanted = None if settings is None else settings.graphics_card
    if wanted and (code := graphics_card.problem()) is not None:
        found = f"The graphics card cannot be used ({code}). After a restart, Panestria takes the processor"
        return Check("graphics", "PROBLEM", found, f"`panestria explain {code}` says what to do.", stops_setup=False)
    if wanted:
        return Check("graphics", "OK", "The model may use the graphics card")
    if wanted is False:
        return Check("graphics", "OK", "The model runs on the processor, as you chose")
    if (card := graphics_card.can_be_offered()) is None:
        return Check("graphics", "OK", "No graphics card that the model can use. It runs on the processor")
    found = f"{card.name} is not used. Answers can come sooner with it"
    return Check("graphics", "OPTIONAL", found, "Run `panestria model graphics-card on`.")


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
    ("docker", docker_check),
    _only_for_model("ollama", _ollama),
    _only_for_model("start", _start),
    ("processor", _processor),
    ("memory", _memory),
    ("disk", _disk),
    _only_for_model("power", _power),
)
EVERYTHING: tuple[tuple[str, Callable[[], Check]], ...] = (
    *BEFORE_SETUP,
    ("images", _images),
    _only_for_model("model", _model),
    _only_for_model("graphics", _graphics),
    ("files", _files),
    ("database", _database),
    ("port", lambda: port_check(own_settings())),
    ("dashboard", _dashboard),
    ("claude", _claude),
)
_OPTIONAL = {"claude", "graphics"}  # Ask can run without it, whatever is wrong with it.


def examine(checks: Iterable[tuple[str, Callable[[], Check]]] = EVERYTHING) -> list[Check]:
    """All at the same time, so that what hangs delays nothing else. In the given order."""
    found: dict[str, Check] = {}

    def unknown(name: str, why: str) -> Check:
        again = "Run `panestria doctor` again."
        return Check(name, "OPTIONAL" if name in _OPTIONAL else "PROBLEM", f"Not known{why}", again)

    def look(name: str, check: Callable[[], Check]) -> None:
        try:
            result = check()
        except installation.NoFolder as error:
            result = Check(name, "PROBLEM", *NO_FOLDER[str(error)])
        except Exception as error:  # Its text could contain something private.
            result = unknown(name, f" ({type(error).__name__})")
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
    return [found.setdefault(name, unknown(name, ", it takes too long")) for name in names]


def nothing_is_wrong(checks: Iterable[Check]) -> bool:
    return all(check.status != "PROBLEM" for check in checks)
