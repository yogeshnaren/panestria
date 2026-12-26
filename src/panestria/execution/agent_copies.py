"""The copy of the project that an agent thread works in. Every thread has one of its own, and keeps it.

The owner's folder is only read. The copy is a repository of its own with the history of the commit that is checked out
there. It does not know that folder: it has no remote and shares no object. What is not committed is not in it.

An agent can change everything in its copy, also the settings and hooks of its Git. So outside of the container, no Git
may run in a copy after an agent had it.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from uuid import UUID

from panestria.failure_log import report
from panestria.fsutil import LocalStateUnavailable, private_dir, sync_folder, write_private
from panestria.kernel.errors import KernelDenied
from panestria.kernel.threads import ThreadRun

COPY_SECONDS = 600.0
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


class _StepFailed(Exception):
    """Says which step and why, and never a path."""


class _NotUsable(Exception):
    """The project is not something that can be copied. Says why."""


class ProjectCopies:
    """`root` is a folder for copies only. `source` is the top folder of the owner's repository."""

    def __init__(self, root: Path, source: Path, *, seconds: float = COPY_SECONDS) -> None:
        self._root, self._source, self._seconds = root, source.absolute(), seconds

    def folder_of(self, run: ThreadRun) -> Path:
        """The folder that this run works in. The first run of a thread makes it, which can take minutes."""
        try:
            thread = private_dir(self._root) / str(UUID(run.thread_id))
            folder = thread / "project"
            if not thread.exists() and run.vendor_thread_id is None:
                self._make(thread)
            if not folder.is_dir():  # The conversation is about files that are gone. New ones would not fit to it.
                raise KernelDenied("agent_copy_missing")
            return folder
        except (LocalStateUnavailable, OSError):
            raise KernelDenied("agent_state_not_private") from None

    def _make(self, thread: Path) -> None:
        for left in self._root.glob(f".{thread.name}-*"):  # Of a server that was killed.
            shutil.rmtree(left, ignore_errors=True)
        try:
            self._copy(thread, time.monotonic() + self._seconds)
        except (_NotUsable, _StepFailed, OSError) as error:
            cause = {} if isinstance(error, OSError) else {"cause": str(error)}
            report("agent_copy_failed", error, thread=thread.name, **cause)
            if isinstance(error, _NotUsable):
                raise KernelDenied("agent_project_not_usable") from None
            raise KernelDenied("agent_copy_failed") from None

    def _copy(self, thread: Path, until: float) -> None:
        """It is there as a whole or not at all."""
        # First, because an older Git loads what is missing: from the network, or with a program that is named there.
        settings = self._git(until, "config", "--list", "--name-only", at=self._source, wrong=_NotUsable).splitlines()
        if any(name.endswith((".partialclone", ".promisor")) for name in settings):
            raise _NotUsable("it is a partial clone")
        # Without the dot, Git would also take a neighbour with the name `<source>.git`.
        source, branch = f"{self._source}/.", f"panestria/{thread.name[:8]}"
        heads = self._git(until, "ls-remote", source, "HEAD", wrong=_NotUsable)
        head = next((line.removesuffix("\tHEAD") for line in heads.splitlines() if line.endswith("\tHEAD")), "")
        if not head:
            raise _NotUsable("it has no commit")
        with tempfile.TemporaryDirectory(prefix=f".{thread.name}-", dir=self._root) as new:
            folder = Path(new, "thread", "project")
            folder.parent.mkdir(mode=0o700)
            hashes = "sha256" if len(head) == 64 else "sha1"
            # Without a template, the copy has no hooks.
            self._git(until, "init", "-q", "--template=", "-b", "new", f"--object-format={hashes}", str(folder))
            # Not a clone, which keeps the source as its remote. The source can have a part of its history only.
            how = ("-q", "--no-tags", "--no-write-fetch-head", "--no-auto-maintenance", "--update-shallow")
            self._git(until, "fetch", *how, source, f"HEAD:refs/heads/{branch}", at=folder)
            self._git(until, "checkout", "-q", branch, at=folder)
            commit = self._git(until, "rev-parse", "HEAD", at=folder)
            self._run(until, "sync", ("sync", "--file-system", str(folder)), self._root)
            # What the agent begins with. HEAD can have moved since the first question. It is kept outside of the copy,
            # because the agent can change everything in there.
            write_private(folder.parent / "commit", commit.encode())
            folder.parent.rename(thread)
            sync_folder(self._root)

    def _git(
        self, until: float, step: str, *args: str, at: Path | None = None, wrong: type[Exception] = _StepFailed
    ) -> str:
        """Runs in the folder ``at``. There, the log of Git would name the source."""
        settings = () if at is None else ("-c", "core.logAllRefUpdates=false")
        return self._run(until, f"git {step}", ("git", *settings, step, *args), at or self._root, wrong)

    def _run(
        self, until: float, step: str, argv: tuple[str, ...], folder: Path, wrong: type[Exception] = _StepFailed
    ) -> str:
        """Without the settings of the owner and the computer, and without a network."""
        try:
            process = subprocess.Popen(
                argv,
                cwd=folder,
                env={
                    "HOME": str(self._root),  # Git gives up at a setting such as `~/hooks` if there is none.
                    "PATH": "/usr/bin:/bin",
                    "LANG": "C.UTF-8",
                    "GIT_CONFIG_GLOBAL": "/dev/null",
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_ATTR_NOSYSTEM": "1",
                    "GIT_CEILING_DIRECTORIES": str(self._root.parent),  # The owner's home can be a repository too.
                    "GIT_ALLOW_PROTOCOL": "file",
                },
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                encoding="utf-8",
                errors="replace",
                start_new_session=True,
            )
        except (FileNotFoundError, NotADirectoryError, PermissionError) as error:
            if error.filename != argv[0]:
                raise wrong(f"{step} cannot start, because the folder is not there or is closed") from None
            raise _StepFailed(f"{step} cannot start, because {argv[0]} is not in /usr/bin or /bin") from None
        try:
            said, wrongly = process.communicate(timeout=max(0.0, until - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise _StepFailed(f"{step} took too long") from None
        finally:
            if process.returncode is None:  # Its number is still its own, because nobody has waited for it.
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
        if process.returncode != 0:
            cause = next((cause for sign, cause in _CAUSES if sign in wrongly), "")
            raise wrong(f"{step} ended with {process.returncode}" + (f", {cause}" if cause else ""))
        return said
