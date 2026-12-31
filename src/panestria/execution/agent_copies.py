"""The copy of the project that an agent thread works in. Every thread has one of its own, and keeps it.

The owner's folder is only read. The copy is a repository of its own with the history of the commit that is checked out
there. It does not know that folder: it has no remote and shares no object. What is not committed is not in it.

An agent can change everything in its copy, also the settings and hooks of its Git. So outside of the container, no Git
may run in a copy after an agent had it.
"""

from __future__ import annotations

import os
import secrets
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections import defaultdict
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO
from uuid import UUID

from panestria.failure_log import report
from panestria.fsutil import LocalStateUnavailable, make_removable, private_dir, sync_folder, write_private
from panestria.kernel.errors import KernelDenied
from panestria.kernel.threads import ThreadRun

COPY_SECONDS = 600.0
CHECK_SECONDS = 10.0  # Of Git, while the owner waits.
NAMED = 20
_PARTIAL = (".partialclone", ".partialclonefilter", ".promisor")  # With any of them, Git loads what is missing.
# What Git says, and what the log says instead. Git also names files of the owner.
_CAUSES = (
    ("No space left on device", "the disk is full"),
    ("dubious ownership", "the folder belongs to another user"),
    ("unsafe repository", "the folder belongs to another user"),
    ("Permission denied", "a file cannot be read or written"),
    ("unable to write", "a file cannot be written, perhaps because the disk is full"),
    ("not appear to be a git repository", "it is not the top folder of a repository, or it cannot be read"),
    # Whatever the reason was. It does not have to be damaged.
    ("repository corruption", "Git could not read all of the repository"),
    ("is corrupt", "Git could not read all of the repository"),
    ("not our ref", "Git could not read all of the repository"),
)


class StepFailed(Exception):
    """Says which step and why, and never a path."""


class _NotUsable(Exception):
    """The project is not something that can be copied. Says why."""


@dataclass(frozen=True)
class Project:
    folder: str  # The real path, so that a project has one name.
    open_changes: tuple[str, ...] | None  # The first `NAMED` files that no copy has yet. None: not known.
    more_changes: bool = False


