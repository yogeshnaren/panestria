"""`panestria setup --restore` with the real Docker: one file and one command on a new computer."""

from __future__ import annotations

import json
import os
import shutil
import signal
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
from panestria.config_local import load_local_settings
from panestria.contracts.memory import MemorySubmission
from panestria.fsutil import write_private
from panestria.kernel.local_setup import LocalSetupIntent, LocalSetupService
from panestria.kernel.uow import UnitOfWork
from panestria.memory.service import MemoryService
from panestria.ops import database, model_files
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
    assert killed.returncode == -signal.SIGKILL and stopped(run(command, "-"))["code"] == "database_unavailable"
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
    others = dict.fromkeys(("certificates", "native_binary", "native_config", "skills_archive"), "/nowhere")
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
    assert result.exit_code == 0 and not home.exists(), result.stderr
    assert f"comes from the backup {file}" in result.stderr
    for name in there:
        assert f"{home}/{name}" in result.stderr.split("The program stays")[0]


def test_files_of_build_belong_to_the_owner_when_setup_is_ready(
    home: Path, command: list[str], old: Installation, tmp_path: Path
) -> None:
    file, port = with_build(old, tmp_path / "with-build.zip"), ("--port", free_port())
    for place in ("panestria.ops.restore:make_private_folders", "os:rename", "panestria.cli.setup_restore:bring_back"):
        assert run(command, place, "--restore", file, *port).returncode == -signal.SIGKILL
    assert run(command, "-").returncode == 0  # It ends what the restore has begun.
    (home / "build/reports/two.json").write_text("made later")
    result = uninstall("--delete-data")
    assert result.exit_code == 0 and f"{home}/build" not in result.stderr
    assert {path.name for path in (home / "build/reports").iterdir()} == {"one.json", "two.json"}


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
    moved = refused["advice"].split("`")[1]
    assert moved == f"mv {home}/build {home}/build.old"
    subprocess.run(moved.split(), check=True)
    done = run(command, "-", "--restore", file, *port)
    assert done.returncode == 0 and f"Its files of build go to {home}/build" in done.stderr, done.stderr
    assert json.loads((home / "build.json").read_text())["root"] == str(home / "build")
    assert (home / "build/reports/one.json").read_text() == "{}"
    assert (home / "build.old/mine").read_text() == "of the owner"
    # What is not in a backup is named once, and the model is not a part of that: setup has brought it.
    notices = json.loads(done.stdout)["restored"]["notices"]
    assert any("/nowhere" in notice for notice in notices) and not any("local model" in notice for notice in notices)


def test_an_older_backup(home: Path, r1_database: str, tmp_path: Path) -> None:
    (tmp_path / "older").mkdir()
    file = tmp_path / "older.zip"
    with disposable_database(r1_database, previous_head(), label="older") as older:
        created = seed_representative_rows(older, workflow=False)
        new_installation(older.dsn, tmp_path / "older", created["owner"], created["project"]).backup(file)
    with pytest.MonkeyPatch.context() as patch, open_folder() as folder:
        address = database.provide(folder)
        patch.setenv(installation.DATABASE_URL, address)
        setup_restore.bring_back(folder, setup_restore.read(file), address, home / "models", 9123)
    assert setup.db._state(address) == (current_head(), current_head())
    assert json.loads((home / "local/local.json").read_text())["bind_port"] == 9123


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
        next((elsewhere / "blobs").iterdir()).unlink()
        assert chosen(elsewhere) == home / "models"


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
