"""`panestria setup --restore`: a new installation that begins with the data of a backup.

Setup does its usual steps. When its database is there and still empty, panestria.ops.restore puts the backup in its
place, with the settings. This module knows what has to be clear before that: whether the file can be used, and that
nothing is here that belongs to another installation.
"""

from __future__ import annotations

import os
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import psycopg
from pydantic import ValidationError

from panestria import installation
from panestria.api.db import DatabaseUnavailable, open_database
from panestria.assets import AssetUnavailable, migrations
from panestria.cli import db
from panestria.cli.backup import _upgrade
from panestria.config import ProfileRejected
from panestria.config_local import LocalApplicationRejected, LocalApplicationSettings
from panestria.fsutil import write_private
from panestria.kernel.errors import KernelDenied
from panestria.ops import database, doctor, model_files, restore
from panestria.ops.backup import LOCAL_SETTINGS
from panestria.ops.backup_file import BackupFile, BackupRejected, Manifest
from panestria.ops.folder import AGAIN, Folder, Restoring, SetupStopped
from panestria.schema_revision import packaged_revisions, schema_position

_GUIDE = "https://github.com/yogeshnaren/panestria/blob/main/docs/user/BACKUP-AND-RESTORE.md"


@dataclass(frozen=True)
class Saved:
    """A complete backup that this version of Panestria can read."""

    file: Path
    sha256: str
    size: int
    manifest: Manifest
    settings: LocalApplicationSettings


def read(file: Path) -> Saved:
    """Look at the whole file, before anything is made or downloaded."""
    file = file.absolute()
    try:
        with BackupFile(file) as backup:
            position = schema_position(packaged_revisions(migrations()), backup.manifest.schema_revision)
            if position == "newer":
                made_by = backup.manifest.panestria_version
                raise SetupStopped(
                    "backup_schema_newer_than_package", f"A newer version of Panestria has made {file}: {made_by}",
                    "Install that version or a later one, then run the same command again.",
                )  # fmt: skip
            settings = LocalApplicationSettings.model_validate_json(backup.content(LOCAL_SETTINGS))
            with file.open("rb") as stream:
                stream.seek(-64, os.SEEK_END)  # BackupFile has compared this with everything before it.
                return Saved(file, stream.read().decode(), backup.size, backup.manifest, settings)
    except ValidationError:
        raise _refused(BackupRejected("backup_damaged"), file) from None
    except (BackupRejected, AssetUnavailable) as error:
        raise _refused(error, file) from None


def _refused(error: Exception, file: Path) -> SetupStopped:
    code = str(getattr(error, "code", error))
    path = error.details.get("path", "") if isinstance(error, BackupRejected) else ""
    found, advice = f"The backup cannot be brought back ({code})", f"{_GUIDE}#if-it-says-no says what to do. {AGAIN}"
    if code == "backup_file_unavailable":
        found, advice = f"There is no file {file}, or you may not read it", f"See `ls -l {shlex.quote(str(file))}`."
    elif code in ("backup_damaged", "backup_dump_unreadable", "restored_database_differs"):
        found = f"{file} is not a complete backup, or it was changed"
        advice = "Copy it once more from the place where you keep it, or use another backup."
    elif code in ("backup_unsafe_name", "backup_unsafe_entry", "backup_too_large"):
        found, advice = f"Panestria has not made {file}", "Do not use it."
    elif code in ("restore_file_exists", "restore_folder_not_empty"):
        found = f"There is something else at {path}, where the backup has to go"
        advice = f"Run `mv {shlex.quote(path)} {shlex.quote(path + '.old')}`, then the same command again."
    elif code == "restore_database_not_empty":
        found, advice = "The database has other data, and a restore never replaces it", _another_database()
    elif code == "restore_already_running":
        found, advice = "Another restore uses this database or this folder", f"Wait until it has ended. {AGAIN}"
    elif code == "restore_database_of_another_role":
        other = error.details.get("database") if isinstance(error, BackupRejected) else None
        found = f"The database {other}, which a killed restore has left," if other else "The empty database"
        found, advice = f"{found} belongs to another database user", _another_database()
    elif code == "restore_disk_full":
        found, advice = "There is not enough space for the backup", f"`df -H` shows which disk is full. {AGAIN}"
    return SetupStopped(code, found, advice)


