"""`panestria setup --restore`: a new installation that begins with the data of a backup.

Setup does its usual steps. When its database is there and still empty, panestria.ops.restore puts the backup in its
place, with the settings. This module knows what has to be clear before that: whether the file can be used, and that
nothing is here that belongs to another installation.
"""

from __future__ import annotations

import os
import shlex
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import psycopg
from pydantic import ValidationError

from panestria import installation
from panestria.api.db import DatabaseUnavailable
from panestria.assets import AssetUnavailable, migrations
from panestria.cli import db
from panestria.cli.backup import _upgrade
from panestria.config import ProfileRejected
from panestria.config_local import LocalApplicationRejected, LocalApplicationSettings
from panestria.fsutil import move_away, write_private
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
    # Cc, Zl and Zp are line breaks and the like, and Cs is what is not UTF-8. The name is noted and shown.
    if any(unicodedata.category(character) in ("Cc", "Cs", "Zl", "Zp") for character in str(file)):
        found = f"The name {str(file)!r} has a line break or something else that is not text"
        advice = "Give the file or its folder another name, then run the command with that."
        raise SetupStopped("backup_file_name_invalid", found, advice)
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
            return Saved(file, backup.sha256, backup.size, backup.manifest, settings)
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
        advice = f"Run `{move_away(Path(path))}`, then the same command again."
    elif code == "restore_already_running":
        found, advice = "Another restore uses this database or this folder", f"Wait until it has ended. {AGAIN}"
    elif code == "restore_database_of_another_role":
        other = error.details.get("database") if isinstance(error, BackupRejected) else None
        found = f"The database {other}, which a killed restore has left," if other else "The empty database"
        found, advice = f"{found} belongs to another database user", _another_database()
    elif code == "restore_disk_full":
        found, advice = "There is not enough space for the backup", f"`df -H` shows which disk is full. {AGAIN}"
    return SetupStopped(code, found, advice)


def _other_data(folder: Folder, address: str) -> SetupStopped:
    advice = _another_database()
    if database.belongs_to_setup(folder, address):
        advice = (
            "If you need that data, first run `panestria backup`. Then run `panestria uninstall --delete-data`, and"
            " then the same command again."
        )
    found = "The database has other data, and a restore never replaces it"
    return SetupStopped("restore_database_not_empty", found, advice)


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


def note(folder: Folder, saved: Saved) -> None:
    """From now on, only this backup may fill the database."""
    if not _is_noted(folder, saved):
        folder.restoring = Restoring(file=str(saved.file), sha256=saved.sha256)


def require_new(folder: Folder, saved: Saved, address: str | None, own_database: bool) -> None:
    """Nothing is here yet, or only what an interrupted restore of the same file has left."""
    is_noted = _is_noted(folder, saved)
    if not is_noted and os.path.lexists(installation.settings_file()):
        if folder.restoring is not None:
            raise _not_finished(folder.restoring)
        raise _has_data(folder)
    holds = None if address is None else _holds_data(address)
    if own_database:
        # Without an answer, nobody knows what is in it.
        if is_noted and address is not None and holds is None:
            return  # ``bring_back`` asks it again, when it runs.
        if not is_noted and holds is not False and database.volume(folder.path) is not None:
            if not folder.database_unfinished:
                raise _has_data(folder)
    elif address is not None and holds is None:
        _require_server(address)
    if address is not None:
        if is_noted and _is_in(address, saved):
            return
        if holds:
            raise _other_data(folder, address)
    try:
        restore.require_free(saved.file, **_places(folder, saved))
    except BackupRejected as error:
        raise _refused(error, saved.file) from None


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
        raise _no_connection(address) from None


