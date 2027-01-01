"""`panestria setup --restore` with the real Docker: one file and one command on a new computer."""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from test_backup_restore import Installation, new_installation
from test_setup_command import command as command
from test_setup_command import docker, exists, free_port, query, uninstall
from test_setup_command import home as home

import setup_support
from migration_harness import current_head, disposable_database, migrated_copy, previous_head, seed_representative_rows
from panestria import installation
from panestria.cli import setup, setup_restore
from panestria.config_local import choose_graphics_card, load_local_settings
from panestria.contracts.memory import MemorySubmission
from panestria.fsutil import write_private
from panestria.kernel.local_setup import LocalSetupIntent, LocalSetupService
from panestria.kernel.uow import UnitOfWork
from panestria.memory.service import MemoryService
from panestria.ops import database, doctor, model_files, restore
from panestria.ops.backup_file import BackupFile, BackupWriter
from panestria.ops.folder import LOCK, RECORD, Folder, SetupStopped, open_folder

MEMORY = "The spare key is with the neighbours."


@pytest.fixture
def old(r1_database: str, tmp_path: Path) -> Iterator[Installation]:
    """An installation on another computer, with one memory and with a model in a folder of its own."""
    (tmp_path / "old").mkdir()
    with migrated_copy(r1_database, "old") as copied:
        with copied.connect() as connection:
            uow = UnitOfWork(connection)
            request = LocalSetupIntent(owner_id=str(uuid4()), project_id=str(uuid4()), intent="OFFLINE_ASK")
            LocalSetupService().initialize(uow, request)
            MemoryService().add(uow, request.actor(), MemorySubmission(body=MEMORY, label="PRIVATE", pinned=True))
            connection.commit()
        yield new_installation(copied.dsn, tmp_path / "old", str(request.owner_id), str(request.project_id))


@pytest.fixture
def saved(old: Installation, tmp_path: Path) -> Path:
    """The only thing that is left of it."""
    file = tmp_path / "a backup.zip"
    old.backup(file)
    old.drop_database()
    shutil.rmtree(old.home)
    return file


def run(command: list[str], place: str, *arguments: object) -> subprocess.CompletedProcess[str]:
    os.environ.pop(installation.DATABASE_URL, None)  # A command in this process has taken it from the file.
    words = [*command, place, "setup", "--yes", "--json", *map(str, arguments)]
    return subprocess.run(words, capture_output=True, text=True, timeout=200)


def stopped(done: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    assert done.returncode == 2 and done.stdout == "", done.stderr
    return json.loads(done.stderr.splitlines()[-1])


def memories(home: Path) -> list[tuple[object, ...]]:
    return query((home / "database.url").read_text().strip(), "SELECT body FROM panestria.memory_revision")


def contents(home: Path) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in home.rglob("*") if path.is_file()}


# In the order in which setup gets there.
PLACES = [
    "panestria.cli.setup_restore:read",
    "panestria.cli.setup:_missing_images",
    "panestria.ops.database:_create",
    "panestria.ops.database:provide",
    "panestria.ops.postgres_client:load",
    "panestria.ops.restore:_end_workflows",
    "panestria.ops.restore:_write_private",  # The token has its place,
    "panestria.ops.restore:_write_private",  # and now the settings too. The database is still empty.
    "panestria.ops.restore:restore",
    "panestria.cli.setup_restore:write_private",
    "panestria.cli.setup_restore:bring_back",
    "panestria.cli.setup:_migrate",
    "panestria.ops.model_files:_bring",
    "panestria.cli.setup:_bring_model",
    "panestria.cli.setup:_prepare_owner",
]


def test_a_new_computer_and_a_kill_at_every_step(home: Path, command: list[str], saved: Path) -> None:
    port, left = free_port(), []
    for place in PLACES:
        killed = run(command, place, "--restore", saved, "--port", port)
        assert killed.returncode == -signal.SIGKILL, (place, killed.stdout, killed.stderr)
        left.append({path.name for path in home.rglob("*")})
    assert left[1] <= {".setup.lock"} and "local.token" not in left[5]
    assert "local-token" in left[6] and "local.json" not in left[6] and "local.json" in left[7]

    done = run(command, "-", "--restore", saved)  # The port is known by now.
    assert done.returncode == 0, done.stderr
    result = json.loads(done.stdout)
    assert result["status"] == "READY" and result["dashboard"].endswith(f":{port}")
    assert "An earlier run" in result["restored"]["notices"][0]
    assert memories(home) == [(MEMORY,)]
    settings, _ = load_local_settings(home / "local/local.json")
    with BackupFile(saved) as backup:
        assert settings.token_file.read_bytes() == backup.content("local/token")
        assert result["restored"]["created_at"] == backup.manifest.created_at
    assert settings.model_cache == home / "models" and settings.token_file.is_relative_to(home)
    assert Folder(home).restoring is None

    # Now it is an installation like every other one.
    before = contents(home)
    refused = stopped(run(command, "-", "--restore", saved, "--port", port))
    assert refused["code"] == "installation_has_data" and "`panestria setup`" in refused["advice"]
    assert contents(home) == before
    again = json.loads(run(command, "-").stdout)
    assert again == {key: value for key, value in result.items() if key != "restored"}
    assert contents(home) == before and memories(home) == [(MEMORY,)]
    result = uninstall("--delete-data")
    assert result.exit_code == 0 and "These folders stay" not in result.stderr and not home.exists(), result.stderr


