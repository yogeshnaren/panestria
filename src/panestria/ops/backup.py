"""``panestria backup``: everything that cannot be made again, in one private file, while the server runs.

The database is copied first, as one moment. A file of evidence is written before the row that names it and is never
deleted, so every file that the copied rows name is still there when the files are copied afterwards.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import UTC
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql
from pydantic import ValidationError

from panestria import installation, package_version
from panestria.config_build import BuildSettings
from panestria.config_local import LocalApplicationRejected, LocalApplicationSettings, read_private
from panestria.config_research import ResearchSettings
from panestria.config_synthesis import SynthesisSettings
from panestria.contracts.goal import load_contract
from panestria.execution.research_intake import IntakeConfiguration
from panestria.kernel.errors import KernelDenied
from panestria.ops import postgres_client
from panestria.ops.backup_file import CHUNK_BYTES, DUMP, BackupFile, BackupRejected, BackupWriter, Manifest

LOCAL_SETTINGS, LOCAL_TOKEN = "local/local.json", "local/token"
BUILD_SETTINGS, BUILD_ROOT = "build/build.json", "build/root"
RESEARCH_SETTINGS, RESEARCH_ROOT = "research/research.json", "research/root"
MOST_SETTINGS_BYTES = 256 * 1024  # A configuration of research can hold a whole contract.
# What a configuration names besides its folder. See docs/user/BACKUP-AND-RESTORE.md.
NOT_IN_A_BACKUP = (
    *("certificates", "native_binary", "native_config", "skills_archive"),
    *("model_cache", "model_manifest_file"),
)
# Copies of the project that a Build makes again, and which process of this computer runs a plan now. The last four are
# from older versions. See docs/design/124.
_WORKING_FOLDERS = {"bases", "workspaces", "runs", "attempts", "plan-attempts", "plan-integration", "plan-inventory"}
_NO_KEY = "The encrypted profile is in the backup, but its key is not. The key stays in the keyring of this computer."

# Research has a configuration for each of its parts. All of them name the same folder, in which it keeps its files.
type ResearchConfiguration = ResearchSettings | SynthesisSettings | IntakeConfiguration
type Named = dict[str, set[str]]


@dataclass(frozen=True)
class _Copied:
    """What the copied moment of the database says."""

    created_at: str
    revision: str
    rows: dict[str, int]
    named: Named
    running: int


def create(
    target: Path, database_url: str, settings_file: Path, build_file: Path | None, research_file: Path | None
) -> dict[str, Any]:
    """Write ``target`` and read it again completely before it gets its name."""
    target = target.absolute()
    settings_body, settings = _local_settings(settings_file)
    token = _private(settings.token_file, 256)
    projects = {"database_of_another_installation": (settings.owner_id, settings.project_id)}
    build = None if build_file is None else _build_settings(build_file)
    if build is not None:
        projects["build_of_another_installation"] = (build[1].owner_id, build[1].project_id)
    research = None if research_file is None else _research_settings(research_file)
    if research is not None:
        projects["research_of_another_installation"] = _project_of(research[1])
    if build is not None and research is not None:
        one, other = build[1].root.resolve(), research[1].root.resolve()
        if one.is_relative_to(other) or other.is_relative_to(one):  # A restore could not put them back there.
            raise BackupRejected("backup_folders_overlap", path=str(research[1].root))
    postgres_client.require_image()
    writer = BackupWriter(target)
    try:
        copied = _add_database(writer, database_url, projects)
        writer.add(LOCAL_SETTINGS, [settings_body])
        writer.add(LOCAL_TOKEN, [token])
        if build is not None:
            writer.add(BUILD_SETTINGS, [build[0]])
            _add_folder(writer, BUILD_ROOT, build[1].root)
        if research is not None:
            writer.add(RESEARCH_SETTINGS, [research[0]])
            _add_folder(writer, RESEARCH_ROOT, research[1].root)
        manifest = Manifest(
            panestria_version=package_version(),
            schema_revision=copied.revision,
            created_at=copied.created_at,
            installation=str(installation.folder().absolute()),
            build_config=None if build_file is None else str(build_file.absolute()),
            research_config=None if research_file is None else str(research_file.absolute()),
            rows=copied.rows,
            folders=writer.folders,
            parts=writer.parts,
        )
        writer.close(manifest)
        summary = verify(writer.path)
        writer.publish()
    except BaseException:
        writer.discard()
        raise
    notices = left_out(copied.named, manifest)
    if copied.running:
        notices.append(
            f"Workers of a plan are running: {copied.running}. After a restore of this backup nobody can confirm that"
            " they have stopped, so they keep their places for good. Make another backup when the plan has ended."
        )
    if copied.rows.get("panestria.profile"):
        notices.append(_NO_KEY)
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
            "research": manifest.research_config is not None,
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


def named_files(connection: psycopg.Connection[Any]) -> Named:
    """The parts of a backup that the rows name. Older schemas do not have all of these tables."""
    named: Named = {BUILD_ROOT: set(), RESEARCH_ROOT: set()}
    if _has(connection, "artifact"):
        for kind, digest, owner_id, project_id in connection.execute(
            "SELECT a.kind,a.sha256,g.owner_id::text,g.project_id::text FROM panestria.artifact a"
            " JOIN panestria.task t ON t.id=a.task_id JOIN panestria.goal g ON g.id=t.goal_id"
            " WHERE a.kind='build-evidence' OR starts_with(a.kind,'research.')"
        ):
            if kind == "build-evidence":
                named[BUILD_ROOT].add(f"{BUILD_ROOT}/reports/{digest.strip()}")
            else:
                named[RESEARCH_ROOT].add(f"{RESEARCH_ROOT}/{owner_id}/{project_id}/{digest.strip()}")
    if _has(connection, "worker_invocation"):
        for (digest,) in connection.execute(
            "SELECT receipt_sha256 FROM panestria.worker_invocation WHERE receipt_sha256 IS NOT NULL"
        ):
            named[BUILD_ROOT].add(f"{BUILD_ROOT}/reports/{digest.strip()}")
    return named


def left_out(named: Named, manifest: Manifest) -> list[str]:
    """For the owner, who otherwise finds out only when something cannot be opened any more."""
    parts, told = {part.name for part in manifest.parts}, []
    for root, what, option, config in (
        (BUILD_ROOT, "Build", "--build-config", manifest.build_config),
        (RESEARCH_ROOT, "research", "--research-config", manifest.research_config),
    ):
        missing = len(named[root] - parts)
        if missing and config is None:
            told.append(
                f"The files of {what} are NOT in this backup. The database names {missing} of them, and without them"
                f" that work cannot be opened. Make a backup with {option}, or copy their folder yourself."
            )
        elif missing:
            told.append(f"The folder of {what} did not have {missing} files that the database names.")
    return told


def _has(connection: psycopg.Connection[Any], relation: str) -> bool:
    return connection.execute("SELECT to_regclass(%s)", (f"panestria.{relation}",)).fetchone() != (None,)


def _running_plan_workers(connection: psycopg.Connection[Any]) -> int:
    if not _has(connection, "build_active_worker_claim"):
        return 0
    row = connection.execute(
        "SELECT count(*) FROM panestria.build_active_worker_claim c JOIN panestria.task t ON t.id=c.task_id"
        " WHERE t.state IN ('LEASED','RUNNING','VERIFYING')"
    ).fetchone()
    assert row is not None
    return int(row[0])


def _add_database(writer: BackupWriter, database_url: str, projects: dict[str, tuple[Any, Any]]) -> _Copied:
    try:
        with psycopg.connect(database_url, connect_timeout=5) as connection:
            connection.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            connection.read_only = True
            revision = schema_revision(connection)
            # An address in the environment can belong to another installation than the settings.
            for refused, (owner_id, project_id) in projects.items():
                if not connection.execute(
                    "SELECT 1 FROM panestria.project WHERE id=%s AND owner_id=%s", (project_id, owner_id)
                ).fetchone():
                    raise BackupRejected(refused)
            row = connection.execute("SELECT now(),pg_export_snapshot()").fetchone()
            assert row is not None
            copied = _Copied(
                created_at=row[0].astimezone(UTC).isoformat(timespec="seconds"),
                revision=revision,
                rows=count_rows(connection),
                named=named_files(connection),
                running=_running_plan_workers(connection),
            )
            server = postgres_client.Server.of(connection)
            with closing(postgres_client.dump(server, connection.info.dbname, str(row[1]))) as dumped:
                writer.add(DUMP, dumped)
            return copied
    except psycopg.Error:
        raise BackupRejected("database_unavailable") from None


def _private(path: Path, limit: int) -> bytes:
    try:
        return read_private(path, limit)
    except LocalApplicationRejected as error:
        raise BackupRejected(error.code, path=str(path)) from None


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
        raise BackupRejected("build_folder_unavailable", path=str(settings.root))
    return body, settings


def research_settings(body: bytes) -> ResearchConfiguration | None:
    for kind in (ResearchSettings, SynthesisSettings, IntakeConfiguration):
        with suppress(ValidationError):
            return kind.model_validate_json(body)
    return None


def _research_settings(path: Path) -> tuple[bytes, ResearchConfiguration]:
    body = _private(path, MOST_SETTINGS_BYTES)
    settings = research_settings(body)
    if settings is None:
        raise BackupRejected("invalid_research_configuration")
    if not settings.root.is_absolute() or settings.root.is_symlink() or not settings.root.is_dir():
        raise BackupRejected("research_folder_unavailable", path=str(settings.root))
    return body, settings


def _project_of(settings: ResearchConfiguration) -> tuple[Any, Any]:
    if not isinstance(settings, IntakeConfiguration):
        return settings.owner_id, settings.project_id
    try:
        contract = load_contract(settings.contract_template)
    except KernelDenied:
        raise BackupRejected("invalid_research_configuration") from None
    return contract.owner_id, contract.project_id


def _copied_when(relative: str) -> int:
    """Git moves a name into ``packed-refs`` and an object into a pack, never back. So copy what is moved first."""
    if "/objects/pack/" in relative:
        return 3
    if "/objects/" in relative:
        return 2
    return 1 if relative.endswith("/packed-refs") else 0


def _add_folder(writer: BackupWriter, part: str, root: Path) -> None:
    for folder in _folders(root):
        relative = folder.relative_to(root).as_posix()
        name = part if relative == "." else f"{part}/{relative}"
        with suppress(FileNotFoundError):  # Git removes a folder of names when it has packed them.
            writer.folder(name, stat.S_IMODE(folder.lstat().st_mode))
    for turn in range(4):
        for path in files_of(root):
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
                raise BackupRejected("folder_file_unreadable", path=str(path)) from None
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                os.close(descriptor)
                raise BackupRejected("folder_has_unexpected_file", path=str(path))
            with os.fdopen(descriptor, "rb") as stream:
                writer.add(f"{part}/{relative}", _chunks(stream, path), stat.S_IMODE(info.st_mode))


def _chunks(stream: Any, path: Path) -> Iterator[bytes]:
    try:
        while chunk := stream.read(CHUNK_BYTES):
            yield chunk
    except OSError:
        raise BackupRejected("folder_file_unreadable", path=str(path)) from None


def _walk(root: Path) -> Iterator[tuple[Path, list[str], list[str]]]:
    def failed(error: OSError) -> None:
        if not isinstance(error, FileNotFoundError):
            raise BackupRejected("folder_file_unreadable", path=os.fsdecode(error.filename)) from None

    for folder, folders, files in os.walk(root, onerror=failed):
        if Path(folder) == root:
            folders[:] = [name for name in folders if name not in _WORKING_FOLDERS]
        folders.sort()
        for name in (*folders, *files):
            path = os.path.join(folder, name)
            try:
                name.encode()
            except UnicodeEncodeError:
                raise BackupRejected("folder_has_unexpected_file", path=ascii(path)) from None
            # A link could lead anywhere, and nothing in these folders needs one.
            if os.path.islink(path):
                raise BackupRejected("folder_has_unexpected_file", path=path)
        yield Path(folder), folders, sorted(files)


def _folders(root: Path) -> list[Path]:
    return [folder for folder, _, _ in _walk(root)]


def files_of(root: Path) -> Iterator[Path]:
    """What a backup takes from this folder."""
    for folder, _, files in _walk(root):
        # The lock of a program that runs now would stop everybody after a restore. And what evidence, research or Git
        # is just writing gets another name when it is complete.
        unfinished = (".build-", ".pending-", "tmp_obj_", "tmp_pack_", "tmp_idx_")
        yield from (folder / name for name in files if not name.endswith(".lock") and not name.startswith(unfinished))