class ProjectCopies:
    """`root` is a folder for copies only."""

    def __init__(self, root: Path, *, seconds: float = COPY_SECONDS) -> None:
        self.root = self._root = root
        self._seconds = seconds
        self._busy: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)

    def alone(self, thread_id: str) -> threading.Lock:
        """For whoever reads the copy of this thread or deletes it, so that nobody does both at once."""
        return self._busy[str(UUID(thread_id))]

    def project(self, folder: str) -> Project:
        """The owner's folder, and what is not committed there. Refuses what cannot be copied."""
        try:
            private_dir(self._root)
        except (LocalStateUnavailable, OSError):
            raise KernelDenied("agent_state_not_private") from None
        with self.explained():
            try:
                path = os.path.expanduser(folder)
                if not os.path.isabs(path):
                    raise _NotUsable("it is not a whole path")
                path = os.path.realpath(path)
            except ValueError:
                raise _NotUsable("no file can have such a name") from None
            until = time.monotonic() + CHECK_SECONDS
            self.head(path, until)
        try:
            changes = self._changes(Path(path), until)
        except (StepFailed, OSError) as error:  # Not a reason against the thread.
            report("agent_changes_unknown", error, **({} if isinstance(error, OSError) else {"cause": str(error)}))
            return Project(path, None)
        return Project(path, tuple(changes[:NAMED]), len(changes) > NAMED)

    def place(self, run: ThreadRun) -> Path:
        """Where the copy of its thread belongs, whether it is there or not."""
        return self._root / str(UUID(run.thread_id)) / "project"

    def folder_of(self, run: ThreadRun) -> Path:
        """The folder that this run works in. The first run of a thread makes it, which can take minutes."""
        try:
            private_dir(self._root)
            folder = self.place(run)
            thread = folder.parent
            if not thread.exists() and run.vendor_thread_id is None:
                self._make(thread, run.folder)
            if not folder.is_dir():  # The conversation is about files that are gone. New ones would not fit to it.
                raise KernelDenied("agent_copy_missing")
            return folder
        except (LocalStateUnavailable, OSError):
            raise KernelDenied("agent_state_not_private") from None

    def parts(self, thread_id: str) -> list[Path]:
        """What there is of the copy of this thread, also of one that was not made or not deleted to the end."""
        name = str(UUID(thread_id))
        try:
            with os.scandir(self._root) as found:  # Who cannot look gets an error, and not that nothing is there.
                return [Path(one.path) for one in found if one.name == name or one.name.startswith(f".{name}-")]
        except FileNotFoundError:
            return []

    def delete(self, thread_id: str) -> None:
        """No program of this thread may run. After a crash in the middle, no half of a copy looks like a whole one."""
        with self.alone(thread_id):
            for path in self.parts(thread_id):
                if not path.name.startswith("."):
                    path = path.rename(self._root / f".{path.name}-{secrets.token_hex(4)}")
                    sync_folder(self._root)
                delete_whole(path)

    @contextmanager
    def explained(self, code: str = "agent_copy_failed", **about: str) -> Iterator[None]:
        """The owner gets a fixed reason, and the log says more."""
        try:
            yield
        except (_NotUsable, StepFailed, OSError) as error:
            cause = {} if isinstance(error, OSError) else {"cause": str(error)}
            report(code, error, **about, **cause)
            if isinstance(error, _NotUsable):
                raise KernelDenied("agent_project_not_usable") from None
            raise KernelDenied(code) from None

    def _make(self, thread: Path, project: str | None) -> None:
        for left in self._root.glob(f".{thread.name}-*"):  # Of a server that was killed.
            shutil.rmtree(left, ignore_errors=True)
        with self.explained(thread=thread.name):
            if project is None:
                raise _NotUsable("the thread has no project")
            self._copy(thread, project, time.monotonic() + self._seconds)

    def head(self, project: str, until: float) -> str:
        """The commit that is checked out there. It refuses everything that cannot be copied."""
        if Path(os.path.realpath(project)).is_relative_to(os.path.realpath(self._root)):  # An agent had it.
            raise _NotUsable("it belongs to the copies of the threads")
        if project.endswith("/.git"):  # It could be copied, but then one project would have two names.
            raise _NotUsable("it is the inside of a repository")
        # First, because an older Git loads what is missing: from the network, or with a program that is named there.
        settings = self.git(until, "config", "--list", "--name-only", at=Path(project), wrong=_NotUsable).splitlines()
        if any(name.endswith(_PARTIAL) for name in settings):
            raise _NotUsable("it is a partial clone")
        heads = self.git(until, "ls-remote", _exactly(project), "HEAD", wrong=_NotUsable)
        head = next((line.removesuffix("\tHEAD") for line in heads.splitlines() if line.endswith("\tHEAD")), "")
        if not head:
            raise _NotUsable("it has no commit")
        return head

    def _changes(self, project: Path, until: float) -> list[str]:
        """What the owner's own `git status` names, without starting a program that some settings name."""
        names = self._run(until, "git config", ("git", "config", "--list", "--name-only", "-z"), project, own=True)
        settings = ["core.fsmonitor="]
        for name in set(names.split("\0")):
            if name.endswith(_PARTIAL):  # Seen only now if the owner's home leads to it.
                raise StepFailed("it is a partial clone")
            if name.startswith("filter.") and name.endswith((".clean", ".process", ".required")):
                if "=" in name or "\ufffd" in name:  # The second stands for what is not UTF-8.
                    raise StepFailed("a filter has a name that cannot be switched off")
                settings.append(f"{name}=" + ("false" if name.endswith(".required") else ""))
        how = ("--porcelain", "-z", "--no-renames", "--untracked-files=normal", "--ignore-submodules=all")
        switched_off = (part for setting in settings for part in ("-c", setting))
        # Without the locks it does not write the index, which would also start a hook. In a submodule it would start
        # what the settings there name.
        argv = ("git", "--no-optional-locks", *switched_off, "status", *how)
        lines = self._run(until, "git status", argv, project, own=True).split("\0")
        return list(dict.fromkeys(line[3:] for line in lines if line))  # Deleted and new can be the same file.

    def _copy(self, thread: Path, project: str, until: float) -> None:
        """It is there as a whole or not at all."""
        head, branch = self.head(project, until), f"panestria/{thread.name[:8]}"
        with tempfile.TemporaryDirectory(prefix=f".{thread.name}-", dir=self._root) as new:
            folder = Path(new, "thread", "project")
            folder.parent.mkdir(mode=0o700)
            hashes = "sha256" if len(head) == 64 else "sha1"
            # Without a template, the copy has no hooks.
            self.git(until, "init", "-q", "--template=", "-b", "new", f"--object-format={hashes}", str(folder))
            # Not a clone, which keeps the source as its remote. The source can have a part of its history only.
            how = ("-q", "--no-tags", "--no-write-fetch-head", "--no-auto-maintenance", "--update-shallow")
            self.git(until, "fetch", *how, _exactly(project), f"HEAD:refs/heads/{branch}", at=folder)
            self.git(until, "checkout", "-q", branch, at=folder)
            commit = self.git(until, "rev-parse", "HEAD", at=folder)
            self._run(until, "sync", ("sync", "--file-system", str(folder)), self._root)
            # What the agent begins with. HEAD can have moved since the first question. It is kept outside of the copy,
            # because the agent can change everything in there.
            write_private(folder.parent / "commit", commit.encode())
            folder.parent.rename(thread)
            sync_folder(self._root)

    def git(
        self,
        until: float,
        step: str,
        *args: str,
        at: Path | None = None,
        wrong: type[Exception] = StepFailed,
        before: tuple[str, ...] = (),
        env: Mapping[str, str] | None = None,
        given: IO[bytes] | None = None,
        errors: str = "replace",
    ) -> str:
        """Runs in the folder ``at``. There, the log of Git would name the source. `before` stands before the step."""
        settings = () if at is None else ("-c", "core.logAllRefUpdates=false")
        argv = ("git", *settings, *before, step, *args)
        return self._run(until, f"git {step}", argv, at or self._root, wrong, env=env, given=given, errors=errors)

    def _run(
        self,
        until: float,
        step: str,
        argv: tuple[str, ...],
        folder: Path,
        wrong: type[Exception] = StepFailed,
        *,
        own: bool = False,
        env: Mapping[str, str] | None = None,
        given: IO[bytes] | None = None,
        errors: str = "replace",
    ) -> str:
        """Without a network. With `own`, Git has the settings of the owner and the computer, and otherwise not."""
        try:
            process = subprocess.Popen(
                argv,
                cwd=folder,
                env={
                    "PATH": "/usr/bin:/bin",
                    "LANG": "C.UTF-8",
                    "GIT_CEILING_DIRECTORIES": str(self._root.parent),  # The owner's home can be a repository too.
                    "GIT_ALLOW_PROTOCOL": "none" if own else "file",  # The question needs none.
                    **(self._own() if own else self._none()),
                    **(env or {}),
                },
                stdin=subprocess.DEVNULL if given is None else given,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,  # And no `encoding`, which would also change the line ends, also in names.
            )
        except OSError as error:
            if str(error.filename) == str(folder):
                raise wrong(f"{step} cannot start, because the folder is not there or is closed") from None
            if not isinstance(error, (FileNotFoundError, NotADirectoryError, PermissionError)):
                raise
            raise StepFailed(f"{step} cannot start, because {argv[0]} is not in /usr/bin or /bin") from None
        try:
            said, wrongly = process.communicate(timeout=max(0.0, until - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise StepFailed(f"{step} took too long") from None
        finally:
            if process.returncode is None:  # Its number is still its own, because nobody has waited for it.
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
        if process.returncode != 0:
            cause = next((cause for sign, cause in _CAUSES if sign in wrongly.decode("utf-8", "replace")), "")
            raise wrong(f"{step} ended with {process.returncode}" + (f", {cause}" if cause else ""))
        return said.decode("utf-8", errors)

    def _none(self) -> dict[str, str]:
        return {
            "HOME": str(self._root),  # Git gives up at a setting such as `~/hooks` if there is none.
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ATTR_NOSYSTEM": "1",
        }

    @staticmethod
    def _own() -> dict[str, str]:
        """Where the owner's Git finds its settings, for example the files that it ignores everywhere."""
        return {name: os.environ[name] for name in ("HOME", "XDG_CONFIG_HOME") if name in os.environ}


def delete_whole(path: Path) -> None:
    """Also what an agent has made read-only. A link goes, and what is behind it stays."""
    if path.is_symlink():
        path.unlink()
        return
    make_removable(path)
    shutil.rmtree(path)


def _exactly(project: str) -> str:
    """Without the dot, Git would also take a neighbour with the name `<project>.git`."""
    return f"{project}/."