def test_the_result_in_words(home: Path, command: list[str], saved: Path) -> None:
    words = [*command, "-", "setup", "--yes", "--restore", str(saved), "--port", free_port()]
    done = subprocess.run(words, capture_output=True, text=True, timeout=200)
    assert done.returncode == 0, done.stderr
    assert "Use only a backup that you made yourself" in done.stderr
    assert "is back:\n  - Everything is as it was at" in done.stdout and "Pair your browsers" in done.stdout
    assert "model is not in a backup" not in done.stdout


def changed(file: Path, target: Path, **values: object) -> Path:
    """The same backup with another manifest."""
    with BackupFile(file) as backup:
        writer = BackupWriter(target)
        for part in backup.manifest.parts:
            writer.add(part.name, backup.read(part.name), part.mode)
        writer.close(backup.manifest.model_copy(update=values))
        writer.publish()
    return target


def test_a_refused_file_changes_nothing(home: Path, command: list[str], saved: Path, tmp_path: Path) -> None:
    damaged, other = tmp_path / "damaged.zip", tmp_path / "other.zip"
    body = saved.read_bytes()
    damaged.write_bytes(body[: len(body) // 2] + bytes([body[len(body) // 2] ^ 1]) + body[len(body) // 2 + 1 :])
    with zipfile.ZipFile(other, "w") as archive:
        archive.writestr("holiday.txt", "Not a backup")
    newer = changed(saved, tmp_path / "newer.zip", schema_revision="9999_newer", panestria_version="99.1")
    for options, code, text in (
        ([damaged], "backup_damaged", "Copy it once more"),
        ([other], "backup_damaged", "another backup"),
        ([tmp_path / "nothing.zip"], "backup_file_unavailable", "ls -l"),
        ([newer], "backup_schema_newer_than_package", "Install that version"),
        ([saved, "--project", uuid4()], "project_already_chosen", "without `--project`"),
    ):
        refused = stopped(run(command, "-", "--restore", *options))
        assert refused["code"] == code and text in refused["advice"], refused
        assert not home.exists()
    assert "99.1" in stopped(run(command, "-", "--restore", newer))["found"]
    assert not exists("volume", database.name(home)) and not exists("container", database.name(home))


def test_an_installation_with_data_stays_as_it_is(home: Path, command: list[str], saved: Path) -> None:
    port = free_port()
    assert run(command, "-", "--port", port).returncode == 0
    address = (home / "database.url").read_text().strip()
    query(address, "CREATE TABLE kept AS SELECT 1 AS one")
    before, databases = contents(home), query(address, "SELECT oid, datname FROM pg_database ORDER BY 1")

    def refused() -> None:
        assert stopped(run(command, "-", "--restore", saved))["code"] == "installation_has_data"
        assert contents(home) == before

    refused()
    with socket.socket() as used:  # Another port would not help.
        used.bind(("127.0.0.1", 0))
        used.listen()
        assert stopped(run(command, "-", "--restore", saved, "--port", used.getsockname()[1]))["code"] == (
            "installation_has_data"
        )
    # The database alone is enough, also if it cannot be asked.
    (home / "local/local.json").unlink()
    del before[home / "local/local.json"]
    refused()
    docker("stop", database.name(home))
    refused()
    (home / "database.url").unlink()
    del before[home / "database.url"]
    refused()
    write_private(home / "database.url", address.encode())
    docker("start", database.name(home))
    with open_folder() as folder:
        database.provide(folder)  # It waits until the database answers.
    assert query(address, "SELECT one FROM kept") == [(1,)]
    assert query(address, "SELECT oid, datname FROM pg_database ORDER BY 1") == databases


def test_other_commands_after_an_interrupted_restore(
    home: Path, command: list[str], saved: Path, tmp_path: Path
) -> None:
    port, place = free_port(), "panestria.ops.restore:_write_private"
    for _ in range(2):
        assert run(command, place, "--restore", saved, "--port", port).returncode == -signal.SIGKILL
    assert (home / "local/local.json").exists()

    # Neither a setup without the backup nor another backup may take its place.
    refused = stopped(run(command, "-"))
    assert refused["code"] == "restore_not_finished" and f"--restore '{saved}'" in refused["advice"]
    other = changed(saved, tmp_path / "other.zip", created_at="yesterday")
    assert stopped(run(command, "-", "--restore", other, "--port", port)) == refused
    assert query((home / "database.url").read_text().strip(), "SELECT to_regclass('panestria.memory_item')") != []
    assert run(command, "-", "--restore", saved, "--port", port).returncode == 0
    assert memories(home) == [(MEMORY,)]

    # The other way out that the advice names.
    assert uninstall("--delete-data").exit_code == 0
    assert run(command, "panestria.ops.database:_create", "--restore", saved).returncode == -signal.SIGKILL
    assert stopped(run(command, "-"))["code"] == "restore_not_finished"  # The database had no address until now.
    assert uninstall("--delete-data").exit_code == 0 and not home.exists()
    assert run(command, "-", "--port", port).returncode == 0 and memories(home) == []


def test_uninstall_leaves_no_copy_of_the_token(home: Path, command: list[str], saved: Path) -> None:
    """The restore writes a file under a hidden name first. A kill right then leaves both names."""
    assert run(command, "os:link", "--restore", saved).returncode == -signal.SIGKILL
    assert {path.name for path in (home / "local").iterdir()} == {"local-token", ".local-token.panestria-restoring"}
    result = uninstall("--delete-data")
    assert result.exit_code == 0 and not home.exists(), result.stderr


def test_an_interruption_before_the_settings_leaves_the_choice(
    home: Path, command: list[str], saved: Path, tmp_path: Path
) -> None:
    place, port = "panestria.ops.database:provide", free_port()
    assert run(command, place, "--restore", saved, "--port", port).returncode == -signal.SIGKILL
    other = changed(saved, tmp_path / "other.zip", created_at="yesterday")
    done = run(command, "-", "--restore", other, "--port", port)
    assert done.returncode == 0 and json.loads(done.stdout)["restored"]["created_at"] == "yesterday", done.stderr


def test_a_plain_setup_ends_what_a_restore_has_begun(home: Path, command: list[str], saved: Path) -> None:
    """The backup is back, and only the rest is missing. It does not need the file any more."""
    port = free_port()
    killed = run(command, "panestria.cli.setup_restore:bring_back", "--restore", saved, "--port", port)
    assert killed.returncode == -signal.SIGKILL
    saved.unlink()
    done = run(command, "-")
    assert done.returncode == 0 and json.loads(done.stdout)["dashboard"].endswith(f":{port}"), done.stderr
    assert memories(home) == [(MEMORY,)] and Folder(home).restoring is None


def test_the_database_of_the_owner(home: Path, command: list[str], saved: Path, old: Installation) -> None:
    home.mkdir()
    server, name = old.dsn.rsplit("/", 1)
    port = ("--port", free_port())
    write_private(home / "database.url", b"postgresql://panestria:placeholder@127.0.0.1:1/new")
    before = contents(home)
    refused = stopped(run(command, "-", "--restore", saved, *port))
    assert refused["code"] == "database_unavailable" and "Start it" in refused["advice"]
    assert Folder(home).restoring is None

    write_private(home / "database.url", old.dsn.encode())
    # Nothing has been made for an interrupted restore, but the way out that the advice names is open too.
    killed = run(command, "panestria.ops.postgres_client:load", "--restore", saved, *port)
    assert killed.returncode == -signal.SIGKILL and stopped(run(command, "-"))["code"] == "restore_not_finished"
    copies = [found for found in old.databases() if found.startswith(name[:30]) and "_restore_" in found]
    assert query(f"{server}/{copies[0]}", "SELECT body FROM panestria.memory_revision") == [(MEMORY,)]
    write_private(home / "database.url", b"postgresql://panestria:placeholder@127.0.0.1:1/new")
    refused = uninstall("--delete-data")
    assert refused.exit_code == 2 and "does not answer" in refused.stderr and Folder(home).restoring is not None
    write_private(home / "database.url", old.dsn.encode())
    result = uninstall("--delete-data")
    assert result.exit_code == 0 and f"database  {copies[0]}" in result.stderr and len(copies) == 1, result.stderr
    assert copies[0] not in old.databases() and Folder(home).restoring is None

    assert name not in old.databases()  # The restore makes it.
    done = run(command, "-", "--restore", saved, *port)
    assert done.returncode == 0, done.stderr
    assert memories(home) == [(MEMORY,)] and not exists("container", database.name(home))

    # Its data stays after an uninstall, so it is in the way of the next restore.
    assert uninstall("--delete-data").exit_code == 0 and set(before) <= set(contents(home))
    refused = stopped(run(command, "-", "--restore", saved, *port))
    assert refused["code"] == "restore_database_not_empty" and "an empty database" in refused["advice"]
    assert query(server + "/" + name, "SELECT body FROM panestria.memory_revision") == [(MEMORY,)]
    assert not (home / "local").exists()


def with_build(old: Installation, file: Path) -> Path:
    root, checks = old.home / "build", [{"ref": "required", "script": "check.py", "sha256": "cd" * 32}]
    (root / "reports").mkdir(parents=True, mode=0o700)
    (root / "reports/one.json").write_text("{}")
    ids = {key: json.loads(old.settings.read_text())[key] for key in ("owner_id", "project_id")}
    # In a folder that only root may enter.
    others = dict.fromkeys(("certificates", "native_binary", "native_config", "skills_archive"), "/root/nowhere")
    build = {"schema_version": 1, "certificate_sha256": "ab" * 32, "checks": checks, "root": str(root), **ids, **others}
    write_private(old.home / "build.json", json.dumps(build).encode())
    old.backup(file, "--build-config", old.home / "build.json")
    return file


# Where a restore with files of Build can be killed, and what it leaves outside of ``local``.
LEFT = {
    "panestria.ops.restore:make_private_folders": set(),
    "panestria.ops.restore:_Files._unpack": {".build.restoring"},
    "os:rename": {"build"},
    "os:link": {"build", ".build.json.panestria-restoring", "build.json"},
    "panestria.ops.restore:_write_private": {"build", "build.json"},
}


@pytest.mark.parametrize("place", LEFT)
def test_uninstall_finds_everything_that_a_killed_restore_leaves(
    home: Path, command: list[str], old: Installation, tmp_path: Path, place: str
) -> None:
    file, port = with_build(old, tmp_path / "with-build.zip"), ("--port", free_port())
    killed = run(command, place, "--restore", file, *port)
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    there = {path.name for path in home.iterdir()} - {"local", "database.url", RECORD, LOCK}
    assert there == LEFT[place]
    result = uninstall("--delete-data")
    assert result.exit_code == 0, result.stderr
    assert "first make a backup" not in result.stderr  # The database is still empty.
    # Everything is named. What has its final name can have work of the owner in it, so it stays.
    for name in there:
        assert f"{home}/{name}" in result.stderr.split("The program stays")[0]
    stays = {name for name in there if not name.startswith(".")}
    assert stays == ({path.name for path in home.iterdir()} if home.exists() else set())
    assert ("The files of Build and research stay" in result.stderr) == bool(stays)


def with_research(old: Installation, file: Path) -> Path:
    root = old.home / "research"
    (root / "reports").mkdir(parents=True, mode=0o700)
    (root / "reports/one.json").write_text("{}")
    ids = {key: json.loads(old.settings.read_text())[key] for key in ("owner_id", "project_id")}
    paths = {"root": str(root), "model_cache": str(old.home), "runtime_directory": str(old.home)}
    write_private(old.home / "research.json", json.dumps({"schema_version": 1, **ids, **paths}).encode())
    old.backup(file, "--research-config", old.home / "research.json")
    return file


@pytest.mark.parametrize(
    ("name", "place"),
    [("build", "after the restore"), ("research", "after the restore"), ("build", "during the restore")],
)
def test_the_work_of_the_owner_stays_after_an_interrupted_setup(
    home: Path, command: list[str], old: Installation, tmp_path: Path, name: str, place: str
) -> None:
    """The backup is back, but setup has not come to its end. The owner goes on without it."""
    file = (with_build if name == "build" else with_research)(old, tmp_path / "backup.zip")
    port, config, root = ("--port", free_port()), home / f"{name}.json", home / name

    def other(*words: object) -> None:
        os.environ.pop(installation.DATABASE_URL, None)
        done = subprocess.run([*command, "-", *map(str, words)], capture_output=True, text=True, timeout=200)
        assert done.returncode == 0, done.stderr

    if place == "after the restore":
        killed = run(command, "panestria.cli.setup_restore:bring_back", "--restore", file, *port)
        other("model", "pull", "--yes")
    else:
        killed = run(command, "os:rename", "--restore", file, *port)
        other("restore", file, f"--{name}-config", config, f"--{name}-root", root)
    assert killed.returncode == -signal.SIGKILL
    (root / "reports/new-work.json").write_text("new work")
    refused = uninstall("--delete-data", answer="no")
    assert refused.exit_code == 2 and memories(home) == [(MEMORY,)]
    result = uninstall("--delete-data")
    assert (root / "reports/new-work.json").read_text() == "new work" and (root / "reports/one.json").exists()
    removed, stays = result.stderr.split("The files of Build and research stay: ")
    assert result.exit_code == 0 and f"{root}" not in removed and stays.startswith(f"{root}, {config}.")
    assert "but not the files of Build and research" in result.stdout
    assert {path.name for path in home.iterdir()} == {name, config.name}


def test_a_later_folder_of_the_owner_stays(home: Path, command: list[str], old: Installation, tmp_path: Path) -> None:
    """A restore into a database of the owner was killed before it had made anything, and then given up."""
    file, port = with_build(old, tmp_path / "with-build.zip"), ("--port", free_port())
    with disposable_database(old.dsn, label="mine") as mine:
        address = mine.dsn
    home.mkdir(mode=0o700)
    write_private(home / "database.url", address.encode())
    killed = run(command, "panestria.ops.restore:_left", "--restore", file, *port)
    assert killed.returncode == -signal.SIGKILL and not (home / "build").exists()
    assert "nothing to remove" in uninstall("--delete-data").stderr
    (home / "database.url").unlink()
    assert run(command, "-", *port).returncode == 0
    (home / "build").mkdir()
    (home / "build/mine").write_text("by hand")
    result = uninstall("--delete-data")
    assert result.exit_code == 0 and (home / "build/mine").read_text() == "by hand"


def test_only_what_a_restore_has_marked_is_deleted(home: Path) -> None:
    """Also what `panestria restore` has left, which notes nothing."""
    home.mkdir(mode=0o700)
    for name in (".build.restoring", ".mine.restoring", ".empty.restoring"):
        (home / name).mkdir()
    for name in (".build.restoring/file", ".build.restoring/.pending-restore", ".mine.restoring/file"):
        (home / name).write_text("text")
    (home / ".build.json.panestria-restoring").write_text("{}")
    # If the owner says no, nothing is noted either: later, something else can have such a name.
    refused = uninstall("--delete-data", answer="no")
    assert refused.exit_code == 2 and (home / ".build.restoring/file").exists() and not (home / RECORD).exists()
    (home / ".build.restoring").chmod(0)  # Then nobody can see the mark, and files of a backup would stay unnoticed.
    refused = uninstall("--delete-data")
    assert refused.exit_code == 2 and f"chmod u+rwx {home}/.build.restoring" in refused.stderr
    for name in (".build.restoring", ".mine.restoring"):  # Now it can be seen whether they are of a restore.
        (home / name).chmod(0o500)
    with pytest.MonkeyPatch.context() as patch:  # As if they belonged to somebody else.
        patch.setattr(os, "geteuid", lambda: 4321)
        refused = uninstall("--delete-data")
    assert f"sudo chown -R 4321 {home}/.build.restoring" in refused.stderr and ".mine" not in refused.stderr
    with restore._only_restore_in({home}):
        assert "Another restore" in uninstall("--delete-data").stderr and (home / ".build.restoring/file").exists()
    result = uninstall("--delete-data")
    assert f"{home}/.build.restoring, with everything in it" in result.stderr and ".mine" not in result.stderr
    assert result.exit_code == 0 and {path.name for path in home.iterdir()} == {".mine.restoring"}
    (home / ".mine.restoring").chmod(0o700)  # So that pytest can delete it.


def test_what_cannot_be_deleted_stops_the_uninstall_in_time(home: Path, command: list[str]) -> None:
    assert run(command, "-", "--port", free_port()).returncode == 0
    (home / "local").chmod(0o500)
    refused = uninstall("--delete-data")
    assert refused.exit_code == 2 and f"what is in {home}/local, so nothing was removed" in refused.stderr
    assert exists("volume", database.name(home)) and exists("container", database.name(home))
    (home / "local").chmod(0o700)
    # A hidden folder with one of another user in it: here it only looks like that.
    (home / ".build.restoring").mkdir()
    (home / ".build.restoring/.pending-restore").touch()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(restore, "_remove", _refuse)
        assert uninstall("--delete-data").exit_code == 2
    assert exists("volume", database.name(home)) and exists("container", database.name(home))
    assert uninstall("--delete-data").exit_code == 0 and not home.exists()


def test_the_unfinished_database_of_another_installation_stays(
    home: Path, command: list[str], saved: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    killed = run(command, "panestria.ops.postgres_client:load", "--restore", saved, "--port", free_port())
    assert killed.returncode == -signal.SIGKILL
    address, names = (home / "database.url").read_text().strip(), "SELECT datname FROM pg_database ORDER BY 1"
    before = query(address, names)
    assert any("_restore_" in str(name) for (name,) in before)
    first = home.with_name("a")
    first.mkdir(mode=0o700)
    write_private(first / "database.url", address.encode())
    with monkeypatch.context() as patch:
        patch.setenv("PANESTRIA_HOME", str(first))
        result = uninstall("--delete-data")
        assert result.exit_code == 0 and "_restore_" not in result.stderr and str(home) in result.stderr
    assert query(address, names) == before


def test_a_refused_restore_claims_nothing(home: Path, command: list[str], old: Installation, tmp_path: Path) -> None:
    """What the owner puts at these places afterwards is theirs."""
    file, port = with_build(old, tmp_path / "with-build.zip"), ("--port", free_port())
    (home / "local").mkdir(parents=True, mode=0o700)
    (home / "local/local-token").write_text("something else")
    assert stopped(run(command, "-", "--restore", file, *port))["code"] == "restore_file_exists"
    assert not (home / "build").exists()
    (home / "build").mkdir()
    (home / "build/mine").write_text("of the owner")
    assert uninstall("--delete-data").exit_code == 0 and (home / "build/mine").exists()


def test_files_of_build_and_of_the_owner(home: Path, command: list[str], old: Installation, tmp_path: Path) -> None:
    file = with_build(old, tmp_path / "with-build.zip")
    (home / "build").mkdir(parents=True)
    (home / "build/mine").write_text("of the owner")
    port = ("--port", free_port())
    refused = stopped(run(command, "-", "--restore", file, *port))
    assert refused["code"] == "restore_folder_not_empty"
    # It has looked before it made or downloaded anything.
    assert {path.name for path in home.iterdir()} == {"build", LOCK} and not exists("volume", database.name(home))
    moved = refused["advice"].split("`")[1]
    assert moved == f"mv '{home}/build' '{home}/build.old'"
    subprocess.run(moved, shell=True, check=True)
    done = run(command, "-", "--restore", file, *port)
    assert done.returncode == 0 and f"Its files of build go to {home}/build" in done.stderr, done.stderr
    assert json.loads((home / "build.json").read_text())["root"] == str(home / "build")
    assert (home / "build/reports/one.json").read_text() == "{}"
    assert (home / "build.old/mine").read_text() == "of the owner"
    # What is not in a backup is named once, and the model is not a part of that: setup has brought it.
    notices = json.loads(done.stdout)["restored"]["notices"]
    assert sum("/nowhere" in notice for notice in notices) == 1  # Four settings name it.
    assert not any("local model" in notice for notice in notices)


def test_an_older_backup(home: Path, r1_database: str, tmp_path: Path) -> None:
    (tmp_path / "older").mkdir()
    file = tmp_path / "older.zip"
    with disposable_database(r1_database, previous_head(), label="older") as older:
        created = seed_representative_rows(older, workflow=False)
        old = new_installation(older.dsn, tmp_path / "older", created["owner"], created["project"])
        choose_graphics_card(old.settings, True)
        old.backup(file)
    with pytest.MonkeyPatch.context() as patch, open_folder() as folder:
        address = database.provide(folder)
        patch.setenv(installation.DATABASE_URL, address)
        setup_restore.bring_back(folder, setup_restore.read(file), address, home / "models", 9123)
    assert setup.db._state(address) == (current_head(), current_head())
    settings = json.loads((home / "local/local.json").read_text())
    assert settings["bind_port"] == 9123
    assert settings["graphics_card"] is None  # It can be another computer, so setup asks again.


def test_the_model_that_the_owner_keeps_elsewhere(
    home: Path, saved: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    monkeypatch.setattr(model_files, "MANIFEST", setup_support.small_manifest())
    monkeypatch.setattr(model_files, "_ollama_folders", lambda: [])
    elsewhere, inside = tmp_path / "large-disk", tmp_path / "old/home/data/models"
    backup = setup_restore.read(saved)
    for place in (elsewhere, inside):
        setup_support.put_small_model(place)
        manifest = place / model_files.MODEL_MANIFEST
        manifest.parent.mkdir(parents=True)
        manifest.write_bytes(model_files.MANIFEST)
    with open_folder() as folder:

        def chosen(place: Path) -> Path:
            settings = backup.settings.model_copy(update={"model_cache": place})
            return setup_restore.models_folder(folder, setup_restore.Saved(**{**vars(backup), "settings": settings}))

        assert chosen(elsewhere) == elsewhere
        assert chosen(inside) == chosen(tmp_path / "gone") == home / "models"
        (link := tmp_path / "link").symlink_to(elsewhere)
        assert chosen(link) == home / "models"  # Ask refuses a link.
        next((elsewhere / "blobs").iterdir()).unlink()
        assert chosen(elsewhere) == home / "models"


def test_a_model_folder_that_nobody_may_enter(
    home: Path, command: list[str], old: Installation, tmp_path: Path
) -> None:
    """The old one was in the home folder of a user who is somebody else on this computer."""
    closed, file, port = tmp_path / "closed", tmp_path / "closed.zip", ("--port", free_port())
    setup_support.put_small_model(closed / "models")
    (closed / "models/manifests").mkdir()
    old.settings.write_text(json.dumps({**json.loads(old.settings.read_text()), "model_cache": f"{closed}/models"}))
    old.backup(file)
    closed.chmod(0)
    try:
        # Now the settings are there, and name this folder.
        assert run(command, "panestria.ops.restore:restore", "--restore", file, *port).returncode == -signal.SIGKILL
        checks = {check.name: check for check in doctor.examine([("files", doctor._files)])}
        assert f"may not look into {closed}" in checks["files"].found and "model_cache" in checks["files"].advice
        # A setup without the backup cannot adapt them.
        refused = stopped(run(command, "-"))
        assert refused["code"] == "restore_not_finished" and f"--restore {file}`" in refused["advice"]
        assert uninstall("--delete-data").exit_code == 0 and not home.exists()
        done = run(command, "-", "--restore", file, *port)
        assert done.returncode == 0, done.stderr
        assert load_local_settings(home / "local/local.json")[0].model_cache == home / "models"
    finally:
        closed.chmod(0o700)


def test_only_the_backup_itself_counts_as_restored(
    home: Path, command: list[str], old: Installation, tmp_path: Path
) -> None:
    """The settings are back, and the database is still empty. Now the owner tries other commands."""

    def other(*words: object) -> subprocess.CompletedProcess[str]:
        os.environ.pop(installation.DATABASE_URL, None)
        return subprocess.run([*command, "-", *map(str, words)], capture_output=True, text=True, timeout=200)

    def interrupted() -> None:
        for _ in range(2):
            killed = run(command, "panestria.ops.restore:_write_private", "--restore", saved, *port)
            assert killed.returncode == -signal.SIGKILL, killed.stderr

    def refused() -> None:
        found = stopped(run(command, "-", "--restore", saved, *port))
        assert found["code"] == "restore_database_not_empty" and "`panestria backup`" in found["advice"]
        assert "`panestria uninstall --delete-data`" in found["advice"]
        assert stopped(run(command, "-"))["code"] == "restore_not_finished"

    # The names that setup gives, so that `local init` accepts the settings.
    before, local, saved = json.loads(old.settings.read_text()), old.settings.parent, tmp_path / "usual.zip"
    Path(before["token_file"]).rename(local / "local.token")
    usual = {"token_file": str(local / "local.token"), "model_cache": str(local.parent / "models")}
    old.settings.write_text(json.dumps(before | usual))
    old.backup(saved)
    port = ("--port", free_port())
    interrupted()
    assert other("model", "pull", "--yes").returncode == 0 and other("db", "upgrade").returncode == 0
    options = ("--directory", home / "local", "--model-cache", home / "models", "--port", before["bind_port"])
    initialized = other("local", "init", "--offline-ask", *options)
    assert initialized.returncode == 0, initialized.stderr
    refused()
    assert memories(home) == [] and Folder(home).restoring is not None

    # The way that the advice shows leads out.
    assert other("backup").returncode == 0 and uninstall("--delete-data").exit_code == 0
    newer = changed(saved, tmp_path / "newer.zip", created_at="2027-01-01T00:00:00+00:00")
    interrupted()
    done = other("restore", newer)
    assert done.returncode == 0, done.stderr
    refused()
    assert uninstall("--delete-data").exit_code == 0
    assert run(command, "-", "--restore", saved, *port).returncode == 0 and memories(home) == [(MEMORY,)]


def test_the_proof_has_to_be_there_at_the_end(home: Path, saved: Path, r1_database: str) -> None:
    home.mkdir()
    backup = setup_restore.read(saved)
    with open_folder() as folder:
        setup_restore.require_finished(folder, "postgresql://a:b@127.0.0.1:1/x")  # No backup is waiting.
        setup_restore.note(folder, backup)
        assert folder.restoring is not None
        folder.restoring = folder.restoring.model_copy(update={"adapted": True})
        setup_restore.require_finished(folder)
        with pytest.raises(SetupStopped, match="database_unavailable"):
            setup_restore.require_finished(folder, "postgresql://a:b@127.0.0.1:1/x")
        with pytest.raises(SetupStopped, match="restore_not_finished"):
            setup_restore.require_finished(folder, r1_database)


def test_what_the_owner_has_to_know_is_not_lost(home: Path, command: list[str], saved: Path) -> None:
    port = ("--port", free_port())
    for place in ("panestria.cli.setup_restore:_restore", "panestria.cli.setup_restore:bring_back"):
        assert run(command, place, "--restore", saved, *port).returncode == -signal.SIGKILL
    assert "An earlier run" in Folder(home).restoring.notices[0]  # type: ignore[union-attr]
    assert uninstall("--delete-data").exit_code == 0
    killed = run(command, "panestria.cli.setup_restore:write_private", "--restore", saved, *port)
    assert killed.returncode == -signal.SIGKILL
    done = run(command, "-", "--restore", saved)
    assert "Pair your browsers and phones again." in json.loads(done.stdout)["restored"]["notices"]


def test_an_older_file_of_the_owner_is_not_replaced(home: Path, command: list[str], saved: Path) -> None:
    port, local = ("--port", free_port()), home / "local"
    local.mkdir(parents=True, mode=0o700)
    write_private(local / "local-token", b"first")
    write_private(local / "local-token.old", b"older")
    refused = stopped(run(command, "-", "--restore", saved, *port))
    assert refused["code"] == "restore_file_exists"
    subprocess.run(refused["advice"].split("`")[1], shell=True, check=True)
    assert run(command, "-", "--restore", saved, *port).returncode == 0
    assert [(local / f"local-token.old{n}").read_bytes() for n in ("", 2)] == [b"older", b"first"]


def test_the_advice_never_leaves_the_backup_out(home: Path, command: list[str], saved: Path) -> None:
    home.mkdir()
    for address, code in ((b" ", "computer_not_ready"), (b"postgresql://u:short@127.0.0.1:5432/x", "invalid_")):
        write_private(home / "database.url", address)
        refused = stopped(run(command, "-", "--restore", saved, "--port", free_port()))
        assert refused["code"].startswith(code) and "then run the same command again" in refused["advice"]
        assert "then `panestria setup`" not in refused["advice"] and "run `panestria setup`" not in refused["advice"]


@pytest.mark.parametrize("name", ["two\nlines.zip", "caf\udce9.zip", "a\u2028b.zip"])
def test_a_name_that_cannot_be_noted(tmp_path: Path, name: str) -> None:
    with pytest.raises(SetupStopped, match="backup_file_name_invalid") as refused:
        setup_restore.read(tmp_path / name)
    assert len(refused.value.found.splitlines()) == 1 and refused.value.found.isascii()


def test_the_port_of_the_backup_is_taken(saved: Path, monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    backup = setup_restore.read(saved)
    monkeypatch.setattr(setup_restore.doctor.socket.socket, "bind", _refuse)
    check = setup_restore.port_check(backup, None)
    assert check.status == "PROBLEM" and f"--port {backup.settings.bind_port + 1}" in check.advice
    assert "Port 9000" in setup_restore.port_check(backup, 9000).found
    (home / "local").mkdir(parents=True)
    write_private(
        home / "local/local.json", backup.settings.model_copy(update={"bind_port": 9001}).model_dump_json().encode()
    )
    assert "Port 9001" in setup_restore.port_check(backup, None).found


def _refuse(*_: object) -> None:
    raise OSError


def test_a_missing_server_is_not_a_missing_database(home: Path, saved: Path, r1_database: str) -> None:
    home.mkdir()
    backup = setup_restore.read(saved)
    with open_folder() as folder:
        missing = r1_database.rsplit("/", 1)[0] + "/not_there"
        setup_restore.require_new(folder, backup, missing, own_database=False)
        with pytest.raises(SetupStopped, match="database_unavailable"):
            setup_restore.require_new(folder, backup, "postgresql://a:b@127.0.0.1:1/x", own_database=False)
        refused = "postgresql://nobody:wrong-password@" + r1_database.split("@")[1]
        for noted in (False, True):  # It runs, so "start it" would not help.
            if noted:
                setup_restore.note(folder, backup)
            with pytest.raises(SetupStopped, match="database_access_refused") as stop:
                setup_restore.require_new(folder, backup, refused, own_database=False)
            assert "password" in stop.value.advice and "Start it" not in stop.value.advice
        with pytest.raises(SetupStopped, match="database_access_refused"):
            setup_restore.unfinished_databases(folder, refused)
