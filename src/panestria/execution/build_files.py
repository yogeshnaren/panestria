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
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg

from panestria.config_build import BuildSettings
from panestria.fsutil import private_dir
from panestria.verification.git_snapshot import protected_git

Connect = Callable[[], psycopg.Connection[Any]]


def base_copies(root: Path) -> Path:
    return private_dir(root / "bases")


def attempt_folder(root: Path, attempt_id: str) -> Path:
    return private_dir(private_dir(root / "workspaces") / str(UUID(attempt_id)))


@contextmanager
def build_files(settings: BuildSettings, connect: Connect) -> Iterator[None]:
    """Use the files of Builds. The last one to finish deletes what no Build needs any more.

    A Build that is done does not fail because its files stay. A later Build deletes them.
    """
    with (settings.root / "files.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        try:
            yield
        finally:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # Refused while another one uses the files.
                _delete_unused(settings, connect)
            except Exception:
                pass


def _delete_unused(settings: BuildSettings, connect: Connect) -> None:
    main = protected_git(settings.repository, ("rev-parse", "refs/heads/main")).decode().strip()
    for copy in base_copies(settings.root).iterdir():
        if copy.name not in {main, "lock"}:
            _delete(copy)
    folders = {folder.name: folder for folder in private_dir(settings.root / "workspaces").iterdir()}
    attempts = [name for name in folders if re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", name)]
    with connect() as c:
        # An attempt that is not finished, or a worker whose end nobody confirmed, may still use its folder.
        finished = c.execute(
            "SELECT a.id::text,EXISTS(SELECT 1 FROM panestria.build_evidence e WHERE e.attempt_id=a.id) "
            "FROM panestria.task_attempt a JOIN panestria.task t ON t.id=a.task_id "
            "JOIN panestria.goal g ON g.id=t.goal_id "
            "WHERE a.id=ANY(%s::uuid[]) AND g.owner_id=%s AND g.project_id=%s "
            "AND a.status IN ('SUCCEEDED','FAILED','CANCELLED','LOST') AND NOT EXISTS("
            "SELECT 1 FROM panestria.worker_invocation i WHERE i.attempt_id=a.id AND i.state IN ('CLAIMED','UNKNOWN')) "
            "ORDER BY a.finished_at DESC,a.id",
            (attempts, str(settings.owner_id), str(settings.project_id)),
        ).fetchall()
    for position, (attempt, has_evidence) in enumerate(finished):
        # Work that never became a candidate exists only here. The owner can look at it until the next Build is done.
        if position or has_evidence:
            _delete(folders[attempt])


def _delete(folder: Path) -> None:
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
