"""What an agent changed in its copy of the project, and a branch with it in the owner's repository.

No Git runs in the copy, because the agent can have changed its settings and hooks. Panestria reads the files there by
itself, without following a link, and puts what differs into a folder of its own. There, Git makes one commit from it,
in a repository that has no settings of the agent or the owner. It borrows the owner's objects and writes none there.

The owner's repository gets that commit and one new branch, only when the owner asks for it. No branch that is there
changes, and no file in the owner's folder.
"""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
import time
from collections.abc import Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Literal
from uuid import UUID

from panestria.contracts.private_paths import folded_name
from panestria.execution.agent_copies import ProjectCopies, StepFailed
from panestria.fsutil import LocalStateUnavailable, private_dir
from panestria.kernel.errors import KernelDenied

SECONDS = 120.0
ENTRIES = 1_000_000  # Also what Git ignores, such as the packages of a big project.
DEPTH = 100  # Of folders. One file is open for each.
CHANGED = 10_000  # Files, and the bytes of all of them.
CHANGED_BYTES = 256 * 1024 * 1024
SHOWN = 200  # Files with their text, and the characters of one and of all of them.
SHOWN_CHARS = 50_000
ALL_CHARS = 400_000
LEFT_OUT = 20
_RULES = (".gitignore", ".gitattributes")
_NAME = "Panestria"
_MAIL = "panestria@localhost"
_MADE_BY = {
    "GIT_AUTHOR_NAME": _NAME,
    "GIT_AUTHOR_EMAIL": _MAIL,
    "GIT_COMMITTER_NAME": _NAME,
    "GIT_COMMITTER_EMAIL": _MAIL,
}

type Kind = Literal["ADDED", "CHANGED", "DELETED"]


@dataclass(frozen=True)
class ChangedFile:
    path: str
    kind: Kind
    link: bool  # It is a link now, and its text is where it leads.
    runs: bool  # The agent made a program of it: it may be executed now, and could not before.
    added: int | None  # Lines. None: not text.
    removed: int | None
    text: str | None  # The difference. None: too long, or not looked at.


@dataclass(frozen=True)
class Changes:
    tree: str  # Names exactly these contents. Whoever takes them over says it again.
    files: tuple[ChangedFile, ...]  # The first `SHOWN`.
    count: int
    left_out: tuple[str, ...]  # The first `LEFT_OUT` of what cannot be taken over.
    more_left_out: bool


@dataclass(frozen=True)
class Taken:
    branch: str
    commit: str


@dataclass(frozen=True)
class _Entry:
    mode: str
    name: str  # Of the object.


@dataclass
class _Work:
    """One commit in the making."""

    thread: str
    project: Path  # The owner's.
    base: str
    git_dir: Path
    stage: Path
    until: float
    tree: str = ""


class _Left(Exception):
    pass