def _another_database() -> str:
    return (
        f"Write the address of an empty database, or of one that does not exist yet, into"
        f" `{installation.database_file()}`, then run the same command again."
    )


def port_check(saved: Saved, port: int | None) -> doctor.Check:
    # An interrupted run can have written the settings already, with the port that it was given.
    wanted = port or (doctor.own_settings() or saved.settings).bind_port
    check = doctor.port_check(saved.settings.model_copy(update={"bind_port": wanted}))
    if check.status != "PROBLEM":
        return check
    advice = f"Run the command again with `--port {wanted + 1}`. Or: {check.advice}"
    return doctor.Check(check.name, check.status, check.found, advice)


def _is_noted(folder: Folder, saved: Saved) -> bool:
    return folder.restoring is not None and folder.restoring.sha256 == saved.sha256


def require_new(folder: Folder, saved: Saved, address: str | None, own_database: bool) -> None:
    """Nothing is here yet, or only what an interrupted restore of the same file has left."""
    if _is_noted(folder, saved):
        return
    if os.path.lexists(installation.settings_file()):
        if folder.restoring is not None:
            raise _not_finished(folder.restoring)
        raise _has_data(folder)
    if own_database:
        # Without an answer, nobody knows what is in it.
        if database.volume(folder.path) is not None and not folder.database_unfinished:
            if address is None or _holds_data(address) is not False:
                raise _has_data(folder)
        return
    assert address is not None
    holds = _holds_data(address)
    if holds:
        raise _refused(BackupRejected("restore_database_not_empty"), saved.file)
    if holds is None:
        _require_server(address)


def _holds_data(address: str) -> bool | None:
    """None: it does not answer."""
    try:
        return db._holds_data(address)
    except DatabaseUnavailable:
        return None


def _require_server(address: str) -> None:
    """The restore makes a database that is missing. But its server has to answer."""
    try:
        psycopg.connect(urlsplit(address)._replace(path="/postgres").geturl(), connect_timeout=5).close()
    except psycopg.Error:
        found = f"The database that {installation.database_file()} names does not answer"
        raise SetupStopped("database_unavailable", found, "Start it, then run the same command again.") from None


def _has_data(folder: Folder) -> SetupStopped:
    return SetupStopped(
        "installation_has_data", f"There is an installation in {folder.path} already, and a restore never replaces one",
        "Run `panestria setup` to go on with it. If you do not need what is in it, run `panestria uninstall"
        " --delete-data`, then this command again. Or name another folder with `export PANESTRIA_HOME=/a/folder`.",
    )  # fmt: skip


def _not_finished(restoring: Restoring) -> SetupStopped:
    return SetupStopped(
        "restore_not_finished", f"The backup {restoring.file} was not brought back completely",
        f"Run `panestria setup --restore {shlex.quote(restoring.file)}`; it goes on where it stopped. To begin without"
        " this backup, first run `panestria uninstall --delete-data`.",
    )  # fmt: skip


def require_finished(folder: Folder, address: str | None) -> None:
    """For a setup without --restore. It must not fill the database for which a backup is waiting."""
    if folder.restoring is not None and address is not None and _holds_data(address) is False:
        raise _not_finished(folder.restoring)


def finish(folder: Folder) -> None:
    """The backup is back, and the owner works with it. The files of Build and research are theirs from now on."""
    if folder.restoring is not None:
        _leave_to_owner(folder)
        folder.restoring = None


def _leave_to_owner(folder: Folder, *, only_missing: bool = False) -> None:
    for name in ("build", "research"):
        config = folder.path / f"{name}.json"
        for path in (folder.path / name, folder.path / f".{name}.restoring", config, restore._unfinished(config)):
            if not (only_missing and os.path.lexists(path)):
                folder.leave_to_owner(path)


def unfinished_databases(folder: Folder, address: str, *, remove: bool = False) -> list[str]:
    """What an interrupted restore has left on the server of the owner. In setup's own, it goes with the volume."""
    if folder.restoring is None:
        return []
    try:
        return restore.unfinished(address, remove=remove)
    except BackupRejected as error:
        if error.code != "database_unavailable":
            raise _refused(error, Path(folder.restoring.file)) from None
        file = installation.database_file()
        raise SetupStopped(
            error.code, f"An interrupted restore can have left a copy of your data on the server that {file} names, but"
            " that server does not answer", f"Start it. If it is gone, run `mv '{file}' '{file}.old'`. {AGAIN}",
        ) from None  # fmt: skip


