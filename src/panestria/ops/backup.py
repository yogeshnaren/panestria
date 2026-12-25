"""``panestria backup``: everything that cannot be made again, in one private file, while the server runs.

The database is copied first, as one moment. A file of evidence is written before the row that names it and is never
deleted, so every file that the copied rows name is still there when the files are copied afterwards.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from contextlib import closing, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql
from pydantic import ValidationError

from panestria import installation, package_version
from panestria.config_build import BuildSettings
from panestria.config_local import LocalApplicationRejected, LocalApplicationSettings, read_private
from panestria.ops import postgres_client
from panestria.ops.backup_file import CHUNK_BYTES, DUMP, BackupFile, BackupRejected, BackupWriter, Manifest

LOCAL_SETTINGS, LOCAL_TOKEN = "local/local.json", "local/token"
BUILD_SETTINGS, BUILD_ROOT = "build/build.json", "build/root"
# Copies of the project that a Build makes again. The last four are from older versions. See docs/design/124.
_WORKING_FOLDERS = {"bases", "workspaces", "attempts", "plan-attempts", "plan-integration", "plan-inventory"}
_NO_KEY = "The encrypted profile is in the backup, but its key is not. The key stays in the keyring of this computer."


def create(target: Path, database_url: str, settings_file: Path, build_file: Path | None) -> dict[str, Any]:
    """Write ``target`` and read it again completely before it gets its name."""
    target = target.absolute()
    settings_body, settings = _local_settings(settings_file)
    token = _private(settings.token_file, 256)
    build = None if build_file is None else _build_settings(build_file)
    if build is not None and (build[1].owner_id, build[1].project_id) != (settings.owner_id, settings.project_id):
        raise BackupRejected("build_of_another_installation")
    postgres_client.require_image()
    writer = BackupWriter(target)
    try:
        revision, rows = _add_database(writer, database_url, settings)
        writer.add(LOCAL_SETTINGS, [settings_body])
        writer.add(LOCAL_TOKEN, [token])
        if build is not None:
            writer.add(BUILD_SETTINGS, [build[0]])
            _add_build_root(writer, build[1].root)
        writer.close(
            Manifest(
                panestria_version=package_version(),
                schema_revision=revision,
                created_at=datetime.now(UTC).isoformat(timespec="seconds"),
                installation=str(installation.folder().absolute()),
                build_config=None if build_file is None else str(build_file.absolute()),
                rows=rows,
                folders=writer.folders,
                parts=writer.parts,
            )
        )
        summary = verify(writer.path)
        writer.publish()
    except BaseException:
        writer.discard()
        raise
    notices = [_NO_KEY] if rows.get("panestria.profile") else []
    return {**summary, "status": "BACKED_UP", "file": str(target), "notices": notices}


def verify(path: Path) -> dict[str, Any]:
    """Every part is the one of the manifest, and PostgreSQL can read the dump to its end."""
    postgres_client.require_image()
    with BackupFile(path) as backup:
        backup.check_parts()
        postgres_client.require_readable(backup.read(DUMP), backup.parts[DUMP].size)
        manifest = backup.manifest
        return {
            "status": "COMPLETE",
            "file": str(path.absolute()),
            "bytes": backup.size,
            "created_at": manifest.created_at,
            "panestria_version": manifest.panestria_version,
            "schema_revision": manifest.schema_revision,
            "rows": sum(manifest.rows.values()),
            "files": len(manifest.parts) - 1,
            "build": manifest.build_config is not None,
        }


def schema_revision(connection: psycopg.Connection[Any]) -> str:
    try:
        row = connection.execute("SELECT version_num FROM public.alembic_version").fetchone()
    except psycopg.errors.UndefinedTable:
        row = None
    if row is None:
        raise BackupRejected("database_has_no_schema")
    return str(row[0])


def count_rows(connection: psycopg.Connection[Any]) -> dict[str, int]:
    """Of every table that is not PostgreSQL's own, also those of DBOS."""
    tables = connection.execute(
        "SELECT n.nspname,c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace"
        " WHERE c.relkind='r' AND n.nspname !~ '^pg_' AND n.nspname<>'information_schema' ORDER BY 1,2"
    ).fetchall()
    counted = {}
    for schema, table in tables:
        row = connection.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(schema, table))).fetchone()
        assert row is not None
        counted[f"{schema}.{table}"] = int(row[0])
    return counted


