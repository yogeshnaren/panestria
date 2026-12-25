"""What `panestria doctor` says about a server is what its next start does. The model is synthetic, all else is real."""

from __future__ import annotations

import os
import pty
import signal
import socket
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from test_ask_crash_recovery import CHILD, SERVE, Installation, docker, installed, kill, until
from test_ask_crash_recovery import owner as owner  # A fixture.
from test_local_server import configured as configured  # A fixture.

from panestria.config_local import LocalApplicationSettings
from panestria.ops import doctor
from panestria.ops.doctor import Check
from panestria.resources.primary import lease_holder


@pytest.fixture
def look(owner: Installation, monkeypatch: pytest.MonkeyPatch) -> Callable[[str], Check]:
    """One check of `panestria doctor` for this installation. It sees only the containers of this test."""
    return looking_at(owner, monkeypatch)


def looking_at(owner: Installation, monkeypatch: pytest.MonkeyPatch) -> Callable[[str], Check]:
    settings = LocalApplicationSettings.model_validate_json((owner.folder / "local.json").read_text())

    def look(name: str) -> Check:
        with monkeypatch.context() as patch:
            patch.setenv("HOME", str(owner.folder / "home"))
            patch.setenv("PATH", f"{owner.folder / 'bin'}:{os.environ['PATH']}")
            patch.setattr(doctor, "own_settings", lambda: settings)
            (check,) = doctor.examine([entry for entry in doctor.EVERYTHING if entry[0] == name])
            return check

    return look


@pytest.fixture
def terminal(owner: Installation) -> Iterator[tuple[subprocess.Popen[bytes], int]]:
    """`panestria serve` in a terminal of its own. Closing the number that comes with it closes the window."""
    window, inside = pty.openpty()
    server = subprocess.Popen(
        [sys.executable, "-c", TERMINAL, sys.executable, str(CHILD), str(owner.folder), *SERVE, "--config",
         str(owner.folder / "local.json"), "--assets", str(owner.folder / "assets")],
        stdin=inside, stdout=inside, stderr=inside, start_new_session=True,
        env={**os.environ, "HOME": str(owner.folder / "home"), "PANESTRIA_DATABASE_URL": owner.database,
             "PATH": f"{owner.folder / 'bin'}:{os.environ['PATH']}"},
    )  # fmt: skip
    os.close(inside)
    try:
        yield server, window
    finally:
        server.kill()
        server.wait()


# Take the terminal, as a shell does, and become the program.
TERMINAL = "import fcntl, os, sys, termios; fcntl.ioctl(0, termios.TIOCSCTTY, 0); os.execv(sys.argv[1], sys.argv[1:])"


def test_closing_the_terminal_ends_the_server_and_its_model(
    owner: Installation, terminal: tuple[subprocess.Popen[bytes], int]
) -> None:
    server, window = terminal
    until(lambda: (owner.bridge / "model.sock").is_socket() or server.poll() is not None, "server_not_started")
    owner.ready(server)  # type: ignore[arg-type]
    assert len(owner.containers()) == 1
    os.close(window)
    server.wait(timeout=30)
    assert owner.containers() == [] and not (owner.bridge / "model.sock").exists()


def test_a_server_that_shall_outlive_its_terminal_does(owner: Installation) -> None:
    """`nohup panestria serve` ignores this signal before the program starts."""
    before = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        server = owner.start()
    finally:
        signal.signal(signal.SIGHUP, before)
    owner.ready(server)
    server.send_signal(signal.SIGHUP)
    with pytest.raises(subprocess.TimeoutExpired):
        server.wait(timeout=3)
    assert owner.ask().json()["text"] == "READY" and server.poll() is None


