"""The command of the systemd unit as an ordinary process: start, stop, crash, and a second server.

The unit is written by ``panestria service install`` with a systemctl that does nothing, so no service of this computer
is touched. The process gets the environment that systemd gives, and the synthetic model: it takes the real lock of the
model of this user and binds its socket, and it writes down when it starts and stops. Only the test of a crash has the
real model runtime with its container.
"""

from __future__ import annotations

import json
import os
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx2 as httpx
import psycopg
import pytest
from test_ask_crash_recovery import CHILD, Installation, kill
from test_ask_crash_recovery import owner as owner  # A fixture.
from test_local_server import configuration

from panestria.kernel.local_setup import LocalSetupIntent, LocalSetupService
from panestria.kernel.uow import UnitOfWork
from panestria.ops.service import _has_port
from panestria.resources.hardware import HardwareProbe

SCRIPT = Path(sys.executable).parent / "panestria"

# Python loads this before the program. Everything else is the product as it is.
SYNTHETIC = """
import json, os, socket, time
from pathlib import Path
from panestria.api import local_server, owner
from panestria.contracts.hardware import HardwareManifest
from panestria.inference.runtime import ModelRuntime

FOLDER = os.environ["SYNTHETIC_MODEL"]

def note(what):
    with open(FOLDER + "/model", "a") as file:
        file.write(what + "\\n")

class SyntheticModel(ModelRuntime):
    def start(self):
        self.primary.acquire()
        self.socket_directory.mkdir(mode=0o700, exist_ok=True)
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(str(self.socket_path))
        self.id = "synthetic"
        note("started")
        while os.path.exists(FOLDER + "/slow"):
            time.sleep(0.05)

    def stop(self):
        if self.id is not None:
            time.sleep(1)  # The real one needs a moment too.
            self.listener.close()
            self.socket_path.unlink()
            self.id = None
            note("stopped")
        self.primary.release()

manifest = HardwareManifest.model_validate_json(open(FOLDER + "/hardware.json").read())
local_server.ModelRuntime = SyntheticModel
local_server.HardwareProbe.collect_cpu = lambda self: manifest
local_server.read_host_capacity = lambda: manifest
owner.mission_control = lambda: Path(FOLDER + "/dashboard")  # A checkout has none until it is built.
"""


@dataclass
class Service:
    home: Path
    port: int
    command: list[str]
    environment: dict[str, str]
    stop_seconds: int

    @contextmanager
    def started(self, *more: object, output: int = subprocess.PIPE) -> Iterator[subprocess.Popen[str]]:
        command = [*self.command, *map(str, more)]
        if setpriv := shutil.which("setpriv"):
            command = [setpriv, "--no-new-privs", *command]  # NoNewPrivileges=yes
        process = subprocess.Popen(
            command, env=self.environment, umask=0o077, text=True, stdout=output, stderr=subprocess.PIPE
        )
        try:
            yield process
        finally:
            process.kill()
            process.communicate()

    def model(self) -> list[str]:
        file = self.home / "model"
        return file.read_text().split() if file.exists() else []

    def wait_until_ready(self, process: subprocess.Popen[str]) -> None:
        deadline = time.monotonic() + 60
        while process.poll() is None and time.monotonic() < deadline:
            try:
                if httpx.get(f"http://127.0.0.1:{self.port}/", trust_env=False).status_code == 200:
                    return
            except httpx.HTTPError:
                time.sleep(0.05)
        raise AssertionError(process.communicate()[1] if process.poll() is not None else "not_ready")

    def refusal(self, *more: object, **environment: str) -> str:
        self.environment.update(environment)
        with self.started(*more) as process:
            output, errors = process.communicate(timeout=60)
            assert process.returncode == 2, output
            return str(json.loads(errors.splitlines()[-1])["code"])


def value(unit: str, name: str) -> list[str]:
    line = next(line for line in unit.splitlines() if line.startswith(name + "="))
    return [word.replace("%%", "%").replace("$$", "$") for word in shlex.split(line.partition("=")[2])]


def installed_unit(commands: Path, environment: dict[str, str], installation: Path) -> str:
    """What ``panestria service install`` writes. ``commands`` is a folder of the PATH."""
    (commands / "systemctl").write_text("#!/bin/sh\nexit 0\n")
    (commands / "systemctl").chmod(0o700)
    command = [SCRIPT, "service", "install"]
    environment = {**environment, "PANESTRIA_HOME": str(installation)}
    done = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=60, check=False)
    # This systemctl starts nothing, and the command says so.
    assert done.returncode == 1 and json.loads(done.stdout)["status"] == "UNKNOWN", done.stderr
    return (Path(environment["HOME"]) / ".config/systemd/user/panestria.service").read_text()


