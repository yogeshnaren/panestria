"""`panestria setup` with the real Docker: the database that it makes, interruptions at every step, and the way back."""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from uuid import UUID

import psycopg
import pytest
from test_ask_policy import apply, build_policy, current, offline
from typer.testing import CliRunner

import setup_support
from panestria import installation
from panestria.cli import setup
from panestria.cli.main import app
from panestria.config_local import LocalApplicationSettings, create_local_token, load_local_settings
from panestria.fsutil import write_private
from panestria.ops import database
from panestria.ops.folder import SetupStopped, open_folder

SUPPORT = Path(setup_support.__file__)


def docker(*command: str) -> str:
    return subprocess.run(["docker", *command], check=True, capture_output=True, text=True, timeout=60).stdout.strip()


def exists(kind: str, name: str) -> bool:
    return subprocess.run(["docker", kind, "inspect", name], capture_output=True, timeout=60).returncode == 0


@pytest.fixture
def home(r1_database: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """An empty installation. ``r1_database`` has brought the image of the database to this computer."""
    home = tmp_path / "home"
    monkeypatch.setenv("PANESTRIA_HOME", str(home))
    monkeypatch.delenv(installation.DATABASE_URL, raising=False)
    try:
        yield home
    finally:
        # The name contains a hash of this test's own folder.
        subprocess.run(["docker", "rm", "--force", "--volumes", database.name(home)], capture_output=True, timeout=60)
        subprocess.run(["docker", "volume", "rm", database.name(home)], capture_output=True, timeout=60)


def provide() -> str:
    with open_folder() as folder:
        return database.provide(folder)


def query(address: str, text: str) -> list[tuple[object, ...]]:
    with psycopg.connect(address, connect_timeout=5) as connection:
        cursor = connection.execute(text)  # type: ignore[arg-type]
        return cursor.fetchall() if cursor.description else []


def test_the_database_that_setup_makes(home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Everything that a list of processes shows of the calls of Docker.
    programs, calls = tmp_path / "bin", tmp_path / "calls"
    programs.mkdir()
    (programs / "docker").write_text(f"#!/bin/sh\necho \"$@\" >> '{calls}'\nexec '{shutil.which('docker')}' \"$@\"\n")
    (programs / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", f"{programs}:{os.environ['PATH']}")

    address = provide()
    name, file = database.name(home), home / "database.url"
    known = database._own_address(address)
    assert known is not None
    password, port = known
    assert file.read_text().strip() == address and stat.S_IMODE(file.stat().st_mode) == 0o600
    assert "ALTER" not in calls.read_text() and "POSTGRES_PASSWORD=" not in calls.read_text()
    assert "container create" in calls.read_text()
    for shown in (calls.read_text(), docker("inspect", name), docker("logs", name)):
        assert password not in shown

    found = json.loads(docker("inspect", name))[0]
    host = found["HostConfig"]
    assert host["PortBindings"] == {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(port)}]}
    low, high = map(int, Path("/proc/sys/net/ipv4/ip_local_port_range").read_text().split())
    assert not low <= port <= high
    assert host["RestartPolicy"]["Name"] == "unless-stopped" and host["CapDrop"] == ["ALL"]
    assert host["ReadonlyRootfs"] and host["SecurityOpt"] == ["no-new-privileges=true"]
    assert host["Memory"] == host["MemorySwap"] == database.MEMORY and host["PidsLimit"] == 256
    assert found["Config"]["User"] == "postgres" and found["Config"]["Image"] == database.IMAGE
    status = Path(f"/proc/{found['State']['Pid']}/status").read_text()
    assert "CapEff:\t0000000000000000" in status and "NoNewPrivs:\t1" in status

    query(address, "CREATE TABLE kept AS SELECT 1 AS one")
    with pytest.raises(psycopg.OperationalError):
        query(address.replace(password, "x" * 43), "SELECT 1")
    before = docker("inspect", "--format", "{{.Id}} {{.State.StartedAt}}", name)
    calls.unlink()
    assert provide() == address
    assert {line.split()[1] for line in calls.read_text().splitlines()} <= {"inspect", "start"}  # Nothing to do.
    assert docker("inspect", "--format", "{{.Id}} {{.State.StartedAt}}", name) == before

    # As after a restart of the computer.
    docker("restart", name)
    assert provide() == address and query(address, "SELECT one FROM kept") == [(1,)]


def test_a_lost_address_and_a_taken_port_lose_no_data(home: Path) -> None:
    address, name = provide(), database.name(home)
    query(address, "CREATE TABLE kept AS SELECT 1 AS one")
    (home / "database.url").unlink()
    again = provide()
    assert again != address and query(again, "SELECT one FROM kept") == [(1,)]
    with pytest.raises(psycopg.OperationalError):
        query(address, "SELECT 1")  # The old password is no longer valid.

    known = database._own_address(again)
    assert known is not None
    docker("stop", name)
    with socket.socket() as other:
        other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        other.bind(("127.0.0.1", known[1]))
        other.listen()
        moved = provide()
    now = database._own_address(moved)
    assert now is not None and now[0] == known[0] and now[1] != known[1]
    assert query(moved, "SELECT one FROM kept") == [(1,)] and (home / "database.url").read_text().strip() == moved


def test_a_database_that_was_never_ready_is_made_anew(home: Path) -> None:
    """As if the power had failed while PostgreSQL wrote its first files."""
    name = database.name(home)
    with open_folder() as folder:
        folder.database_unfinished = True
    docker("volume", "create", "--label", f"{database.LABEL}={home}", name)
    docker(
        *("run", "--rm", "--network", "none", "--entrypoint", "sh", "--mount", f"type=volume,src={name},dst=/data"),
        *(database.IMAGE, "-c", "echo 16 > /data/PG_VERSION"),
    )
    assert query(provide(), "SELECT 1") == [(1,)]
    with open_folder() as folder:
        assert not folder.database_unfinished


@pytest.mark.parametrize("kind", ["container", "volume"])
def test_what_somebody_else_has_made_stays(home: Path, kind: str) -> None:
    name = database.name(home)
    create = ("create", "--name", name, database.IMAGE) if kind == "container" else ("create", name)
    docker(kind, *create)
    before = docker(kind, "inspect", name)
    with pytest.raises(SetupStopped, match="database_name_taken"):
        provide()
    with open_folder() as folder:
        folder.database_unfinished = True
    with pytest.raises(SetupStopped, match="database_name_taken"):
        provide()
    removed = CliRunner().invoke(app, ["uninstall", "--yes"])
    assert removed.exit_code == 2 and docker(kind, "inspect", name) == before
    assert not (home / "database.url").exists()


def test_the_database_of_the_owner_is_used_as_it_is(home: Path, r1_database: str) -> None:
    with open_folder():
        installation.database_file().write_text(r1_database)
        installation.database_file().chmod(0o600)
    assert provide() == r1_database
    assert not exists("container", database.name(home)) and not exists("volume", database.name(home))


@pytest.fixture
def command(home: Path, tmp_path: Path) -> Iterator[list[str]]:
    """How to run `panestria` in a process of its own, for this installation."""
    setup_support.put_small_model(tmp_path / "ollama")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HOME", str(tmp_path / "user"))
        patch.setenv("OLLAMA_MODELS", str(tmp_path / "ollama"))
        yield [sys.executable, str(SUPPORT)]


def free_port() -> str:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return str(probe.getsockname()[1])


# In the order in which setup gets there.
PLACES = [
    "panestria.cli.setup:_missing_images",
    "panestria.ops.database:volume",
    "panestria.ops.database:_free_port",
    "panestria.ops.database:_create",
    "panestria.ops.database:_start",
    "panestria.ops.database:_set_password",
    "panestria.ops.database:write_private",
    "panestria.ops.database:provide",
    "during the migrations",
    "panestria.cli.setup:_migrate",
    "panestria.cli.setup:_prepare_worker",
    "panestria.ops.model_files:_bring",
    "panestria.cli.setup:_bring_model",
    "panestria.cli.local_init:write_private",
    "panestria.cli.local_init:load_local_settings",
    "panestria.cli.setup:_prepare_owner",
]


def test_setup_goes_on_after_a_kill_at_every_step(home: Path, command: list[str]) -> None:
    """Each run gets further than the one before, so it has also got over the place where that one was killed."""
    arguments, left = ["setup", "--yes", "--json", "--port", free_port()], {}
    for place in PLACES:
        killed = subprocess.run([*command, place, *arguments], capture_output=True, text=True, timeout=200)
        assert killed.returncode == -signal.SIGKILL, (place, killed.stdout, killed.stderr)
        assert killed.stdout == ""
        left[place.split(":")[-1]] = {path.name for path in home.rglob("*")}
        if place == "panestria.ops.database:_free_port":  # The new volume is still empty.
            assert json.loads((home / ".setup.json").read_text())["database_unfinished"] is True
    assert "database.url" not in left["_set_password"] and "database.url" in left["provide"]
    assert "local.token" in left["write_private"] and "local.json" not in left["write_private"]
    assert "local.json" in left["load_local_settings"]

    done = subprocess.run([*command, "-", *arguments], capture_output=True, text=True, timeout=200)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["status"] == "READY"
    settings, token = load_local_settings(home / "local/local.json")
    address = (home / "database.url").read_text().strip()
    assert query(address, "SELECT project_id FROM panestria.local_project_setup") == [(settings.project_id,)]
    assert not [path for path in home.rglob("*") if path.name.endswith((".new", "-partial"))]
    assert token.get_secret_value() not in done.stdout + done.stderr and address not in done.stdout + done.stderr

    # Once more, with everything in place.
    before = {path: path.stat().st_mtime_ns for path in home.rglob("*") if path.is_file() and path.name[0] != "."}
    again = subprocess.run([*command, "-", *arguments[:-2]], capture_output=True, text=True, timeout=200)
    assert again.returncode == 0 and json.loads(again.stdout) == json.loads(done.stdout)
    assert {path: path.stat().st_mtime_ns for path in before} == before


def test_uninstall(home: Path, command: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    name = database.name(home)
    subprocess.run([*command, "-", "setup", "--yes", "--port", free_port()], check=True, capture_output=True)
    address = (home / "database.url").read_text().strip()

    asked = CliRunner().invoke(app, ["uninstall"])
    assert asked.exit_code == 2 and exists("container", name)  # Nobody could answer.
    assert name in asked.stderr and address not in asked.stderr
    monkeypatch.setattr(setup, "_somebody_is_here", lambda: True)
    assert CliRunner().invoke(app, ["uninstall"], input="n\n").exit_code == 2 and exists("container", name)
    kept = {path for path in home.rglob("*")}
    assert CliRunner().invoke(app, ["uninstall", "--yes"]).exit_code == 0
    assert not exists("container", name) and exists("volume", name) and {path for path in home.rglob("*")} == kept

    # The way back again, with the same data.
    subprocess.run([*command, "-", "setup"], check=True, capture_output=True)
    assert (home / "database.url").read_text().strip() == address
    assert len(query(address, "SELECT 1 FROM panestria.local_project_setup")) == 1

    monkeypatch.setattr(setup, "_somebody_is_here", lambda: False)
    assert CliRunner().invoke(app, ["uninstall", "--delete-data", "--yes"], input="home\n").exit_code == 2
    monkeypatch.setattr(setup, "_somebody_is_here", lambda: True)
    wrong = CliRunner().invoke(app, ["uninstall", "--delete-data", "--yes"], input="something\n")
    assert wrong.exit_code == 2 and exists("container", name) and {path for path in home.rglob("*")} == kept
    assert f"file      {home / 'database.url'}" in wrong.stderr

    def interrupted(_: Path) -> None:
        raise RuntimeError

    with monkeypatch.context() as patch:
        patch.setattr(database, "remove_volume", interrupted)
        assert CliRunner().invoke(app, ["uninstall", "--delete-data"], input="home\n").exit_code == 1
    assert exists("volume", name) and not (home / "database.url").exists()
    with open_folder() as folder:
        assert folder.database_unfinished  # So setup would make a new one, and not look for the old one.
    (home / "venv").mkdir()
    (home / "local/note.txt").write_text("of the owner")
    assert CliRunner().invoke(app, ["uninstall", "--delete-data"], input="home\n").exit_code == 0
    assert not exists("container", name) and not exists("volume", name)
    left = {str(path.relative_to(home)) for path in home.rglob("*") if path.name[0] != "."}
    assert left == {"venv", "local", "local/note.txt"}


def test_an_older_database_needs_its_owner(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Setup never changes tables that hold data. `panestria db upgrade` does, after a backup."""
    address = provide()
    monkeypatch.setattr(setup.db, "_state", lambda _: ("0001", "0002"))
    monkeypatch.setattr(setup.db, "_upgrade", lambda _: pytest.fail("The tables were changed"))
    with open_folder() as folder, pytest.raises(SetupStopped, match="database_schema_behind") as stopped:
        setup._migrate(folder, address)
    program = stopped.value.advice.split("`")[1].removeprefix("docker ").split(" >")[0]
    assert docker(*program.replace("-Fc", "-Fp").split()).startswith("--")
    assert "panestria db upgrade" in stopped.value.advice


def test_a_later_policy_stays(r1_task: dict[str, str], home: Path) -> None:
    """Setup is run again after a Build setup has applied a broader policy to the project."""
    actor = offline(r1_task)
    applied = apply(r1_task, actor, build_policy(current(r1_task, actor)))
    setup_support.put_small_model(home / "models")
    (home / "models/manifests").mkdir()
    (home / "local").mkdir(mode=0o700)
    settings = LocalApplicationSettings(
        schema_version=1, owner_id=UUID(actor.owner_id), project_id=UUID(actor.project_id),
        token_file=home / "local/local.token", model_cache=home / "models", runtime_directory=home / "local/runtime",
    )  # fmt: skip
    create_local_token(settings.token_file)
    write_private(home / "local/local.json", settings.model_dump_json().encode())
    with open_folder() as folder:
        assert setup._prepare_owner(folder, r1_task["dsn"], home / "models", 8768) == settings
    assert current(r1_task, actor) == applied


def test_a_database_that_is_gone(home: Path) -> None:
    with open_folder() as folder:
        gone = f"postgresql://panestria:{'x' * 43}@127.0.0.1:1/panestria"
        installation.database_file().write_text(gone)
        installation.database_file().chmod(0o600)
        assert database.provide(folder) == gone
        monkeypatch = pytest.MonkeyPatch()
        with monkeypatch.context() as patch, pytest.raises(SetupStopped, match="database_unavailable") as stopped:
            patch.setenv(installation.DATABASE_URL, gone)
            setup._migrate(folder, gone)
    assert "mv " in stopped.value.advice and "xxx" not in stopped.value.advice + stopped.value.found
