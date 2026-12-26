"""The copy of the project that an agent thread works in. Every thread has one of its own, and keeps it.

The owner's folder is only read. The copy is a complete repository with the history of the commit that is checked out
there. It has no link to that folder: no remote, no shared object, no path. What is not committed is not in it.

An agent can change everything in its copy, also the settings and hooks of its Git. So outside of the container, no Git
may run in a copy after an agent had it.
"""

from __future__ import annotations

import logging
import os
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from uuid import UUID

from panestria.fsutil import LocalStateUnavailable, private_dir, write_private
from panestria.kernel.errors import KernelDenied
from panestria.kernel.threads import ThreadRun

_LOG = logging.getLogger("panestria.agents")
COPY_SECONDS = 600.0
_STEPS = ("ls-remote", "init", "fetch", "checkout", "rev-parse")


class _GitFailed(Exception):
    """Says which step, and never a path."""


class ProjectCopies:
    """`root` is a folder for copies only. `source` is the top folder of the owner's repository."""

    def __init__(self, root: Path, source: Path, *, seconds: float = COPY_SECONDS) -> None:
        self._root, self._source, self._seconds = root, source, seconds

    def folder_of(self, run: ThreadRun) -> Path:
        """The folder that this run works in. The first run of a thread makes it, which can take minutes."""
        try:
            private_dir(self._root)
        except (LocalStateUnavailable, OSError):
            raise KernelDenied("agent_state_not_private") from None
        thread = self._root / str(UUID(run.thread_id))
        folder = thread / "project"
        if not thread.exists() and run.vendor_thread_id is None:
            self._make(thread)
        if not folder.is_dir():  # The conversation is about files that are gone. New ones would not fit to it.
            raise KernelDenied("agent_copy_missing")
        return folder

    def _make(self, thread: Path) -> None:
        for left in self._root.glob(f".{thread.name}-*"):  # Of a server that was killed.
            shutil.rmtree(left, ignore_errors=True)
        try:
            self._copy(thread, time.monotonic() + self._seconds)
        except (_GitFailed, OSError) as error:  # For example a full disk.
            _LOG.warning("No copy for %s: %s", thread.name, error.strerror if isinstance(error, OSError) else error)
            raise KernelDenied("agent_copy_failed") from None

    def _copy(self, thread: Path, until: float) -> None:
        """It is there as a whole or not at all."""
        source, branch = str(self._source), f"panestria/{thread.name[:8]}"
        try:
            head = self._git(until, "ls-remote", source, "HEAD").partition("\t")[0]
        except _GitFailed:
            head = ""
        if not head:
            raise KernelDenied("agent_project_not_usable")
        with tempfile.TemporaryDirectory(prefix=f".{thread.name}-", dir=self._root) as new:
            folder = Path(new, "thread", "project")
            folder.parent.mkdir(mode=0o700)
            hashes = "sha256" if len(head) == 64 else "sha1"
            # Without a template, the copy has no hooks.
            self._git(until, "init", "-q", "--template=", "-b", "new", f"--object-format={hashes}", str(folder))
            here = ("-C", str(folder), "-c", "core.logAllRefUpdates=false")  # That log would name the source.
            # Not a clone, which keeps the source as its remote. The source can have a part of its history only.
            quiet = ("-q", "--no-tags", "--no-write-fetch-head", "--no-auto-maintenance", "--update-shallow")
            self._git(until, *here, "fetch", *quiet, source, f"HEAD:refs/heads/{branch}")
            self._git(until, *here, "checkout", "-q", branch)
            # What the agent begins with. HEAD can have moved since the first question. It is kept outside of the copy,
            # because the agent can change everything in there.
            write_private(folder.parent / "commit", self._git(until, *here, "rev-parse", "HEAD").encode())
            folder.parent.rename(thread)

    def _git(self, until: float, *args: str) -> str:
        """It knows no settings of the owner or the computer, and no network."""
        process = subprocess.Popen(
            ("git", *args),
            env={  # Without HOME there are also no attributes of the owner.
                "PATH": "/usr/bin:/bin",
                "LANG": "C.UTF-8",
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_ATTR_NOSYSTEM": "1",
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_ALLOW_PROTOCOL": "file",  # An older Git would load what the source lacks.
            },
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,  # It can name files of the owner.
            text=True,
            start_new_session=True,
        )
        what = next(arg for arg in args if arg in _STEPS)
        try:
            said, _ = process.communicate(timeout=max(0.0, until - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise _GitFailed(f"git {what} took too long") from None
        finally:
            if process.returncode is None:  # Its number is still its own, because nobody has waited for it.
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
        if process.returncode != 0:
            raise _GitFailed(f"git {what} ended with {process.returncode}")
        return said
