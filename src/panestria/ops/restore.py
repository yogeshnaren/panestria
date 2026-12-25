"""``panestria restore``: a backup becomes the database and the files of this installation.

Nothing that exists is overwritten. The dump is loaded into a new database beside the empty one, upgraded, and settled
(``kernel/restored.py``). The files are unpacked beside their place. Only when all of that is complete do both get their
names, so an interrupted restore changes nothing and can be repeated.
"""

from __future__ import annotations

import errno
import json
import os
import secrets
import shutil
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import psycopg
from psycopg import sql
from pydantic import BaseModel, ValidationError

from panestria import installation
from panestria.assets import migrations
from panestria.config_build import BuildSettings
from panestria.config_local import LocalApplicationRejected, LocalApplicationSettings, read_private
from panestria.fsutil import make_private_folders
from panestria.kernel.restored import settle
from panestria.kernel.uow import UnitOfWork
from panestria.ops import backup, postgres_client
from panestria.ops.backup import BUILD_ROOT, BUILD_SETTINGS, LOCAL_SETTINGS, LOCAL_TOKEN
from panestria.ops.backup_file import DUMP, BackupFile, BackupRejected
from panestria.schema_revision import packaged_revisions, schema_position
from panestria.verification.git_snapshot import SnapshotRejected, protected_git

# A migrated database without any other row is empty too.
_ALWAYS_FILLED = {"public.alembic_version", "dbos.dbos_migrations"}


def restore(
    path: Path,
    database_url: str,
    *,
    upgrade: Callable[[str], None],
    build_file: Path | None = None,
    build_root: Path | None = None,
) -> dict[str, Any]:
    """``upgrade`` runs the packaged migrations on the address that it gets."""
    verified = backup.verify(path)
    with BackupFile(path) as saved:
        revision = saved.manifest.schema_revision
        position = schema_position(packaged_revisions(migrations()), revision)
        if position == "newer":
            raise BackupRejected("backup_schema_newer_than_package")
        files = _Files(saved, build_file, build_root)
        with _new_database(database_url) as database:
            postgres_client.load(database.server, database.name, saved.read(DUMP))
            with database.connect() as connection:
                if (backup.schema_revision(connection), backup.count_rows(connection)) != (
                    revision,
                    saved.manifest.rows,
                ):
                    raise BackupRejected("restored_database_differs")
            if position == "behind":
                upgrade(database.url)
            with database.connect() as connection:
                settled = settle(UnitOfWork(connection))
            settled["workflows_ended"] = _end_workflows(database)
            with database.connect() as connection:
                connection.execute("ANALYZE")  # Without it, PostgreSQL plans its first queries blindly.
            with files.in_place():
                database.take_the_name()
    return {
        "status": "RESTORED",
        "created_at": verified["created_at"],
        "rows": verified["rows"],
        "schema_revision": packaged_revisions(migrations()).head,
        "upgraded_from": revision if position == "behind" else None,
        "files": [str(place) for place in files.places],
        "settled": settled,
        "notices": _notices(verified["created_at"], settled, saved.manifest.rows) + files.notices,
    }


def _notices(created_at: str, settled: dict[str, int], rows: dict[str, int]) -> list[str]:
    told = [
        f"Everything is as it was at {created_at}. What you deleted, withdrew or revoked later is back.",
        "Pair your browsers and phones again.",
    ]
    if count := settled["effects_to_reconcile"]:
        told.append(f"Prepared changes: {count}. They may have been made after the backup, so none is repeated.")
    if count := settled["attempts_ended"]:
        told.append(f"Tasks that were running: {count}. They do not continue by themselves.")
    if count := settled["approvals_still_valid"]:
        told.append(f"Approvals that could not be revoked: {count}. They stay valid until they expire.")
    if count := settled["background_still_queued"]:
        told.append(
            f"Background work in the queue: {count}. It may have run after the backup."
            " Look at `panestria background list` before you run it."
        )
    if rows.get("panestria.profile"):
        told.append("The encrypted profile opens only with its key from the keyring of the computer that made it.")
    return told