class AgentResults:
    def __init__(self, copies: ProjectCopies, *, seconds: float = SECONDS) -> None:
        self._copies, self._seconds = copies, seconds

    def changes(self, thread_id: str, project: str) -> Changes:
        """It can be asked while the agent works. Then a file can be half written."""
        with self._work(thread_id, project) as work:
            left_out = self._collect(work)
            files = self._differences(work)
            return Changes(work.tree, *files, tuple(left_out[:LEFT_OUT]), len(left_out) > LEFT_OUT)

    def take(self, thread_id: str, project: str, tree: str, message: str) -> Taken:
        """A new branch in the owner's repository with exactly what the owner has seen as `tree`.

        The same again gives the branch that is there.
        """
        with self._work(thread_id, project) as work:
            self._collect(work)
            if work.tree != tree:
                raise KernelDenied("agent_changes_moved")
            if work.tree == self._git(work, "rev-parse", f"{work.base}^{{tree}}").strip():
                raise KernelDenied("agent_changes_none")
            name = f"panestria/{work.thread[:8]}"
            there = dict(
                line.split(" ", 1)[::-1]
                for line in self._owners(
                    work, "for-each-ref", "--format=%(objectname) %(refname:lstrip=2)", "refs/heads/panestria"
                ).splitlines()
            )
            number = 1
            while (branch := name if number == 1 else f"{name}-{number}") in there:
                about = self._owners(work, "rev-parse", f"{there[branch]}^{{tree}}", f"{there[branch]}^@")
                if about.split() == [work.tree, work.base]:
                    return Taken(branch, there[branch])
                number += 1
            with tempfile.TemporaryFile(dir=work.stage.parent) as text:
                text.write(message.encode())
                text.seek(0)
                commit = self._git(work, "commit-tree", work.tree, "-p", work.base, given=text, env=_MADE_BY).strip()
            with self._copies.explained("agent_branch_not_made", thread=work.thread):
                self._hand_over(work, commit)
                # Only a name that is new. The zeros say so to Git, for the case that somebody else was faster.
                self._owners(work, "update-ref", f"refs/heads/{branch}", commit, "0" * len(commit))
            return Taken(branch, commit)

    @contextmanager
    def _work(self, thread_id: str, project: str) -> Iterator[_Work]:
        thread, until = str(UUID(thread_id)), time.monotonic() + self._seconds
        copy = self._copies.root / thread
        try:
            private_dir(self._copies.root)
        except (LocalStateUnavailable, OSError):
            raise KernelDenied("agent_state_not_private") from None
        if not (copy / "project").is_dir():
            raise KernelDenied("agent_copy_missing")
        # The name is one that deleting the files of the thread knows, for the case that the server is killed.
        with (
            self._copies.explained("agent_changes_not_read", thread=thread),
            tempfile.TemporaryDirectory(prefix=f".{thread}-", dir=self._copies.root) as folder,
        ):
            base = (copy / "commit").read_text().strip()
            work = _Work(thread, Path(project), base, Path(folder, "git"), Path(folder, "stage"), until)
            self._prepare(work)
            yield work

    def _prepare(self, work: _Work) -> None:
        """An empty repository that finds the objects of the owner's."""
        self._copies.head(str(work.project), work.until)  # It must still be a project that can be copied.
        try:
            self._owners(work, "cat-file", "-e", f"{work.base}^{{commit}}")
        except StepFailed:
            raise KernelDenied("agent_base_gone") from None
        objects = self._owners(work, "rev-parse", "--path-format=absolute", "--git-path", "objects").removesuffix("\n")
        if "\n" in objects:
            raise StepFailed("the path of the repository has a line break")
        work.stage.mkdir(mode=0o700)
        hashes = "sha256" if len(work.base) == 64 else "sha1"
        self._copies.git(
            work.until, "init", "-q", "--bare", "--template=", f"--object-format={hashes}", str(work.git_dir)
        )
        (work.git_dir / "objects" / "info").mkdir(exist_ok=True)
        (work.git_dir / "objects" / "info" / "alternates").write_bytes(os.fsencode(objects) + b"\n")

    def _owners(self, work: _Work, step: str, *args: str, given: IO[bytes] | None = None) -> str:
        """In the owner's repository. Its settings count, but none of the programs that they name starts."""
        quiet = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=")
        return self._copies.git(work.until, step, *args, at=work.project, before=quiet, given=given)

    def _git(
        self,
        work: _Work,
        step: str,
        *args: str,
        given: IO[bytes] | None = None,
        env: Mapping[str, str] | None = None,
        files: bool = False,
    ) -> str:
        """With `files`, Git sees the folder with the changes, and also the rules in there that the agent wrote."""
        where: tuple[str, ...] = (f"--git-dir={work.git_dir}",)
        if files:
            # A name that is `.git` for a Mac or for Windows is an error everywhere.
            names = ("-c", "core.protectHFS=true", "-c", "core.protectNTFS=true", "-c", "core.bare=false")
            where = (*where, f"--work-tree={work.stage}", *names)
        return self._copies.git(work.until, step, *args, at=work.stage, before=where, given=given, env=env)

    def _collect(self, work: _Work) -> list[str]:
        """Makes the tree with what the agent has now. Returns what is not in it."""
        base = {
            path: _Entry(about.split(" ")[0], about.split(" ")[2])
            for about, path in (
                line.split("\t", 1) for line in self._git(work, "ls-tree", "-r", "-z", work.base).split("\0") if line
            )
        }
        copy = _Copy(self._copies.root / work.thread / "project", base, work)
        found = copy.names()
        new = [path for path in found if path not in base]
        ignored = set(self._named(work, new, "check-ignore", "-z", "--stdin", "--no-index"))
        changed = copy.stage(found - ignored)
        # First what is gone, because a folder can be where a file was.
        gone = [path for path, entry in base.items() if path not in found and entry.mode != "160000"]
        gone = [path for path in gone if not copy.unclear(path)]
        self._git(work, "read-tree", work.base)
        self._named(work, gone, "update-index", "-z", "--force-remove", "--stdin")
        self._named(work, changed, "update-index", "-z", "--add", "--replace", "--stdin")
        # A name that another system takes for `.git` is left out by Git, which says so only in a warning.
        there = set(self._git(work, "ls-files", "-z").split("\0"))
        work.tree = self._git(work, "write-tree").strip()
        return sorted(copy.left_out.union(path for path in changed if path not in there))

    def _named(self, work: _Work, paths: Iterable[str], step: str, *args: str) -> list[str]:
        """Runs a step for these files, and returns those that it names."""
        names = b"".join(path.encode() + b"\0" for path in paths)
        if not names:
            return []
        with tempfile.TemporaryFile(dir=work.stage.parent) as file:
            file.write(names)
            file.seek(0)
            try:
                said = self._git(work, step, *args, given=file, files=True)
            except StepFailed as error:
                if step == "check-ignore" and str(error).endswith("ended with 1"):  # None of them is ignored.
                    return []
                raise
        return [name for name in said.split("\0") if name]

    def _differences(self, work: _Work) -> tuple[tuple[ChangedFile, ...], int]:
        """Without the rules of the agent. With them, it could say that a text is none, and nobody would see it."""
        raw = self._git(work, "diff-tree", "-r", "-z", "--no-renames", "--raw", work.base, work.tree).split("\0")
        lines = self._git(work, "diff-tree", "-r", "-z", "--no-renames", "--numstat", work.base, work.tree).split("\0")
        counts = {path: (one, two) for one, two, path in (line.split("\t", 2) for line in lines if line)}
        files, room = [], ALL_CHARS
        pairs = list(zip(raw[0::2], raw[1::2], strict=False))
        for about, path in pairs[:SHOWN]:
            before, now, _, _, how = about.removeprefix(":").split(" ")
            added, removed = (None if count == "-" else int(count) for count in counts[path])
            text = None
            if added is not None and room:
                patch = ("-p", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames")
                text = self._git(work, "diff-tree", *patch, work.base, work.tree, "--", f":(literal,top){path}")
                if len(text) > min(room, SHOWN_CHARS):
                    text = None
                else:
                    room -= len(text)
            kind: Kind = "ADDED" if how == "A" else "DELETED" if how == "D" else "CHANGED"
            runs = now == "100755" and before != "100755"
            files.append(ChangedFile(path, kind, now == "120000", runs, added, removed, text))
        return tuple(files), len(pairs)

    def _hand_over(self, work: _Work, commit: str) -> None:
        """The new objects for the owner's repository. Git looks at all of them before the first one goes there."""
        with tempfile.TemporaryFile(dir=work.stage.parent) as wanted:
            wanted.write(f"{commit}\n^{work.base}\n".encode())
            wanted.seek(0)
            pack = work.stage.parent / "new"
            name = self._git(work, "pack-objects", "-q", "--revs", str(pack), given=wanted).strip()
        file = f"{pack}-{name}.pack"
        self._git(work, "index-pack", "--strict", "-o", f"{pack}.idx", file)
        with open(file, "rb") as source:
            self._owners(work, "unpack-objects", "-q", given=source)


class _Copy:
    """Reads the copy of the agent, which can change it at the same time and put a link anywhere."""

    def __init__(self, folder: Path, base: Mapping[str, _Entry], work: _Work) -> None:
        self._folder, self._base, self._work = folder, base, work
        self._own = {path for path, entry in base.items() if entry.mode == "160000"}  # Repositories in the project.
        self.left_out: set[str] = set()

    def names(self) -> set[str]:
        """All files and links. It also copies the rules that say what Git ignores."""
        found: set[str] = set()
        seen = 0
        for inside, folders, files, at in self._walk():
            seen += len(folders) + len(files)
            if seen > ENTRIES:
                raise KernelDenied("agent_changes_too_large")
            for name in files:
                path = inside + name
                mode = os.stat(name, dir_fd=at, follow_symlinks=False).st_mode
                if folded_name(name) == ".git" or not _is_text(path) or not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
                    self._leave(path)
                    continue
                found.add(path)
                if name in _RULES and stat.S_ISREG(mode):
                    with suppress(_Left):  # `stage` says so.
                        self._copy(path, name, at)
        return found

    def stage(self, wanted: Collection[str]) -> list[str]:
        """Copies what is not the same as in the commit, and returns it."""
        changed, room = [], CHANGED_BYTES
        for inside, _, files, at in self._walk():
            for name in files:
                if (path := inside + name) not in wanted:
                    continue
                try:
                    size = self._copy(path, name, at, compare=True)
                except _Left:
                    self._leave(path)
                    continue
                if size is None:
                    continue
                changed.append(path)
                room -= size
                if len(changed) > CHANGED or room < 0:
                    raise KernelDenied("agent_changes_too_large")
        return changed

    def unclear(self, path: str) -> bool:
        """It was left out, or its folder was. Then nobody may say that the agent deleted it."""
        return any(path == one or path.startswith(one + "/") for one in self.left_out)

    def _leave(self, path: str) -> None:
        self.left_out.add(path.encode("utf-8", "replace").decode())

    def _walk(self) -> Iterator[tuple[str, list[str], list[str], int]]:
        """Folders come as open ones, so that none can become a link in between."""

        def fail(error: OSError) -> None:
            raise error

        for path, folders, files, at in os.fwalk(self._folder, onerror=fail, follow_symlinks=False):
            if time.monotonic() > self._work.until:
                raise StepFailed("reading the copy took too long")
            inside = "" if path == str(self._folder) else os.path.relpath(path, self._folder) + "/"
            for name in list(folders):
                one = inside + name
                if stat.S_ISLNK(os.stat(name, dir_fd=at, follow_symlinks=False).st_mode):
                    folders.remove(name)
                    files.append(name)
                elif one in self._own or (not inside and name == ".git"):
                    folders.remove(name)
                elif folded_name(name) == ".git" or not _is_text(one) or one.count("/") >= DEPTH or _has_git(name, at):
                    folders.remove(name)
                    self._leave(one)
            yield inside, folders, files, at

    def _copy(self, path: str, name: str, at: int, *, compare: bool = False) -> int | None:
        """Into the folder for Git. With `compare` only if it differs from the commit. Returns its size then."""
        target, entry = self._work.stage / path, self._base.get(path)
        if stat.S_ISLNK(os.stat(name, dir_fd=at, follow_symlinks=False).st_mode):
            leads = os.readlink(name, dir_fd=at)
            if entry == _Entry("120000", self._hash(os.fsencode(leads))):
                return None
            target.parent.mkdir(parents=True, exist_ok=True)
            target.unlink(missing_ok=True)
            os.symlink(leads, target)
            return len(os.fsencode(leads))
        try:  # It must not wait for a pipe that was put there just now.
            file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=at)
        except PermissionError:
            raise _Left from None
        with open(file, "rb") as source:
            about = os.fstat(file)
            if not stat.S_ISREG(about.st_mode):
                raise _Left
            if about.st_size > CHANGED_BYTES:
                if entry is None or compare:
                    raise KernelDenied("agent_changes_too_large")
            content = source.read(CHANGED_BYTES + 1)
        if len(content) > CHANGED_BYTES:
            raise KernelDenied("agent_changes_too_large")
        mode = "100755" if about.st_mode & 0o100 else "100644"
        if compare and entry == _Entry(mode, self._hash(content)):
            return None
        target.parent.mkdir(parents=True, exist_ok=True)
        target.unlink(missing_ok=True)
        target.write_bytes(content)
        target.chmod(0o700 if mode == "100755" else 0o600)
        return len(content)

    def _hash(self, content: bytes) -> str:
        """The name that Git gives to these bytes."""
        made = hashlib.sha256() if len(self._work.base) == 64 else hashlib.sha1(usedforsecurity=False)
        made.update(b"blob %d\0" % len(content))
        made.update(content)
        return made.hexdigest()


def _has_git(name: str, at: int) -> bool:
    try:
        os.stat(f"{name}/.git", dir_fd=at, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _is_text(path: str) -> bool:
    try:
        path.encode()
    except UnicodeEncodeError:
        return False
    return True
