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
from collections.abc import Callable, Iterator
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest
import typer
from test_ask_policy import apply, build_policy, current, offline
from test_local_server import configuration
from typer.testing import CliRunner, Result

import setup_support
from migration_harness import MigrationDatabase, current_head, previous_head, seed_representative_rows
from panestria import installation
from panestria.api.db import open_database
from panestria.cli import setup
from panestria.cli.main import app
from panestria.config_local import LocalApplicationSettings, create_local_token, load_local_settings
from panestria.fsutil import write_private
from panestria.inference import runtime
from panestria.kernel.local_setup import LocalSetupIntent, LocalSetupService
from panestria.kernel.uow import UnitOfWork
from panestria.ops import database, model_files
from panestria.ops.folder import Folder, SetupStopped, open_folder
from panestria.resources.primary import PrimaryLease, state_directory
from panestria.sandbox.agent_container import RunName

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
        write_private(installation.database_file(), r1_database.encode())
    assert provide() == r1_database
    assert not exists("container", database.name(home)) and not exists("volume", database.name(home))


def test_an_address_of_the_owner_is_not_replaced_after_a_setup(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """It can look like one of setup, whose container still exists. Setup only knows what it has written itself."""
    first = provide()
    known = database._own_address(first)
    assert known is not None
    theirs = first.replace(known[0], "x" * 43).replace(str(known[1]), "19555")
    write_private(home / "database.url", theirs.encode() + b"\n")
    assert provide() == theirs and (home / "database.url").read_text().strip() == theirs

    # And it stays when everything of setup is deleted.
    monkeypatch.setattr(setup, "_somebody_is_here", lambda: True)
    removed = CliRunner().invoke(app, ["uninstall", "--delete-data"], input="home\n")
    assert removed.exit_code == 0 and (home / "database.url").read_text().strip() == theirs
    assert str(home / "database.url") not in removed.stderr.split("This is removed:")[1].split("The program stays")[0]
    assert "is yours. It stays" in removed.stderr and "not what is in the other database" in removed.stdout
    assert theirs not in removed.output and not exists("volume", database.name(home))


def uninstall(*options: str, answer: str | None = None) -> Result:
    """Somebody is there and agrees."""
    os.environ.pop(installation.DATABASE_URL, None)  # A command takes it from the file, in this process.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(setup, "_somebody_is_here", lambda: True)
        name = Path(os.environ["PANESTRIA_HOME"]).name
        return CliRunner().invoke(app, ["uninstall", *options], input=f"{answer or (name if options else 'y')}\n")


def test_the_database_of_setup_is_known_without_the_record(home: Path) -> None:
    """The owner has followed the advice for a damaged one."""
    provide()
    (home / ".setup.json").write_text("{")
    stopped = uninstall("--delete-data")
    assert stopped.exit_code == 2 and "still finds the database" in stopped.stderr
    subprocess.run(["sh", "-c", stopped.stderr.split("`")[1]], check=True)
    removed = uninstall("--delete-data")
    assert removed.exit_code == 0 and f"volume    {database.name(home)}" in removed.stderr
    assert "It stays" not in removed.stderr and "other database" not in removed.stdout
    assert not exists("container", database.name(home)) and not exists("volume", database.name(home))


def test_the_owner_has_the_port_of_a_stopped_container(home: Path) -> None:
    known = database._own_address(provide())
    assert known is not None
    name, file = database.name(home), home / "database.url"
    theirs = f"postgresql://someone:synthetic@127.0.0.1:{known[1]}/theirs"
    docker("stop", name)
    write_private(file, theirs.encode())
    with socket.create_server(("127.0.0.1", known[1])):
        assert provide() == theirs and file.read_text() == theirs and exists("container", name)
        removed = uninstall("--delete-data")
    assert removed.exit_code == 0 and str(file) not in removed.stderr.split("The program stays")[0]
    assert f"stays, unless it is the one in {name}" in removed.stderr
    assert file.read_text() == theirs and not exists("volume", name)


def test_another_way_to_write_the_address(home: Path) -> None:
    address = provide()
    query(address, "CREATE TABLE kept AS SELECT 1 AS one")
    file = home / "database.url"
    write_private(file, address.replace("127.0.0.1", "localhost").encode())
    # The container is made anew, with the same data and the same password.
    assert uninstall().exit_code == 0 and not exists("container", database.name(home))
    assert provide() == address and query(address, "SELECT one FROM kept") == [(1,)]

    query(address, "CREATE ROLE theirs LOGIN PASSWORD 'synthetic'")
    known = database._own_address(address)
    assert known is not None
    theirs = address.replace(f"panestria:{known[0]}", "theirs:synthetic").replace("127.0.0.1", "localhost")
    write_private(file, theirs.encode())
    assert uninstall().exit_code == 0 and provide() == theirs and query(theirs, "SELECT 1") == [(1,)]
    removed = uninstall("--delete-data")
    assert removed.exit_code == 0 and "It stays" not in removed.stderr and "other database" not in removed.stdout
    assert not exists("volume", database.name(home)) and not home.exists()


def test_an_installation_that_was_moved(home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    provide()
    with open_folder() as folder:
        folder.will_make(home / "models")
    (home / "models").mkdir()
    name, new = database.name(home), tmp_path / "new"
    home.rename(new)
    monkeypatch.setenv("PANESTRIA_HOME", str(new))
    for options in ([], ["--delete-data"]):
        stopped = uninstall(*options)
        assert stopped.exit_code == 2 and f"is {name}, made for the folder {home}" in stopped.stderr
    docker("rm", "--force", name)
    stopped = uninstall("--delete-data")
    assert stopped.exit_code == 2 and "may be" in stopped.stderr and name in stopped.stderr
    assert (new / "database.url").exists() and exists("volume", name)

    # Both ways out.
    subprocess.run(["sh", "-c", stopped.stderr.split("`")[1]], check=True)
    left = uninstall("--delete-data")
    assert left.exit_code == 0 and exists("volume", name)
    assert left.stdout.endswith("The files of this installation were deleted. No database was.\n")
    (new / "database.url.old").rename(new / "database.url")
    new.rename(home)
    monkeypatch.setenv("PANESTRIA_HOME", str(home))
    assert uninstall("--delete-data").exit_code == 0 and not exists("volume", name)


def test_a_link_at_the_old_place_of_an_installation(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provide()
    home.rename(tmp_path / "new")
    home.symlink_to(tmp_path / "new")
    name = database.name(home)
    for place in (tmp_path / "new", home):
        monkeypatch.setenv("PANESTRIA_HOME", str(place))
        stopped = uninstall("--delete-data")
        assert stopped.exit_code == 2 and f"is {name}, made for the folder {home}" in stopped.stderr
        assert "in place of the link" in stopped.stderr
    docker("rm", "--force", name)
    assert f"is {name}, made for the folder {home}" in uninstall("--delete-data").stderr and exists("volume", name)


def test_the_copy_of_an_installation(home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    address = provide()
    with open_folder() as folder:
        folder.will_make(home / "models")
    (home / "models").mkdir()
    for copy in (tmp_path / "copy", tmp_path / "copy2"):
        shutil.copytree(home, copy)
        monkeypatch.setenv("PANESTRIA_HOME", str(copy))
        removed = uninstall("--delete-data")
        assert removed.exit_code == 0, removed.stderr
        assert f"belongs to the installation in {home}. It stays" in removed.stderr
        assert removed.stdout.endswith("The files of this installation were deleted. No database was.\n")
        assert not (copy / "models").exists() and (home / "models").exists()
        # The second time, only the volume is there, as after `panestria uninstall` in the first folder.
        if exists("container", database.name(home)):
            assert query(address, "SELECT 1") == [(1,)]
            docker("rm", "--force", database.name(home))
    assert exists("volume", database.name(home))


def test_a_database_that_was_removed_with_docker(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    provide()
    docker("rm", "--force", database.name(home))
    docker("volume", "rm", database.name(home))
    monkeypatch.setattr(database, "left_behind", lambda: [])  # Other tests can have left something on this computer.
    removed = uninstall("--delete-data")
    assert removed.exit_code == 0 and "no database of this installation any more" in removed.stderr
    assert "It stays" not in removed.stderr and "No database was." in removed.stdout and not home.exists()


def test_the_backup_is_of_the_database_that_is_deleted(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    address, name, file = provide(), database.name(home), home / "database.url"
    query(address, "CREATE TABLE kept AS SELECT 1 AS one")
    write_private(file, b"postgresql://someone@127.0.0.1:1/theirs")
    # `panestria backup` would save the other database, also with settings.
    monkeypatch.setattr(setup, "_can_back_up", lambda: True)

    def advice() -> str:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(typer, "prompt", lambda *_, **__: "no")
            return uninstall("--delete-data").stderr.split("first make a backup ")[1]

    assert advice().startswith(f"with `docker exec {name} pg_dump")
    docker("stop", name)
    assert advice().startswith(f"after `docker start {name}` with `docker exec {name} pg_dump")
    docker("rm", name)
    shown = advice()
    assert shown.startswith(f"after `mv '{file}' '{file}.old'` and `panestria setup`")
    subprocess.run(["sh", "-c", shown.split("`")[1]], check=True)
    assert query(provide(), "SELECT one FROM kept") == [(1,)]  # As setup does it.


def test_a_database_that_does_not_say_whether_it_is_used(home: Path) -> None:
    provide()
    name = database.name(home)
    docker("pause", name)
    refused = uninstall()
    assert refused.exit_code == 2 and f"`docker stop {name}`" in refused.stderr and exists("container", name)
    docker("unpause", name)
    docker("stop", name)
    assert uninstall().exit_code == 0 and not exists("container", name)


def test_a_password_that_cannot_be_set_is_nowhere(home: Path) -> None:
    address, name = provide(), database.name(home)
    query(address, "ALTER DATABASE panestria SET default_transaction_read_only = on")
    password = "synthetic" * 5
    with pytest.raises(SetupStopped, match="database_not_made") as stopped:
        database._set_password(home, password)
    assert password not in stopped.value.found + stopped.value.advice
    logged = subprocess.run(["docker", "logs", name], check=True, capture_output=True, text=True, timeout=60)
    assert "read-only transaction" in logged.stdout + logged.stderr  # It has failed for this reason.
    assert password not in logged.stdout + logged.stderr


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


def test_a_computer_that_is_too_small_gets_everything_but_the_model(home: Path, command: list[str]) -> None:
    def run(*arguments: str, small: bool) -> str:
        environment = {**os.environ, **({"PRETEND_TOO_SMALL": "1"} if small else {})}
        done = subprocess.run([*command, "-", *arguments], capture_output=True, text=True, timeout=200, env=environment)
        assert done.returncode == 0, done.stderr
        return done.stdout

    body = json.loads(run("setup", "--yes", "--json", "--port", free_port(), small=True))
    assert body["status"] == "READY" and "too small for the local model" in body["notes"][0]
    assert body["next_steps"] == ["panestria serve", "panestria pair-code --scope agents"]
    settings, _ = load_local_settings(home / "local/local.json")  # The server accepts them.
    assert not [path for path in settings.model_cache.rglob("*") if path.is_file()]
    text = run("setup", "--yes", small=True)
    assert "Starts the page." in text and "  2. http" in text and "panestria ask" not in text

    done = subprocess.run(
        [*command, "-", "uninstall", "--delete-data"], capture_output=True, text=True, timeout=200, input=""
    )
    assert str(home / "models") in done.stderr  # Setup knows that it has made the folders. Nobody said yes.

    # The disk moves to a larger computer.
    assert "panestria ask" in run("setup", "--yes", small=False)
    assert model_files.blob(settings.model_cache, setup_support._sha256(setup_support.PARTS[1])).is_file()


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
    # Every file and folder has a line, and the model has one for all of its files.
    shown = wrong.stderr.split("This is removed:")[1].split("The program stays")[0]
    with open_folder() as folder:
        made = folder.made()
    models = [path for path in made if path.is_relative_to(home / "models")]
    size = sum(path.stat().st_size for path in models if path.is_file())
    assert len(models) > 8 and shown.count("models") == 1 and size > 0
    assert f"model     {home}/models: what setup has put there of {setup.MODEL}, {round(size / 1e6)} MB" in shown
    for path in set(made) - set(models):
        assert f" {path}\n" in shown or f" {path}, with everything in it\n" in shown, path
    assert len(shown.strip().splitlines()) == len(made) - len(models) + 4  # Container, volume, model and notes.
    # The command for a backup, which it shows before it asks, works while the server is stopped.
    assert "first make a backup with `panestria backup`" in wrong.stderr
    saved = subprocess.run([*command, "-", "backup"], capture_output=True, text=True, timeout=100)
    assert saved.returncode == 0, saved.stderr
    # Without the token it does not, so there is another one.
    token = home / "local/local.token"
    token.rename(token.with_name("away"))
    refused = subprocess.run([*command, "-", "backup"], capture_output=True, text=True, timeout=100)
    assert refused.returncode == 2
    wrong = CliRunner().invoke(app, ["uninstall", "--delete-data"], input="something\n")
    program = wrong.stderr.split("first make a backup with `docker ")[1].split(" >")[0]
    assert docker(*program.replace("-Fc", "-Fp").split()).startswith("--")
    token.with_name("away").rename(token)
    assert f"The backups in {home}/backups stay" in wrong.stderr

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
    kept = "backups/" + Path(json.loads(saved.stdout)["file"]).name
    assert left == {"venv", "local", "local/note.txt", "backups", kept}


def test_lost_settings_and_a_lost_token_cost_nothing(home: Path, command: list[str]) -> None:
    def set_up(*options: str, code: int = 0) -> dict[str, str]:
        arguments = [*command, "-", "setup", "--yes", "--json", *options]
        done = subprocess.run(arguments, capture_output=True, text=True, timeout=200)
        assert done.returncode == code, done.stderr
        return {**json.loads(done.stderr.splitlines()[-1] if code else done.stdout), "stderr": done.stderr}

    port = ("--port", free_port())
    set_up(*port)
    file, token = home / "local/local.json", home / "local/local.token"
    address = (home / "database.url").read_text().strip()
    before, old = load_local_settings(file)

    token.unlink()
    assert "Each browser needs a new code.\n" in set_up()["stderr"]
    token.unlink()
    server = PrimaryLease(home / "local/runtime")  # As the server holds it.
    server.acquire()
    assert "Restart Panestria" in set_up()["stderr"]
    server.release()
    settings, new = load_local_settings(file)
    assert settings == before and new.get_secret_value() != old.get_secret_value()

    # As doctor says for damaged settings. The server has left its own files there.
    file.rename(file.with_name("local.json.old"))
    (home / "local/runtime").mkdir(mode=0o700, exist_ok=True)
    again = set_up(*port)["stderr"]
    assert str(before.project_id) in again and "use it again" in again
    assert load_local_settings(file) == (before, new)
    assert query(address, "SELECT project_id FROM panestria.local_project_setup") == [(before.project_id,)]

    # With several projects, only the owner can know.
    other = LocalSetupIntent(owner_id=uuid4(), project_id=uuid4(), intent="OFFLINE_ASK")
    with open_database(address) as connection:
        LocalSetupService().initialize(UnitOfWork(connection), other)
    file.unlink()
    stopped = set_up(*port, code=2)
    assert stopped["code"] == "project_choice_required" and not file.exists()
    for project in (before.project_id, other.project_id):
        assert f"Project {project} is from " in stopped["found"]
        assert f"`panestria setup --project {project} {' '.join(port)}`" in stopped["advice"]
    assert set_up(*port, "--project", str(uuid4()), code=2)["code"] == "project_unknown" and not file.exists()
    set_up(*port, "--project", str(other.project_id))
    chosen, _ = load_local_settings(file)
    assert (chosen.owner_id, chosen.project_id) == (other.owner_id, other.project_id)
    assert len(query(address, "SELECT 1 FROM panestria.local_project_setup")) == 2


def test_an_interrupted_deletion_does_not_block_setup(
    home: Path, command: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    arguments = [*command, "-", "setup", "--yes", "--json", "--port", free_port()]
    subprocess.run(arguments, check=True, capture_output=True)

    def interrupted(_: Folder) -> list[Path]:
        (home / "local/local.token").unlink()
        raise RuntimeError

    with monkeypatch.context() as patch:
        patch.setattr(setup, "_somebody_is_here", lambda: True)
        patch.setattr(Folder, "delete_made", interrupted)
        assert CliRunner().invoke(app, ["uninstall", "--delete-data"], input="home\n").exit_code == 1
    assert (home / "local/local.json").exists() and not exists("volume", database.name(home))
    os.environ.pop(installation.DATABASE_URL, None)  # The command has taken it from the file, in this process.
    done = subprocess.run(arguments, capture_output=True, text=True, timeout=200)
    assert done.returncode == 0 and json.loads(done.stdout)["status"] == "READY", done.stderr


def test_uninstall_waits_for_the_end_of_panestria(home: Path, command: list[str]) -> None:
    name, port = database.name(home), free_port()
    subprocess.run([*command, "-", "setup", "--yes", "--port", port], check=True, capture_output=True)
    address = (home / "database.url").read_text().strip()

    def refused(reason: str) -> None:
        for options in (["--yes"], ["--delete-data"]):
            result = CliRunner().invoke(app, ["uninstall", *options])
            assert result.exit_code == 2 and reason in result.stderr, result.stderr
        assert exists("container", name)

    # The server holds this lock, also while it does not answer; see test_doctor_and_server.py.
    server = PrimaryLease(home / "local/runtime")
    server.acquire()
    refused("Panestria is running")
    server.release()

    def yes_but_it_has_just_been_started(*_: object, **__: object) -> bool:
        server.acquire()
        return True

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(setup, "_somebody_is_here", lambda: True)
        patch.setattr(typer, "confirm", yes_but_it_has_just_been_started)
        late = CliRunner().invoke(app, ["uninstall"])
        assert late.exit_code == 2 and "Panestria is running" in late.stderr and exists("container", name)
    server.release()
    with socket.create_server(("127.0.0.1", int(port))):  # It accepts, but never answers.
        refused(f"uses the port {port} and does not answer")
    with psycopg.connect(address):
        refused("Another program is connected with the database")
    with psycopg.connect(address, application_name="pg_isready"):  # The container looks at its own health with it.
        assert not database.is_used(home)
    docker("stop", name)
    assert CliRunner().invoke(app, ["uninstall", "--yes"]).exit_code == 0 and not exists("container", name)


def left_container(bridge: Path, process: str, ticks: str) -> str:
    """The container of a model, as a server with this process has made it. It is never started."""
    identity = uuid4().hex
    labels = {
        "purpose": "local-model",
        "runtime": identity,
        "owner_uid": str(os.getuid()),
        "controller_pid": process,
        "controller_ticks": ticks,
        "controller_boot": runtime._boot_id(),
        "controller_pid_namespace": runtime._pid_namespace(),
    }
    bridge.mkdir(parents=True, exist_ok=True, mode=0o700)
    options = [part for key, value in labels.items() for part in ("--label", f"panestria.{key}={value}")]
    options += ["--user", f"{os.getuid()}:{os.getgid()}", "--mount", f"type=bind,src={bridge},dst=/bridge"]
    docker("create", "--name", f"panestria-model-{identity}", "--pull", "never", *options, database.IMAGE)
    return f"panestria-model-{identity}"


def test_uninstall_removes_the_model_of_a_killed_server(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "user"))  # For the lock of the model.
    provide()
    bridge, ticks = home / "local/runtime/model", runtime._start_ticks("self")
    assert ticks is not None
    killed = subprocess.Popen(["sleep", "60"])
    dead = str(killed.pid), str(runtime._start_ticks(str(killed.pid)))
    killed.kill()
    killed.wait()
    names = []
    try:
        names.append(left := left_container(bridge, *dead))
        names.append(of_a_running_one := left_container(bridge, str(os.getpid()), ticks))
        names.append(of_another_folder := left_container(tmp_path / "other/local/runtime/model", *dead))

        lock = PrimaryLease(state_directory())
        lock.acquire()  # Another server starts now. It would remove the container itself.
        result = uninstall()
        assert result.exit_code == 2 and "(primary_in_use)" in result.stderr, result.stderr
        assert exists("container", left) and exists("container", database.name(home))
        lock.release()

        result = uninstall()
        assert result.exit_code == 0 and f"container {left}: the model" in result.stderr, result.stderr
        assert not exists("container", left) and not exists("container", database.name(home))
        for other in (of_a_running_one, of_another_folder):
            assert exists("container", other) and other not in result.stderr
    finally:
        for name in names:
            subprocess.run(["docker", "rm", "--force", "--volumes", name], capture_output=True, timeout=60)


def agents_of(home: Path) -> tuple[Path, Path]:
    """What `panestria agents` and a thread leave in an installation: a sign-in, and a file in the copy of a project."""
    sign_in, work = home / "agents/sign-in/codex/auth.json", home / f"agent-copies/{uuid4()}/project/work.txt"
    for file in (sign_in, work, home / "agents/programs/codex"):
        file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        file.write_text("made up")
    (home / "agents/programs").chmod(0o500)  # A folder that nothing can be deleted from as it is.
    return sign_in, work


@pytest.mark.parametrize("with_setup", [True, False])
def test_uninstall_deletes_the_sign_in_of_an_agent_and_keeps_its_work(home: Path, with_setup: bool) -> None:
    if with_setup:
        provide()
    sign_in, work = agents_of(home)
    assert uninstall("--yes").exit_code == 0 and sign_in.exists() and work.exists()

    wrong = uninstall("--delete-data", answer="something")
    assert wrong.exit_code == 2 and sign_in.exists(), wrong.stderr
    assert f"{home / 'agents'}, with everything in it: the sign-ins, the programs and the conversations" in wrong.stderr
    assert f"What is in {home / 'agent-copies'} stays. It belongs to your agents" in wrong.stderr

    removed = uninstall("--delete-data")
    assert removed.exit_code == 0 and f"but not what is in {home / 'agent-copies'}." in removed.stdout, removed.stderr
    assert [path.name for path in home.iterdir()] == ["agent-copies"] and work.read_text() == "made up"

    shutil.rmtree(work.parent.parent)
    empty = uninstall("--delete-data")
    assert (
        empty.exit_code == 0
        and "agent-copies stays" not in empty.stderr
        and "but not" not in empty.stdout
        and not home.exists()
    ), empty.stderr


def test_uninstall_does_not_follow_a_link_to_agents(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sign_in, _ = agents_of(tmp_path / "elsewhere")
    home.mkdir(mode=0o700)
    (home / "agents").symlink_to(tmp_path / "elsewhere/agents")
    # What another user has behind the link does not stop it, because nothing there is deleted.
    (tmp_path / "elsewhere/agents/closed").mkdir(mode=0)
    monkeypatch.setattr(setup, "_is_of_another", lambda path: path.name == "closed")
    removed = uninstall("--delete-data")
    assert removed.exit_code == 0 and sign_in.exists() and (home / "agents").is_symlink()
    assert f"What is in {home / 'agents'} stays" in removed.stderr


def test_what_changed_during_the_question_is_not_deleted(home: Path, tmp_path: Path) -> None:
    """After the look and before the yes, a thread can begin, or a link can come where a folder was."""
    _, work = agents_of(home)
    with pytest.raises(SetupStopped):
        setup._delete_whole(home / "agent-copies")
    assert work.exists()

    sign_in, _ = agents_of(tmp_path / "elsewhere")
    programs, link = tmp_path / "elsewhere/agents/programs", tmp_path / "agents"
    link.symlink_to(tmp_path / "elsewhere/agents")
    setup._delete_whole(link)
    assert sign_in.exists() and stat.S_IMODE(programs.stat().st_mode) == 0o500


@pytest.fixture
def left_by() -> Iterator[Callable[..., RunName]]:
    """What a killed server leaves in Docker for one run of an agent. All of it is removed at the end."""
    made = list[RunName]()

    def make(installation_folder: Path, *kinds: str) -> RunName:
        name = RunName("project", str(uuid4()), 1, installation_folder.resolve() / "agents")
        made.append(name)
        labels = [word for key, value in name.labels.items() for word in ("--label", f"{key}={value}")]
        for kind in kinds:
            if kind == "network":
                docker("network", "create", "--internal", *labels, name.gate)
            else:
                docker("create", "--name", getattr(name, kind), "--pull", "never", *labels, database.IMAGE)
        return name

    yield make
    for name in made:
        for command in (
            ["rm", "--force", "--volumes", name.container, name.gate],
            ["network", "rm", "--force", name.gate],
        ):
            subprocess.run(["docker", *command], capture_output=True, timeout=60)


def test_what_a_killed_server_left_of_agents_ends_before_their_files_are_deleted(
    home: Path, tmp_path: Path, left_by: Callable[..., RunName]
) -> None:
    provide()
    agents_of(home)
    everything = ("container", "gate", "network")
    whole, only_network, other = (
        left_by(home, *everything),
        left_by(home, "network"),
        left_by(tmp_path / "other", *everything),
    )
    result = uninstall("--yes")
    assert result.exit_code == 0, result.stderr
    for line in (
        f"container {whole.container}: an agent,",
        f"container {whole.gate}: the gate of an agent",
        f"network {whole.gate}: the network between",
        f"network {only_network.gate}: the network between",
    ):
        assert line in result.stderr, result.stderr
    assert only_network.container not in result.stderr and other.gate not in result.stderr
    assert not any(exists("container", name) for name in (whole.container, whole.gate))
    assert not any(exists("network", name.gate) for name in (whole, only_network))
    assert all(exists("container", name) for name in (other.container, other.gate)) and exists("network", other.gate)


def test_the_data_stays_when_an_agent_cannot_be_ended(
    home: Path, left_by: Callable[..., RunName], monkeypatch: pytest.MonkeyPatch
) -> None:
    provide()
    sign_in, _ = agents_of(home)
    name = left_by(home, "container")
    monkeypatch.setattr(setup.agent_container, "remove", lambda _run: False)
    result = uninstall("--delete-data")
    assert result.exit_code != 0 and "cannot be looked for or removed" in result.stderr, result.stderr
    assert sign_in.exists() and exists("container", name.container) and exists("volume", database.name(home))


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

    # The container of setup is still there, but this is the database of the owner.
    theirs = "postgresql://someone@127.0.0.1:1/theirs"
    with open_folder() as folder, pytest.raises(SetupStopped, match="database_schema_behind") as stopped:
        setup._migrate(folder, theirs)
    assert "with `pg_dump`" in stopped.value.advice and "docker" not in stopped.value.advice


def test_a_backup_and_an_upgrade_of_an_older_database(home: Path, command: list[str]) -> None:
    """The way that the advice shows, with the real tables of the version before this one."""
    old = MigrationDatabase(provide())
    old.migrate("upgrade", previous_head())
    created = seed_representative_rows(old, workflow=False)
    (home / "local").mkdir(mode=0o700)
    settings, body = configuration(home / "local")
    settings.write_text(json.dumps({**body, "owner_id": created["owner"], "project_id": created["project"]}))
    with open_folder() as folder, pytest.raises(SetupStopped, match="database_schema_behind") as stopped:
        setup._migrate(folder, old.dsn)
    commands = stopped.value.advice.split("`")[1::2]
    assert commands == ["panestria backup", "panestria db upgrade"]
    for shown in commands:
        done = subprocess.run([*command, "-", *shown.split()[1:]], capture_output=True, text=True, timeout=100)
        assert done.returncode == 0, done.stderr
        if shown == "panestria backup":
            assert json.loads(done.stdout)["schema_revision"] == previous_head()
    with open_folder() as folder:
        setup._migrate(folder, old.dsn)
    assert old.revision() == current_head()


def test_another_role_in_the_stopped_database_of_setup(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    address, name = provide(), database.name(home)
    known = database._own_address(address)
    assert known is not None
    query(address, "CREATE ROLE theirs LOGIN SUPERUSER PASSWORD 'synthetic'")
    theirs = address.replace(f"panestria:{known[0]}", "theirs:synthetic")
    write_private(home / "database.url", theirs.encode())
    docker("stop", name)
    monkeypatch.setenv(installation.DATABASE_URL, theirs)
    with open_folder() as folder, pytest.raises(SetupStopped, match="database_unavailable") as stopped:
        setup._migrate(folder, database.provide(folder))
    command = stopped.value.advice.split("`")[1]
    assert command == f"docker start {name}"
    docker(*command.split()[1:])
    assert database._start(home, None) == known[1] and query(theirs, "SELECT 1") == [(1,)]


def test_a_first_setup_with_the_database_of_another_installation(
    r1_database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    other = LocalSetupIntent(owner_id=uuid4(), project_id=uuid4(), intent="OFFLINE_ASK")
    with open_database(r1_database) as connection:
        LocalSetupService().initialize(UnitOfWork(connection), other)
    found = setup._owner_and_project(r1_database, other.project_id, None, own_database=False)
    assert found == (other.owner_id, other.project_id)
    said = capsys.readouterr().err
    assert "This installation uses it too" in said and "again" not in said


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
        assert setup._prepare_owner(folder, r1_task["dsn"], home / "models", 8768, None) == settings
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