class _Database:
    """A new database beside the one that the owner named, until ``take_the_name``."""

    def __init__(self, admin: psycopg.Connection[Any], url: str, exists: bool) -> None:
        self.admin, self.final_url, self.exists = admin, url, exists
        self.final_name = urlsplit(url).path.removeprefix("/")
        self.name = f"{self.final_name[:30]}_restore_{secrets.token_hex(8)}"
        self.url = _at(url, self.name)
        self.server = postgres_client.Server.of(admin)

    def connect(self) -> psycopg.Connection[Any]:
        return psycopg.connect(self.url, connect_timeout=5)

    def take_the_name(self) -> None:
        final, working, old = (sql.Identifier(n) for n in (self.final_name, self.name, self.name + "_old"))
        rename = sql.SQL("ALTER DATABASE {} RENAME TO {}")
        try:
            if self.exists:
                self.admin.execute(rename.format(final, old))
            try:
                if self.exists:
                    # Nobody finds it under this name. Did somebody write into it since the first look?
                    _require_empty(_at(self.final_url, self.name + "_old"))
                with self.admin.transaction():  # Without its mark, or the next restore would delete it.
                    self.admin.execute(rename.format(working, final))
                    self.admin.execute(sql.SQL("COMMENT ON DATABASE {} IS NULL").format(final))
            except BaseException:
                if self.exists:
                    self.admin.execute(rename.format(old, final))
                raise
        except psycopg.errors.ObjectInUse:
            raise BackupRejected("restore_database_in_use") from None
        if self.exists:
            with suppress(psycopg.Error):  # The restore is complete. An empty database more does no harm.
                self.admin.execute(sql.SQL("DROP DATABASE {}").format(old))


def _at(url: str, database: str) -> str:
    return urlsplit(url)._replace(path="/" + database).geturl()


@contextmanager
def _new_database(url: str) -> Iterator[_Database]:
    final_name = urlsplit(url).path.removeprefix("/")
    mark = f"panestria: unfinished restore of {final_name}"
    try:
        with psycopg.connect(_at(url, "postgres"), connect_timeout=5, autocommit=True) as admin:
            if admin.execute("SELECT pg_try_advisory_lock(hashtextextended(%s,0))", (mark,)).fetchone() != (True,):
                raise BackupRejected("restore_already_running")
            exists = admin.execute("SELECT 1 FROM pg_database WHERE datname=%s", (final_name,)).fetchone() is not None
            if exists:
                _require_empty(url)
            # What a killed restore left. The lock proves that none is running.
            for (left,) in admin.execute(
                "SELECT datname FROM pg_database WHERE shobj_description(oid,'pg_database')=%s", (mark,)
            ).fetchall():
                admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(left)))
            database = _Database(admin, url, exists)
            name = sql.Identifier(database.name)
            admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(name))
            try:
                admin.execute(sql.SQL("COMMENT ON DATABASE {} IS {}").format(name, sql.Literal(mark)))
                yield database
            finally:  # It has another name now, if everything went well.
                admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(name))
    except psycopg.errors.InsufficientPrivilege:
        raise BackupRejected("restore_needs_create_database") from None
    except psycopg.errors.DiskFull:
        raise BackupRejected("restore_disk_full") from None
    except psycopg.OperationalError:
        raise BackupRejected("database_unavailable") from None
    except psycopg.Error:
        raise BackupRejected("restore_failed") from None


def _require_empty(url: str) -> None:
    """No table, or only Panestria's own ones without rows."""
    with psycopg.connect(url, connect_timeout=5) as connection:
        tables = connection.execute(
            "SELECT n.nspname,c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace"
            " WHERE c.relkind IN ('r','p','f','m','v') AND n.nspname !~ '^pg_' AND n.nspname<>'information_schema'"
        ).fetchall()
        for schema, table in tables:
            if f"{schema}.{table}" in _ALWAYS_FILLED:
                continue
            found = sql.SQL("SELECT 1 FROM {} LIMIT 1").format(sql.Identifier(schema, table))
            if schema not in {"panestria", "dbos"} or connection.execute(found).fetchone() is not None:
                raise BackupRejected("restore_database_not_empty")