def models_folder(folder: Folder, saved: Saved) -> Path:
    """The one of the settings, if it is outside of the old installation and has the model. Otherwise setup's own."""
    named = saved.settings.model_cache
    is_outside = not named.is_relative_to(saved.manifest.installation) and not named.is_symlink()
    if is_outside and model_files.has_manifest(named) and not model_files.missing_parts(named):
        return named
    return folder.path / "models"


def _places(folder: Folder, saved: Saved) -> dict[str, restore.Places]:
    """Always in the folder of the installation. Where they were can mean nothing on this computer."""
    named = {"build": saved.manifest.build_config, "research": saved.manifest.research_config}
    return {
        name: restore.Places(folder.path / f"{name}.json", folder.path / name) if config else restore.Places()
        for name, config in named.items()
    }


def description(folder: Folder, saved: Saved) -> str:
    lines = [
        f"The backup is from {saved.manifest.created_at}. Panestria {saved.manifest.panestria_version} has made it.",
        "Use only a backup that you made yourself: the database runs what is in it.",
    ]
    for name, places in _places(folder, saved).items():
        if places.root is not None:
            lines.append(f"Its files of {name} go to {places.root}, and their settings to {places.config}.")
    return "\n".join(lines)


def _is_in(address: str, saved: Saved) -> bool:
    """Whether the restore was complete. The database gets its name last, and then it knows the owner."""
    query = "SELECT 1 FROM panestria.principal WHERE id = %s"
    try:
        with open_database(address) as connection:
            return connection.execute(query, (saved.settings.owner_id,)).fetchone() is not None
    except (DatabaseUnavailable, psycopg.Error):
        return False


def bring_back(folder: Folder, saved: Saved, address: str, models: Path, port: int | None) -> dict[str, Any]:
    """The backup becomes the database and the settings. What the owner has to know about it."""
    if _is_in(address, saved):  # ``require_new`` was sure that this was not so before the first try.
        more = f"{_GUIDE}#what-is-different-after-a-restore"
        notices = [f"An earlier run of this command has brought it back. {more} says what is different now."]
    else:
        notices = _restore(folder, saved, address)
    settings = doctor.own_settings()
    if settings is None:
        raise SetupStopped("invalid_local_configuration", "The settings cannot be used", "Run `panestria doctor`.")
    adapted = settings.model_copy(update={"model_cache": models, "bind_port": port or settings.bind_port})
    if adapted != settings:
        write_private(installation.settings_file(), adapted.model_dump_json(indent=2).encode() + b"\n")
    return {"created_at": saved.manifest.created_at, "notices": notices}


def _restore(folder: Folder, saved: Saved, address: str) -> list[str]:
    local, old = folder.path / "local", Path(saved.manifest.installation)
    token, runtime = saved.settings.token_file, saved.settings.runtime_directory
    folders, files = [local, local / "runtime"], [local / "local.json", local / "local.token"]
    # The restore puts these at the same place as in the old installation, if they were in it.
    if runtime.is_relative_to(old):
        folders.append(folder.path / runtime.relative_to(old))
    if token.is_relative_to(old):
        files.append(folder.path / token.relative_to(old))
    places = _places(folder, saved)
    files += [place.config for place in places.values() if place.config is not None]
    folders += [folder.path / name for name, place in places.items() if place.config is not None]
    folders += [folder.path / f".{name}.restoring" for name, place in places.items() if place.config is not None]
    # A killed restore can leave a file under another name. One of them is a copy of the token.
    folder.will_make(*dict.fromkeys([*folders, *files, *map(restore._unfinished, files)]))
    try:
        done = restore.restore(saved.file, address, upgrade=_upgrade, **places)
    except (BackupRejected, KernelDenied, AssetUnavailable, ProfileRejected, LocalApplicationRejected) as error:
        # Nothing was made. So whatever is at these places later is not from setup.
        _leave_to_owner(folder, only_missing=True)
        raise _refused(error, saved.file) from None
    # Setup brings the model in a moment.
    return [notice for notice in done["notices"] if not notice.startswith("The local model is not in a backup.")]