def test_doctor_knows_whether_this_server_runs(owner: Installation, look: Callable[[str], Check]) -> None:
    assert "is free" in look("port").found and look("start").status == "OK"
    server = owner.ready(owner.start())
    running = Check("port", "OK", f"Panestria is running on port {owner.port}")
    assert look("port") == running and look("start").status == "OK"
    server.send_signal(signal.SIGSTOP)  # Busy, or on a very slow disk. It answers nobody.
    assert look("port") == running and look("start").status == "OK"
    server.send_signal(signal.SIGCONT)
    kill(server)
    # The next start removes what is left, so nothing has to be done.
    assert "is free" in look("port").found
    assert look("start").status == "OK" and "next start removes it" in look("start").found
    owner.ready(owner.start())
    assert "next start" not in look("start").found


def test_doctor_does_not_take_another_installation_for_this_one(
    owner: Installation, look: Callable[[str], Check]
) -> None:
    with installed(owner.database, owner.actor) as other:
        text = (
            (other.folder / "local.json")
            .read_text()
            .replace(f'"bind_port": {other.port}', f'"bind_port": {owner.port}')
        )
        (other.folder / "local.json").write_text(text)
        other.port = owner.port
        server = other.ready(other.start())
        port = look("port")
        assert port.status == "PROBLEM" and f"sport = :{owner.port}" in port.advice
        # It has another lock and other files, but the same port. Now one with the same user and another port.
        kill(server)
    second = owner.folder / "second"
    (second / "runtime").mkdir(parents=True, mode=0o700)
    port_of_second = owner.configure("second.json")
    settings = (
        (owner.folder / "second.json").read_text().replace(str(owner.folder / "runtime"), str(second / "runtime"))
    )
    (owner.folder / "second.json").write_text(settings)
    server = owner.ready(owner.start(config="second.json"), port_of_second)
    assert "is free" in look("port").found
    start = look("start")
    assert start.status == "PROBLEM" and f"`kill {server.pid}`" in start.advice
    assert owner.refused(owner.start()) == "primary_in_use"
    subprocess.run(["sh", "-c", f"kill {server.pid}"], check=True)
    server.wait(timeout=30)
    assert look("start").status == "OK"
    owner.ready(owner.start())


def test_doctor_names_a_container_that_stops_the_start(owner: Installation, look: Callable[[str], Check]) -> None:
    foreign = owner.left_container(1, "1", str(uuid4()))
    name = docker("inspect", "--format={{.Name}}", foreign).lstrip("/")
    start = look("start")
    assert start.status == "PROBLEM" and name in start.found and f"`docker rm --force {name}`" in start.advice
    assert owner.refused(owner.start()) == "existing_model_service_preserved"
    assert owner.containers() == [foreign]  # Neither of them has touched it.
    subprocess.run(["sh", "-c", start.advice.split("`")[1]], check=True, capture_output=True)
    assert look("start").status == "OK"
    owner.ready(owner.start())


def test_doctor_names_what_is_at_the_place_of_the_socket(owner: Installation, look: Callable[[str], Check]) -> None:
    owner.bridge.mkdir(parents=True, mode=0o700)
    owner.bridge.parent.chmod(0o700)
    path = owner.bridge / "model.sock"
    with socket.socket(socket.AF_UNIX) as left:
        left.bind(str(path))
    assert path.is_socket() and look("start").status == "OK"  # Nobody listens any more.
    path.unlink()
    path.write_text("something")
    start = look("start")
    assert start.status == "PROBLEM" and str(path) in start.found
    assert owner.refused(owner.start()) == "model_socket_directory_not_private_or_busy"
    subprocess.run(["sh", "-c", start.advice.split("`")[1]], check=True)
    assert look("start").status == "OK"
    owner.ready(owner.start())
    assert Path(f"{path}.old").read_text() == "something"


def test_a_server_that_has_ended_gives_its_lock_back(configured: Any) -> None:
    config, _, _, app, _ = configured
    with TestClient(app, base_url=config.origin):
        assert lease_holder(config.runtime_directory) == os.getpid()
    assert lease_holder(config.runtime_directory) is None