def _end_workflows(database: _Database) -> int:
    """Or DBOS would go on with them at its next start."""
    with database.connect() as connection:
        if connection.execute("SELECT to_regclass('dbos.workflow_status')").fetchone() == (None,):
            return 0
        rows = connection.execute(
            "SELECT workflow_uuid FROM dbos.workflow_status WHERE status IN ('PENDING','ENQUEUED','DELAYED')"
        ).fetchall()
    if not rows:
        return 0
    # It takes a second to load, and few databases need it.
    from panestria.execution.dbos_runtime import cancel_workflows

    cancel_workflows(database.url, [str(row[0]) for row in rows])
    return len(rows)


def _settings[T: BaseModel](kind: type[T], body: bytes) -> T:
    try:
        return kind.model_validate_json(body)
    except ValidationError:
        raise BackupRejected("backup_damaged") from None


def _moved(path: Path, old: Path, new: Path, otherwise: Path) -> Path:
    if not path.is_absolute() or ".." in path.parts:
        raise BackupRejected("backup_unsafe_name")
    return new / path.relative_to(old) if path.is_relative_to(old) else otherwise


class _Files:
    """Decide first where every file goes, and refuse if something else is there."""

    def __init__(self, saved: BackupFile, build_file: Path | None, build_root: Path | None) -> None:
        self.saved, self.notices, self.root = saved, list[str](), build_root
        # The settings come last: with them, this computer has an installation.
        self.small: list[tuple[Path, bytes]] = []
        self.root_is_there = False
        old, new = Path(saved.manifest.installation), installation.folder().absolute()
        body = saved.content(LOCAL_SETTINGS)
        settings = _settings(LocalApplicationSettings, body)
        moved = settings.model_copy(
            update={
                "token_file": _moved(settings.token_file, old, new, new / "local/local.token"),
                "runtime_directory": _moved(settings.runtime_directory, old, new, new / "local/runtime"),
                "model_cache": _moved(settings.model_cache, old, new, settings.model_cache),
            }
        )
        if moved != settings:
            body = moved.model_dump_json().encode()
        if not moved.model_cache.is_dir():
            self.notices.append(f"The local model is not in a backup. Its files have to be in {moved.model_cache}.")
        if saved.manifest.build_config is not None:
            self._plan_build(build_file, build_root)
        elif build_file is not None or build_root is not None:
            raise BackupRejected("backup_has_no_build")
        self.small += [(moved.token_file, saved.content(LOCAL_TOKEN)), (installation.settings_file().absolute(), body)]
        for path, wanted in self.small:
            if os.path.lexists(path) and not _same(path, wanted):
                raise BackupRejected("restore_file_exists", path=str(path))
        self.places = [path for path, _ in self.small] + ([] if build_root is None else [build_root])

    def _plan_build(self, build_file: Path | None, root: Path | None) -> None:
        body = self.saved.content(BUILD_SETTINGS)
        settings = _settings(BuildSettings, body)
        if build_file is None or root is None:
            # A file must not decide by itself where on this computer it is unpacked.
            raise BackupRejected(
                "restore_build_places_required",
                build_config=str(self.saved.manifest.build_config),
                build_root=str(settings.root),
            )
        if not build_file.is_absolute() or root != root.resolve():
            raise BackupRejected("restore_build_place_not_usable")
        if root != settings.root:
            settings = settings.model_copy(update={"root": root})
            body = settings.model_dump_json().encode()
        self.small.append((build_file, body))
        if root.is_dir() and any(root.iterdir()):
            if not self._root_is_same(root):
                raise BackupRejected("restore_folder_not_empty", path=str(root))
            self.root_is_there = True
        elif root.exists() and not root.is_dir():
            raise BackupRejected("restore_file_exists", path=str(root))
        if any(not f"{folder.name}/".startswith(BUILD_ROOT + "/") for folder in self.saved.manifest.folders):
            raise BackupRejected("backup_unsafe_name")
        for needed in (settings.certificates, settings.native_binary, settings.native_config, settings.skills_archive):
            if not needed.exists():
                self.notices.append(f"Builds also need {needed}. It is not in a backup.")

    def _parts(self) -> Iterator[tuple[str, str]]:
        for name in self.saved.parts:
            if name.startswith(BUILD_ROOT + "/"):
                yield name, name.removeprefix(BUILD_ROOT + "/")

    def _root_is_same(self, root: Path) -> bool:
        """After an interrupted restore, or if only the database was lost. Files that came later may stay."""
        for name, relative in self._parts():
            path = root / relative
            if path.is_symlink() or not path.is_file() or path.stat().st_size != self.saved.parts[name].size:
                return False
            with path.open("rb") as stream:
                if any(chunk != stream.read(len(chunk)) for chunk in self.saved.read(name)):
                    return False
        return True

    @contextmanager
    def in_place(self) -> Iterator[None]:
        """Put them there. If what follows fails, take exactly these away again."""
        undo: list[Callable[[], object]] = []
        try:
            try:
                if self.root is not None and not self.root_is_there:
                    unpacked = self._unpack(self.root)
                    undo.append(partial(shutil.rmtree, unpacked, ignore_errors=True))
                    for path, body in self.small:
                        if path.is_relative_to(self.root):  # The settings of Build may be in its own folder.
                            (unpacked / path.relative_to(self.root)).unlink(missing_ok=True)
                            _write_private(unpacked / path.relative_to(self.root), body)
                    os.sync()
                    os.rename(unpacked, self.root)  # This works only if there is nothing, or an empty folder.
                    undo.append(partial(os.rename, self.root, unpacked))
                for path, body in self.small:
                    if not os.path.lexists(path):
                        _write_private(path, body)
                        undo.append(path.unlink)
            except OSError as error:
                full = error.errno in {errno.ENOSPC, errno.EDQUOT}
                raise BackupRejected("restore_disk_full" if full else "restore_write_failed") from None
            yield
        except BaseException:
            for step in reversed(undo):
                step()
            raise

    def _unpack(self, root: Path) -> Path:
        unpacked = root.parent / f".{root.name}.restoring"
        make_private_folders(root.parent)
        if unpacked.exists():
            shutil.rmtree(unpacked)  # From a restore that was killed.
        try:
            folders = {folder.name: folder.mode for folder in self.saved.manifest.folders}
            for name in sorted(folders):
                make_private_folders(unpacked / Path(name).relative_to(BUILD_ROOT))
            for name, relative in self._parts():
                make_private_folders((unpacked / relative).parent)
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                with os.fdopen(os.open(unpacked / relative, flags, 0o600), "wb") as stream:
                    for chunk in self.saved.read(name):
                        stream.write(chunk)
                    os.fchmod(stream.fileno(), self.saved.parts[name].mode)
            for name in sorted(folders, reverse=True):
                (unpacked / Path(name).relative_to(BUILD_ROOT)).chmod(folders[name])
        except BaseException:
            shutil.rmtree(unpacked, ignore_errors=True)
            raise
        for repository in unpacked.glob("protected/*/*/*.git"):
            try:
                protected_git(repository, ("fsck", "--connectivity-only", "--no-dangling", "--no-progress"))
            except SnapshotRejected:
                self.notices.append(
                    "Git could not confirm that the Build repository is complete. Run `git fsck` in it."
                )
        return unpacked


def _same(path: Path, wanted: bytes) -> bool:
    try:
        found = read_private(path, 16 * 1024)
        return found == wanted or (path.suffix == ".json" and json.loads(found) == json.loads(wanted))
    except (LocalApplicationRejected, ValueError):
        return False


def _write_private(path: Path, body: bytes) -> None:
    """Complete or not at all, and never over an existing file."""
    make_private_folders(path.parent)
    unfinished = path.with_name(f".{path.name}.{secrets.token_hex(8)}")
    descriptor = os.open(unfinished, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(descriptor)
        os.link(unfinished, path)
    finally:
        unfinished.unlink()
