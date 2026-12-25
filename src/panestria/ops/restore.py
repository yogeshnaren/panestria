"""``panestria restore``: a backup becomes the database and the files of this installation.

Nothing that exists is overwritten. The dump is loaded into a new database beside the empty one, upgraded, and settled
(``kernel/restored.py``). The files are unpacked beside their place. Only when all of that is complete do both get their
names: first the files, then the database. So a restore that is killed leaves at most files without their database, and
the next one accepts exactly these files. Once the database has its name, nothing takes the files away again.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import secrets
import shutil
import signal
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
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
from panestria.ops.backup import (
    BUILD_ROOT,
    BUILD_SETTINGS,
    LOCAL_SETTINGS,
    LOCAL_TOKEN,
    MOST_SETTINGS_BYTES,
    RESEARCH_ROOT,
    RESEARCH_SETTINGS,
    ResearchConfiguration,
)
from panestria.ops.backup_file import DUMP, BackupFile, BackupRejected
from panestria.schema_revision import packaged_revisions, schema_position
from panestria.verification.git_snapshot import SnapshotRejected, protected_git

type _Configuration = BuildSettings | ResearchConfiguration
# A migrated database without any other row is empty too.
_ALWAYS_FILLED = {"public.alembic_version", "dbos.dbos_migrations"}


@dataclass(frozen=True)
class Places:
    """Where the configuration and the folder of Build or research go. The owner names both, or none."""

    config: Path | None = None
    root: Path | None = None


def restore(
    path: Path, database_url: str, *, upgrade: Callable[[str], None], build: Places, research: Places
) -> dict[str, Any]:
    """``upgrade`` runs the packaged migrations on the address that it gets."""
    verified = backup.verify(path)
    with BackupFile(path) as saved:
        revision = saved.manifest.schema_revision
        position = schema_position(packaged_revisions(migrations()), revision)
        if position == "newer":
            raise BackupRejected("backup_schema_newer_than_package")
        files = _Files(saved, build, research)
        with _new_database(database_url) as database:
            postgres_client.load(database.server, database.name, saved.read(DUMP))
            with database.connect() as connection:
                if (backup.schema_revision(connection), backup.count_rows(connection)) != (
                    revision,
                    saved.manifest.rows,
                ):
                    raise BackupRejected("restored_database_differs")
                left_out = backup.left_out(backup.named_files(connection), saved.manifest)
            if position == "behind":
                upgrade(database.url)
            with database.connect() as connection:
                settled = settle(UnitOfWork(connection))
            settled["workflows_ended"] = _end_workflows(database)
            with database.connect() as connection:
                connection.execute("ANALYZE")  # Without it, PostgreSQL plans its first queries blindly.
            with files.unpacked(), _without_interruption():
                with files.in_place(database):
                    database.take_the_name()
                left_out += database.drop_the_empty_one()
    return {
        "status": "RESTORED",
        "created_at": verified["created_at"],
        "rows": verified["rows"],
        "schema_revision": packaged_revisions(migrations()).head,
        "upgraded_from": revision if position == "behind" else None,
        "files": [str(place) for place in files.places],
        "settled": settled,
        "notices": left_out + _notices(verified["created_at"], settled, saved.manifest.rows) + files.notices,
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
    if count := settled["places_lost"]:
        none = " No plan can start a worker any more." if count > 1 else ""  # See ``_reason`` in kernel/scheduler.py.
        told.append(
            f"Workers of a plan that were running: {count}. They keep their places for good, because nobody can"
            f" confirm that they have stopped. Background work cannot run any more.{none} A backup from a time when no"
            " plan was running does not have this problem."
        )
    if count := settled["places_held"] - settled["places_lost"]:
        told.append(
            f"Workers of a plan that hold a place and do not run: {count}. `panestria plan claims` shows them."
            " Release or cancel them as you would have done without the restore."
        )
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
        self.empty_name, self.taken = self.name + "_empty", False
        self.url = _at(url, self.name)
        self.server = postgres_client.Server.of(admin)

    def connect(self) -> psycopg.Connection[Any]:
        return _connect(self.url)

    def take_the_name(self) -> None:
        """In one transaction, so that the name is never missing, also if this program is killed here."""
        final, working, empty = (sql.Identifier(n) for n in (self.final_name, self.name, self.empty_name))
        rename = sql.SQL("ALTER DATABASE {} RENAME TO {}")
        if self.exists:
            _require_empty(self.final_url)  # Did somebody write into it since the first look?
        try:
            with self.admin.transaction():
                if self.exists:
                    self.admin.execute(rename.format(final, empty))
                self.admin.execute(rename.format(working, final))
                # Without its mark, or the next restore would delete it.
                self.admin.execute(sql.SQL("COMMENT ON DATABASE {} IS NULL").format(final))
                self.taken = True  # If something fails from here on, only the server knows whether this happened.
        except psycopg.errors.ObjectInUse:
            raise BackupRejected("restore_database_in_use") from None

    def drop_the_empty_one(self) -> list[str]:
        """The one that had the name before. Look again: it is the owner's, and never deleted with something in it."""
        if not self.exists:
            return []
        try:
            _require_empty(_at(self.final_url, self.empty_name))
            self.admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(self.empty_name)))
        except BackupRejected:
            return [f"Somebody wrote into the empty database at the last moment. It is now called {self.empty_name}."]
        except psycopg.Error:
            return [f"The empty database is now called {self.empty_name}. You can delete it."]
        return []