def _no_connection(address: str, more: str = "") -> SetupStopped:
    file = installation.database_file()
    if psycopg.pq.PGconn.ping(address.encode()) == psycopg.pq.Ping.OK:  # It does not look at the user.
        found = f"The database server that {file} names runs, but it refuses the connection{more}"
        advice = "Correct the user or the password there, then run the same command again."
        return SetupStopped("database_access_refused", found, advice)
    found = f"The database that {file} names does not answer{more}"
    advice = f"Start it, then run the same command again. If it is gone, first run `{move_away(file)}`."
    return SetupStopped("database_unavailable", found, advice)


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


def require_finished(folder: Folder, address: str | None = None) -> None:
    """A setup without --restore can do the rest, but not fill the database for which a backup is waiting.

    ``address``: the database runs now, so it can prove that it is the one of the backup.
    """
    restoring = folder.restoring
    if restoring is None:
        return
    if not restoring.adapted or (address is not None and _restored_from(address) != restoring.sha256):
        raise _not_finished(restoring)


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


def is_still_empty(folder: Folder, address: str | None) -> bool:
    """An interrupted restore has not filled the database yet, so nobody needs a backup of it."""
    return folder.restoring is not None and address is not None and _holds_data(address) is False


def unfinished_databases(folder: Folder, address: str, *, remove: bool = False) -> list[tuple[str, bool]]:
    """What interrupted restores have left on the server of the owner, and whether they may delete it.

    In setup's own database, all of that goes with the volume.
    """
    try:
        return restore.unfinished(address, remove=remove)
    except BackupRejected as error:
        if error.code != "database_unavailable":
            raise _refused(error, installation.database_file()) from None
        if folder.restoring is None and not remove:
            return []  # Nothing says that there is one, and the server can be gone for good.
        raise _no_connection(address, ", and an interrupted restore can have left a copy of your data there") from None


def models_folder(folder: Folder, saved: Saved) -> Path:
    """The one of the settings, if it is outside of the old installation and has the model. Otherwise setup's own."""
    named = saved.settings.model_cache
    # In the home folder of another user, ``Path.is_symlink`` would raise PermissionError.
    is_outside = not named.is_relative_to(saved.manifest.installation) and not os.path.islink(named)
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


def _restored_from(address: str) -> str | None:
    try:
        return restore.restored_from(address)
    except BackupRejected:
        raise _no_connection(address) from None


def _is_in(address: str, saved: Saved) -> bool:
    """Whether the restore was complete. That the owner is known there proves nothing: `local init` does this too."""
    return _restored_from(address) == saved.sha256


def bring_back(folder: Folder, saved: Saved, address: str, models: Path, port: int | None) -> dict[str, Any]:
    """The backup becomes the database and the settings. What the owner has to know about it."""
    noted = Restoring(file=str(saved.file), sha256=saved.sha256)
    if not _is_in(address, saved):
        noted = noted.model_copy(update={"notices": _restore(folder, saved, address)})
        folder.restoring = noted
    elif _is_noted(folder, saved) and folder.restoring is not None and folder.restoring.notices:
        noted = folder.restoring
    else:  # It was killed before it could note them.
        more = f"{_GUIDE}#what-is-different-after-a-restore"
        notices = [f"An earlier run of this command has brought it back. {more} says what is different now."]
        noted = noted.model_copy(update={"notices": notices})
    settings = doctor.own_settings()
    if settings is None:
        raise SetupStopped("invalid_local_configuration", "The settings cannot be used", "Run `panestria doctor`.")
    adapted = settings.model_copy(update={"model_cache": models, "bind_port": port or settings.bind_port})
    if adapted != settings:
        write_private(installation.settings_file(), adapted.model_dump_json(indent=2).encode() + b"\n")
    folder.restoring = noted.model_copy(update={"adapted": True})
    return {"created_at": saved.manifest.created_at, "notices": noted.notices}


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
        if isinstance(error, BackupRejected) and error.code == "restore_database_not_empty":
            raise _other_data(folder, address) from None
        raise _refused(error, saved.file) from None
    # Setup brings the model in a moment.
    return [notice for notice in done["notices"] if not notice.startswith("The local model is not in a backup.")]