def free_port() -> int:
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        return int(free.getsockname()[1])


@pytest.fixture
def service(r1_database: str, tmp_path_factory: pytest.TempPathFactory) -> Service:
    folder = tmp_path_factory.mktemp("s")  # The path of a socket has at most 107 characters.
    home, commands, site = folder / "home", folder / "commands", folder / "site"
    installation = home / "my data 100%"
    for path in (home, installation, installation / "local", commands, site):
        path.mkdir(mode=0o700)
    port = free_port()
    _path, body = configuration(installation / "local", port=port)
    with psycopg.connect(r1_database) as c:
        intent = LocalSetupIntent(owner_id=body["owner_id"], project_id=body["project_id"], intent="OFFLINE_ASK")
        LocalSetupService().initialize(UnitOfWork(c), intent)
    address = installation / "database.url"
    address.write_text(r1_database)
    address.chmod(0o600)
    archive = Path(__file__).resolve().parents[2] / "docs/specification/attachments/agentos-skills-v0.1.0.zip"
    (home / "hardware.json").write_text(HardwareProbe(archive).collect(preset="omen-8gb").model_dump_json())
    (home / "dashboard").mkdir(mode=0o700)
    for name, text in (("index.html", '<div id="root"></div>'), ("mission.js", ";"), ("mission.css", "*{}")):
        (home / "dashboard" / name).write_text(text)
    (site / "sitecustomize.py").write_text(SYNTHETIC)

    plain = {"HOME": str(home), "PATH": f"{commands}:{os.environ['PATH']}", "LANG": "C.UTF-8"}
    unit = installed_unit(commands, plain, installation)
    name, _, chosen = value(unit, "Environment")[0].partition("=")
    environment = {**plain, name: chosen, "PYTHONPATH": str(site), "SYNTHETIC_MODEL": str(home)}
    return Service(home, port, value(unit, "ExecStart"), environment, int(value(unit, "TimeoutStopSec")[0]))