def _at(url: str, database: str) -> str:
    return urlsplit(url)._replace(path="/" + database).geturl()


def _connect(url: str, *, autocommit: bool = False) -> psycopg.Connection[Any]:
    """Names of a server without an encoding would arrive as bytes."""
    return psycopg.connect(url, connect_timeout=5, autocommit=autocommit, client_encoding="utf8")


@contextmanager
def _new_database(url: str) -> Iterator[_Database]:
    final_name = urlsplit(url).path.removeprefix("/")
    mark = f"panestria: unfinished restore of {final_name}"
    try:
        with _connect(_at(url, "postgres"), autocommit=True) as admin:
            if admin.execute("SELECT pg_try_advisory_lock(hashtextextended(%s,0))", (mark,)).fetchone() != (True,):
                raise BackupRejected("restore_already_running")
            mine = admin.execute(
                "SELECT pg_has_role(datdba,'USAGE') FROM pg_database WHERE datname=%s", (final_name,)
            ).fetchone()
            if mine == (False,):  # Only its owner can rename it.
                raise BackupRejected("restore_database_of_another_role")
            if mine is not None:
                _require_empty(url)
            # What a killed restore left. The lock proves that none is running.
            for (left,) in admin.execute(
                "SELECT datname FROM pg_database WHERE shobj_description(oid,'pg_database')=%s", (mark,)
            ).fetchall():
                admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(left)))
            database = _Database(admin, url, mine is not None)
            name = sql.Identifier(database.name)
            admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8'").format(name))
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
    with _connect(url) as connection:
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


@dataclass(frozen=True)
class _Tree:
    """A folder of the backup, and where it goes."""

    part: str
    root: Path
    is_there: bool = False

    @property
    def unpacked(self) -> Path:
        return self.root.parent / f".{self.root.name}.restoring"


