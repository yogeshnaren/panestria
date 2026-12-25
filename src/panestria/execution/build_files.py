"""The files that Builds work with: one shared copy of each base commit, and a folder for each attempt.

They are only working files. The candidate is a commit in the Build repository, and the evidence is in ``reports``.
"""

from __future__ import annotations

import fcntl
import os
import re
import shutil
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import IO, Any
from uuid import UUID

import psycopg

from panestria.config_build import BuildSettings
from panestria.execution.interrupted_builds import (
    CONTROLLER,
    RETURNED,
    end_interrupted_builds,
    launch_records,
    record_controller,
    require_current_lock,
)
from panestria.fsutil import private_dir, sync_folder, waiting_lock
from panestria.kernel.interruptions import BUILD_INTERRUPTED
from panestria.verification.git_snapshot import protected_git

_ID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
Connect = Callable[[], psycopg.Connection[Any]]


def base_copies(root: Path) -> Path:
    return private_dir(root / "bases")


def attempt_folder(root: Path, attempt_id: str) -> Path:
    return private_dir(private_dir(root / "workspaces") / str(UUID(attempt_id)))


def begin_attempt(root: Path, attempt_id: str, lock: IO[str]) -> Path:
    """Make its folder, before the attempt is committed. It says who works on the attempt, and from where.

    ``lock`` is the one of ``build_files``.
    """
    require_current_lock(root, lock)
    folder = attempt_folder(root, attempt_id)
    record_controller(folder / CONTROLLER, lock)
    (folder / RETURNED).unlink(missing_ok=True)
    sync_folder(folder.parent)
    return folder


@contextmanager
def build_files(settings: BuildSettings, connect: Connect) -> Iterator[IO[str]]:
    """Use the files of Builds. The first one ends the Builds that were interrupted before it.

    The last one to finish deletes what no Build needs any more. A Build that is done does not fail because its files
    stay. A later Build deletes them.
    """
    end_interrupted_builds(settings, connect)
    with waiting_lock(settings.root / "files.lock", shared=True) as lock:
        began = _database_time(connect)
        try:
            yield lock
        finally:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # Refused while another one uses the files.
                require_current_lock(settings.root, lock)  # And others may hold the file that replaced this one.
                _delete_unused(settings, connect, began)
            except Exception:
                pass


def _database_time(connect: Connect) -> datetime | None:
    try:
        with connect() as c:
            row = c.execute("SELECT clock_timestamp()").fetchone()
        return row[0] if row else None
    except psycopg.Error:
        return None  # The Build will find out by itself.


def _delete_unused(settings: BuildSettings, connect: Connect, began: datetime | None) -> None:
    main = protected_git(settings.repository, ("rev-parse", "refs/heads/main")).decode().strip()
    for copy in base_copies(settings.root).iterdir():
        if copy.name != main and re.fullmatch(f"[0-9a-f]{{40}}|{_ID}", copy.name):
            _delete(copy)
    folders = {folder.name: folder for folder in private_dir(settings.root / "workspaces").iterdir()}
    attempts = [name for name in folders if re.fullmatch(_ID, name)]
    with connect() as c:
        # An attempt that is not finished, or a worker whose end nobody confirmed, may still use its folder.
        # The end of an interrupted one was confirmed later.
        finished = c.execute(
            "SELECT a.id::text,g.id,COALESCE(a.finished_at<%s,false),"
            "EXISTS(SELECT 1 FROM panestria.build_evidence e WHERE e.attempt_id=a.id) "
            "FROM panestria.task_attempt a JOIN panestria.task t ON t.id=a.task_id "
            "JOIN panestria.goal g ON g.id=t.goal_id "
            "WHERE a.id=ANY(%s::uuid[]) AND g.owner_id=%s AND g.project_id=%s "
            "AND a.status IN ('SUCCEEDED','FAILED','CANCELLED','LOST') AND (a.error_code=%s OR NOT EXISTS("
            "SELECT 1 FROM panestria.worker_invocation i WHERE i.attempt_id=a.id AND i.state IN ('CLAIMED','UNKNOWN')))"
            " ORDER BY a.finished_at DESC,a.id",
            (began, attempts, str(settings.owner_id), str(settings.project_id), BUILD_INTERRUPTED),
        ).fetchall()
    for attempt, goal, ended_before, has_evidence in finished:
        if any(launch_records(folders[attempt]).glob("*")):
            continue  # Docker did not say that a container of its checks is gone. The next start asks again.
        # Work that never became a candidate exists only here. The owner can look at it until another Build is done,
        # which has to be one that began later. A plan and a Build in the background can overlap.
        if has_evidence or (ended_before and goal != finished[0][1]):
            _delete(folders[attempt])


def _delete(folder: Path) -> None:
    """Delete a folder, or a link but not what it points to. If that fails, a later Build tries again."""
    try:
        _delete_all(folder)
    except OSError:
        pass


def _delete_all(folder: Path) -> None:
    if folder.is_symlink() or not folder.is_dir():
        folder.unlink()
        return
    try:
        shutil.rmtree(folder)
    except PermissionError:
        # A worker can take the permissions of its own folders away. It has ended, so nothing changes meanwhile.
        for parent, names, _ in os.walk(folder):
            for name in names:
                path = Path(parent) / name
                if not path.is_symlink():
                    path.chmod(0o700)
        shutil.rmtree(folder)