@pytest.mark.parametrize("busy", [False, True])
def test_sigterm_stops_the_server_and_then_its_model(service: Service, busy: bool) -> None:
    with service.started() as process, socket.socket() as tab:
        service.wait_until_ready(process)
        assert service.model() == ["started"]
        if busy:  # A browser tab in the middle of a request does not hold it.
            tab.connect(("127.0.0.1", service.port))
            tab.sendall(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n")
        process.send_signal(signal.SIGTERM)
        output, errors = process.communicate(timeout=service.stop_seconds)
    # systemd takes both for a clean stop, so it does not start again.
    assert process.returncode in {0, -signal.SIGTERM} and errors == ""
    assert service.model() == ["started", "stopped"]
    assert json.loads(output)["status"] == "STARTING"


def read_until(screen: int, words: bytes, process: subprocess.Popen[str]) -> str:
    said, deadline = b"", time.monotonic() + 60
    while words not in said or not said.endswith(b"\n"):
        ready = select.select([screen], [], [], 1)[0]
        assert ready or process.poll() is None, (said, process.communicate()[1])
        assert time.monotonic() < deadline, said
        said += os.read(screen, 1024) if ready else b""
    return said.decode()


@pytest.fixture
def terminal() -> Iterator[tuple[int, int]]:
    screen, terminal = os.openpty()
    os.set_blocking(screen, False)
    yield screen, terminal
    for end in (screen, terminal):
        os.close(end)


def test_in_a_terminal_the_server_says_when_it_answers(service: Service, terminal: tuple[int, int]) -> None:
    with service.started(output=terminal[1]) as process:
        said = read_until(terminal[0], b"runs at", process)
        assert service.model() == ["started"]  # Not a moment too early.
        address = f"http://127.0.0.1:{service.port}"
        assert httpx.get(address, trust_env=False).status_code == 200
        process.send_signal(signal.SIGINT)
        _, errors = process.communicate(timeout=service.stop_seconds)
    assert process.returncode == 130 and errors == ""
    assert said.splitlines() == [
        "Panestria is starting.",
        f"Panestria runs at {address} until you press Ctrl+C or close this window.",
    ]


def test_a_stop_during_the_start_does_not_say_that_the_server_runs(service: Service, terminal: tuple[int, int]) -> None:
    (service.home / "slow").touch()
    with service.started(output=terminal[1]) as process:
        read_until(terminal[0], b"starting", process)
        deadline = time.monotonic() + 60
        while not service.model():
            assert process.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        process.send_signal(signal.SIGINT)
        time.sleep(0.5)
        (service.home / "slow").unlink()
        _, errors = process.communicate(timeout=service.stop_seconds)
        with pytest.raises(BlockingIOError):
            os.read(terminal[0], 1024)
    assert process.returncode == 130 and errors == ""
    assert service.model() == ["started", "stopped"]


def test_a_lost_terminal_does_not_end_a_server_that_was_told_to_stay(
    service: Service, terminal: tuple[int, int]
) -> None:
    (service.home / "slow").touch()
    before = signal.signal(signal.SIGHUP, signal.SIG_IGN)  # The child inherits it, as with `trap '' HUP`.
    try:
        with service.started(output=terminal[1]) as process:
            read_until(terminal[0], b"starting", process)
            nothing = os.open(os.devnull, os.O_RDWR)
            for end in terminal:  # The numbers stay taken, so that the fixture closes nothing else.
                os.dup2(nothing, end)
            os.close(nothing)
            (service.home / "slow").unlink()
            service.wait_until_ready(process)
            process.send_signal(signal.SIGTERM)
            _, errors = process.communicate(timeout=service.stop_seconds)
    finally:
        signal.signal(signal.SIGHUP, before)
    assert process.returncode in {0, -signal.SIGTERM} and errors == ""
    assert service.model() == ["started", "stopped"]


def test_a_stop_during_the_start_stops_the_model_too(service: Service) -> None:
    with service.started() as process:
        assert process.stdout is not None and "STARTING" in process.stdout.readline()
        process.send_signal(signal.SIGTERM)
        process.communicate(timeout=service.stop_seconds)
    assert process.returncode in {0, -signal.SIGTERM}
    assert service.model() in ([], ["started", "stopped"])


def test_after_a_crash_the_same_command_starts_again(owner: Installation) -> None:
    """With the real model runtime. A server that is killed leaves the container and the socket of its model."""
    local = owner.folder / "local"
    local.mkdir(mode=0o700)
    shutil.copy(owner.folder / "local.json", local)
    address = owner.folder / "database.url"
    address.touch(mode=0o600)
    address.write_text(owner.database)
    commands = owner.folder / "bin"  # Its docker shows only the containers of this test.
    environment = {"HOME": str(owner.folder / "home"), "PATH": f"{commands}:{os.environ['PATH']}", "LANG": "C.UTF-8"}
    unit = installed_unit(commands, environment, owner.folder)
    name, _, chosen = value(unit, "Environment")[0].partition("=")
    program, *arguments = value(unit, "ExecStart")
    assert program == str(SCRIPT)
    command = [sys.executable, str(CHILD), str(owner.folder), *arguments, "--assets", str(owner.folder / "assets")]

    def start() -> subprocess.Popen[str]:
        process = subprocess.Popen(
            command,
            env={**environment, name: chosen},
            umask=0o077,
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        owner.servers.append(process)
        return owner.ready(process)

    kill(start())  # Restart=on-failure
    (left,) = owner.containers()
    again = start()
    assert owner.ask().json()["text"] == "READY"
    assert left not in owner.containers() and len(owner.containers()) == 1
    again.terminate()
    again.communicate(timeout=int(value(unit, "TimeoutStopSec")[0]))
    assert owner.containers() == []


def test_a_second_server_is_refused_and_the_first_goes_on(service: Service, r1_database: str) -> None:
    with service.started() as process:
        service.wait_until_ready(process)
        # This is how `service install` knows that the answer came from its own server.
        origin = f"http://127.0.0.1:{service.port}"
        assert _has_port(str(process.pid), origin) and not _has_port(str(os.getpid()), origin)
        # Nothing may listen twice on the port of the installation.
        assert service.refusal() == "local_bind_unavailable"
        # With another port, the lock of the model says no.
        settings = service.home / "my data 100%/local/local.json"
        other = settings.with_name("other.json")
        other.write_text(json.dumps({**json.loads(settings.read_text()), "bind_port": free_port()}))
        other.chmod(0o600)
        assert service.refusal("--config", other, PANESTRIA_DATABASE_URL=r1_database) == "primary_in_use"
        assert process.poll() is None and service.model() == ["started"]
        assert httpx.get(f"http://127.0.0.1:{service.port}/", trust_env=False).status_code == 200