class _Files:
    """Decide first where every file goes, and refuse if something else is there."""

    def __init__(self, saved: BackupFile, build: Places, research: Places) -> None:
        self.saved, self.notices, self.trees = saved, list[str](), list[_Tree]()
        # The settings come last: with them, this computer has an installation.
        self.small: list[tuple[Path, bytes]] = []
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
        self._plan_folders(build, research)
        self.small += [(moved.token_file, saved.content(LOCAL_TOKEN)), (installation.settings_file().absolute(), body)]
        for path, wanted in self.small:
            if os.path.lexists(path) and not _same(path, wanted):
                raise BackupRejected("restore_file_exists", path=str(path))
        self.places = [path for path, _ in self.small] + [tree.root for tree in self.trees]

    def _plan_folders(self, build: Places, research: Places) -> None:
        manifest, was = self.saved.manifest, dict[str, str]()
        wanted = list[tuple[Places, str, str, _Configuration]]()
        if manifest.build_config is not None:
            of_build = _settings(BuildSettings, self.saved.content(BUILD_SETTINGS))
            wanted.append((build, BUILD_SETTINGS, BUILD_ROOT, of_build))
            was |= {"build_config": manifest.build_config, "build_root": str(of_build.root)}
        elif build != Places():
            raise BackupRejected("backup_has_no_build")
        if manifest.research_config is not None:
            of_research = backup.research_settings(self.saved.content(RESEARCH_SETTINGS, MOST_SETTINGS_BYTES))
            if of_research is None:
                raise BackupRejected("backup_damaged")
            wanted.append((research, RESEARCH_SETTINGS, RESEARCH_ROOT, of_research))
            was |= {"research_config": manifest.research_config, "research_root": str(of_research.root)}
        elif research != Places():
            raise BackupRejected("backup_has_no_research")
        for places, settings_part, root_part, settings in wanted:
            if places.config is None or places.root is None:
                # A file must not decide by itself where on this computer it is unpacked.
                raise BackupRejected("restore_places_required", **was)
            self._plan(places.config, places.root, settings_part, root_part, settings)
        for folder in manifest.folders:
            if not any(f"{folder.name}/".startswith(tree.part + "/") for tree in self.trees):
                raise BackupRejected("backup_unsafe_name")

    def _plan(self, file: Path, root: Path, settings_part: str, root_part: str, settings: _Configuration) -> None:
        if not file.is_absolute():
            raise BackupRejected("restore_place_not_usable", path=str(file))
        # One inside the other would arrive twice, or not be empty.
        inside = any(root.is_relative_to(tree.root) or tree.root.is_relative_to(root) for tree in self.trees)
        if root != root.resolve() or inside:
            raise BackupRejected("restore_place_not_usable", path=str(root))
        body = self.saved.content(settings_part, MOST_SETTINGS_BYTES)
        if root != settings.root:
            body = settings.model_copy(update={"root": root}).model_dump_json().encode()
        self.small.append((file, body))
        tree = _Tree(root_part, root)
        if root.is_dir() and any(root.iterdir()):
            if not self._is_same(tree):
                raise BackupRejected("restore_folder_not_empty", path=str(root))
            tree = _Tree(root_part, root, is_there=True)
        elif root.exists() and not root.is_dir():
            raise BackupRejected("restore_file_exists", path=str(root))
        self.trees.append(tree)
        for name in backup.NOT_IN_A_BACKUP:
            needed = getattr(settings, name, None)
            if needed is not None and not needed.exists():
                self.notices.append(f"{file} also needs {needed}. It is not in a backup.")

    def _parts(self, tree: _Tree) -> Iterator[tuple[str, str]]:
        for name in self.saved.parts:
            if name.startswith(tree.part + "/"):
                yield name, name.removeprefix(tree.part + "/")

    def _is_same(self, tree: _Tree) -> bool:
        """After an interrupted restore, or if only the database was lost. Files that came later may stay."""
        for name, relative in self._parts(tree):
            path = tree.root / relative
            if path.is_symlink() or not path.is_file() or path.stat().st_size != self.saved.parts[name].size:
                return False
            with path.open("rb") as stream:
                if any(chunk != stream.read(len(chunk)) for chunk in self.saved.read(name)):
                    return False
        return True

    @contextmanager
    def unpacked(self) -> Iterator[None]:
        """All that takes long, under other names. Nothing of it stays if the restore ends before ``in_place``."""
        new = [tree for tree in self.trees if not tree.is_there]
        with _only_restore_in({tree.root.parent for tree in new}):
            try:
                with _write_errors():
                    for tree in new:
                        self._unpack(tree)
                    for path, body in self.small:
                        for tree in new:
                            if path.is_relative_to(tree.root):  # The settings of Build may be in its own folder.
                                (tree.unpacked / path.relative_to(tree.root)).unlink(missing_ok=True)
                                _write_private(tree.unpacked / path.relative_to(tree.root), body)
                    os.sync()
                yield
            finally:
                for tree in new:
                    shutil.rmtree(tree.unpacked, ignore_errors=True)

    @contextmanager
    def in_place(self, database: _Database) -> Iterator[None]:
        """Give them their names. If the database does not get its own, take exactly these files away again."""
        undo: list[Callable[[], object]] = []
        try:
            with _write_errors():
                for tree in self.trees:
                    if not tree.is_there:
                        os.rename(tree.unpacked, tree.root)  # Only if there is nothing, or an empty folder.
                        undo.append(partial(os.rename, tree.root, tree.unpacked))
                for path, body in self.small:
                    if not os.path.lexists(path):
                        _write_private(path, body)
                        undo.append(path.unlink)
                    elif not _same(path, body):
                        raise BackupRejected("restore_file_exists", path=str(path))
                os.sync()  # After a power cut, there must be no database without its files.
            yield
        except BaseException:
            # In doubt they stay: a database without its files is a loss, and files without their database are not.
            if not database.taken:
                for step in reversed(undo):
                    with suppress(OSError):
                        step()
            raise

    def _unpack(self, tree: _Tree) -> None:
        unpacked = tree.unpacked
        if unpacked.exists():
            shutil.rmtree(unpacked)  # From a restore that was killed.
        prefix = tree.part + "/"
        folders = {f.name: f.mode for f in self.saved.manifest.folders if f"{f.name}/".startswith(prefix)}
        make_private_folders(unpacked)
        for name in sorted(folders):
            make_private_folders(unpacked / Path(name).relative_to(tree.part))
        for name, relative in self._parts(tree):
            make_private_folders((unpacked / relative).parent)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            with os.fdopen(os.open(unpacked / relative, flags, 0o600), "wb") as stream:
                for chunk in self.saved.read(name):
                    stream.write(chunk)
                os.fchmod(stream.fileno(), self.saved.parts[name].mode)
        for name in sorted(folders, reverse=True):
            (unpacked / Path(name).relative_to(tree.part)).chmod(folders[name])
        for repository in unpacked.glob("protected/*/*/*.git"):
            try:
                protected_git(repository, ("fsck", "--connectivity-only", "--no-dangling", "--no-progress"))
            except SnapshotRejected:
                place = tree.root / repository.relative_to(unpacked)
                self.notices.append(f"Git could not confirm that {place} is complete. Run `git fsck` in it.")


@contextmanager
def _write_errors() -> Iterator[None]:
    try:
        yield
    except OSError as error:
        full = error.errno in {errno.ENOSPC, errno.EDQUOT}
        raise BackupRejected("restore_disk_full" if full else "restore_write_failed") from None


@contextmanager
def _only_restore_in(folders: set[Path]) -> Iterator[None]:
    """A second restore into the same place would delete what this one has just unpacked."""
    locked = list[int]()
    try:
        with _write_errors():
            for folder in sorted(folders):
                make_private_folders(folder)
                locked.append(os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC))
                try:
                    fcntl.flock(locked[-1], fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise BackupRejected("restore_already_running") from None
        yield
    finally:
        for descriptor in locked:
            os.close(descriptor)


@contextmanager
def _without_interruption() -> Iterator[None]:
    """Ctrl-C does nothing during the last step. It is short, and half of it would be worse than all of it."""
    if threading.current_thread() is not threading.main_thread():
        yield  # Python lets only the main thread do this, and only the main thread is interrupted.
        return
    before = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, before)


def _same(path: Path, wanted: bytes) -> bool:
    try:
        found = read_private(path, MOST_SETTINGS_BYTES)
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