def _add_database(
    writer: BackupWriter, database_url: str, settings: LocalApplicationSettings
) -> tuple[str, dict[str, int]]:
    try:
        with psycopg.connect(database_url, connect_timeout=5) as connection:
            connection.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            connection.read_only = True
            revision, rows = schema_revision(connection), count_rows(connection)
            # An address in the environment can belong to another installation than the settings.
            project = (settings.project_id, settings.owner_id)
            if not connection.execute(
                "SELECT 1 FROM panestria.project WHERE id=%s AND owner_id=%s", project
            ).fetchone():
                raise BackupRejected("database_of_another_installation")
            row = connection.execute("SELECT pg_export_snapshot()").fetchone()
            assert row is not None
            server = postgres_client.Server.of(connection)
            with closing(postgres_client.dump(server, connection.info.dbname, str(row[0]))) as dumped:
                writer.add(DUMP, dumped)
            return revision, rows
    except psycopg.Error:
        raise BackupRejected("database_unavailable") from None


def _private(path: Path, limit: int) -> bytes:
    try:
        return read_private(path, limit)
    except LocalApplicationRejected as error:
        raise BackupRejected(error.code) from None


def _local_settings(path: Path) -> tuple[bytes, LocalApplicationSettings]:
    body = _private(path, 8192)
    try:
        return body, LocalApplicationSettings.model_validate_json(body)
    except ValidationError:
        raise BackupRejected("invalid_local_configuration") from None


def _build_settings(path: Path) -> tuple[bytes, BuildSettings]:
    body = _private(path, 16 * 1024)
    try:
        settings = BuildSettings.model_validate_json(body)
    except ValidationError:
        raise BackupRejected("invalid_build_configuration") from None
    if not settings.root.is_absolute() or settings.root.is_symlink() or not settings.root.is_dir():
        raise BackupRejected("build_folder_unavailable")
    return body, settings


def _copied_when(relative: str) -> int:
    """Git moves a name into ``packed-refs`` and an object into a pack, never back. So copy what is moved first."""
    if "/objects/pack/" in relative:
        return 3
    if "/objects/" in relative:
        return 2
    return 1 if relative.endswith("/packed-refs") else 0


def _add_build_root(writer: BackupWriter, root: Path) -> None:
    for folder in _folders(root):
        relative = folder.relative_to(root).as_posix()
        name = BUILD_ROOT if relative == "." else f"{BUILD_ROOT}/{relative}"
        with suppress(FileNotFoundError):  # Git removes a folder of names when it has packed them.
            writer.folder(name, stat.S_IMODE(folder.lstat().st_mode))
    for turn in range(4):
        for path in _files(root):
            relative = path.relative_to(root).as_posix()
            if _copied_when("/" + relative) != turn:
                continue
            try:
                descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except FileNotFoundError:
                if turn == 3:  # Somebody ran `git gc`. Its new pack may have been missed.
                    raise BackupRejected("build_repository_changed") from None
                continue  # A temporary file, or something that Git has moved to where we look later.
            except OSError:
                raise BackupRejected("build_file_unreadable") from None
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                os.close(descriptor)
                raise BackupRejected("build_folder_has_unexpected_file")
            with os.fdopen(descriptor, "rb") as stream:
                writer.add(f"{BUILD_ROOT}/{relative}", _chunks(stream), stat.S_IMODE(info.st_mode))


def _chunks(stream: Any) -> Iterator[bytes]:
    try:
        while chunk := stream.read(CHUNK_BYTES):
            yield chunk
    except OSError:
        raise BackupRejected("build_file_unreadable") from None


def _walk(root: Path) -> Iterator[tuple[Path, list[str], list[str]]]:
    def failed(error: OSError) -> None:
        if not isinstance(error, FileNotFoundError):
            raise BackupRejected("build_file_unreadable") from None

    for folder, folders, files in os.walk(root, onerror=failed):
        if Path(folder) == root:
            folders[:] = [name for name in folders if name not in _WORKING_FOLDERS]
        folders.sort()
        for name in (*folders, *files):
            try:
                name.encode()
            except UnicodeEncodeError:
                raise BackupRejected("build_folder_has_unexpected_file") from None
            # A link could lead anywhere, and nothing in this folder needs one.
            if os.path.islink(os.path.join(folder, name)):
                raise BackupRejected("build_folder_has_unexpected_file")
        yield Path(folder), folders, sorted(files)


def _folders(root: Path) -> list[Path]:
    return [folder for folder, _, _ in _walk(root)]


def _files(root: Path) -> Iterator[Path]:
    for folder, _, files in _walk(root):
        # The lock of a program that runs now would stop everybody after a restore. And what evidence or Git is just
        # writing gets another name when it is complete.
        unfinished = (".build-", "tmp_obj_", "tmp_pack_", "tmp_idx_")
        yield from (folder / name for name in files if not name.endswith(".lock") and not name.startswith(unfinished))
