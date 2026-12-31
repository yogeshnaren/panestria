"""What an agent changed in its copy of the project, and a branch with it in the owner's repository.

No Git runs in the copy, because the agent can have changed its settings and hooks. Panestria reads the files there by
itself, without following a link, and puts what differs into a folder of its own. There, Git makes one commit from it,
in a repository that has no settings of the agent or the owner. It borrows the owner's objects and writes none there.

The owner's repository gets that commit and one new branch, only when the owner asks for it. No branch that is there
changes, and no file in the owner's folder.
"""

from __future__ import annotations

import codecs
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
from panestria.contracts.threads import ChangedFile, Changes, TakenChanges
from panestria.execution.agent_copies import ProjectCopies, StepFailed
from panestria.fsutil import LocalStateUnavailable, private_dir
from panestria.kernel.errors import KernelDenied

SECONDS = 120.0
ENTRIES = 1_000_000  # Also what Git ignores, such as the packages of a big project.
DEPTH = 100  # Of folders. One file is open for each.
PATH_BYTES = 3000  # The system takes 4096, and the folder for Git comes before it.
CHANGED = 10_000  # Files, and the bytes of all of them, as they are in the copy.
CHANGED_BYTES = 256 * 1024 * 1024
RULES_BYTES = 1024 * 1024  # Of one `.gitignore` or `.gitattributes`. A bigger one does not count and is left out.
TEXT_BYTES = 1024 * 1024  # Git needs up to 60 times as much memory to compare a text.
SHOWN = 200  # Files with their text, and the characters of one and of all of them.
SHOWN_CHARS = 50_000
ALL_CHARS = 400_000
LEFT_OUT = 20
_RULES = (".gitignore", ".gitattributes")
_ANY = "surrogateescape"  # As Python does for the names of files, so that no name is lost.
_NAME = "Panestria"
_MAIL = "panestria@localhost"
_MADE_BY = {
    "GIT_AUTHOR_NAME": _NAME,
    "GIT_AUTHOR_EMAIL": _MAIL,
    "GIT_COMMITTER_NAME": _NAME,
    "GIT_COMMITTER_EMAIL": _MAIL,
}


@dataclass(frozen=True)
class _Entry:
    mode: str
    name: str  # Of the object.
    size: int


_IS: Mapping[str, Literal["NONE", "PROGRAM", "LINK", "REPOSITORY"]] = {
    "000000": "NONE",
    "100755": "PROGRAM",
    "120000": "LINK",
    "160000": "REPOSITORY",
}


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
            files, count = self._differences(work)
            branch, commit = self._branch(work)
            return Changes(
                thread_id=work.thread,
                tree=work.tree,
                files=files,
                count=count,
                left_out=tuple(left_out[:LEFT_OUT]),
                more_left_out=len(left_out) > LEFT_OUT,
                branch=branch if commit else None,
            )

    def take(self, thread_id: str, project: str, tree: str, message: str) -> TakenChanges:
        """A new branch in the owner's repository with exactly what the owner has seen as `tree`.

        The same again gives the branch that is there.
        """
        with self._work(thread_id, project) as work:
            self._collect(work)
            if work.tree != tree:
                raise KernelDenied("agent_changes_moved")
            if work.tree == self._git(work, "rev-parse", f"{work.base}^{{tree}}").strip():
                raise KernelDenied("agent_changes_none")
            branch, commit = self._branch(work)
            if commit:
                return TakenChanges(thread_id=work.thread, branch=branch, commit=commit)
            with tempfile.TemporaryFile(dir=work.stage.parent) as text:
                text.write(message.replace("\0", "").encode("utf-8", "replace"))
                text.seek(0)
                commit = self._git(work, "commit-tree", work.tree, "-p", work.base, given=text, env=_MADE_BY).strip()
            with self._copies.explained("agent_branch_not_made", thread=work.thread):
                self._hand_over(work, commit)
                # Only a name that is new. The zeros say so to Git, for the case that somebody else was faster.
                self._owners(work, "update-ref", f"refs/heads/{branch}", commit, "0" * len(commit))
            return TakenChanges(thread_id=work.thread, branch=branch, commit=commit)

    def _branch(self, work: _Work) -> tuple[str, str]:
        """The branch that has these contents already, with its commit. Or a name that is free, with none."""
        format = "--format=%(objectname) %(refname:lstrip=2)"
        lines = self._owners(work, "for-each-ref", format, "refs/heads/panestria").split("\n")
        there = {branch: commit for commit, branch in (line.split(" ", 1) for line in lines if line)}
        name = branch = f"panestria/{work.thread[:8]}"
        number = 1
        while commit := there.get(branch):
            about = self._owners(work, "rev-parse", f"{commit}^{{tree}}", f"{commit}^@")
            if about.split() == [work.tree, work.base]:
                return branch, commit
            number += 1
            branch = f"{name}-{number}"
        return branch, ""

    @contextmanager
    def _work(self, thread_id: str, project: str) -> Iterator[_Work]:
        thread = str(UUID(thread_id))
        copy = self._copies.root / thread
        try:
            private_dir(self._copies.root)
        except (LocalStateUnavailable, OSError):
            raise KernelDenied("agent_state_not_private") from None
        # The name is one that deleting the files of the thread knows, for the case that the server is killed.
        with (
            self._copies.alone(thread),
            self._copies.explained("agent_changes_not_read", thread=thread),
            tempfile.TemporaryDirectory(prefix=f".{thread}-", dir=self._copies.root) as folder,
        ):
            if not (copy / "project").is_dir():
                raise KernelDenied("agent_copy_missing")
            base = (copy / "commit").read_text().strip()
            until = time.monotonic() + self._seconds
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
        return self._copies.git(work.until, step, *args, at=work.project, before=quiet, given=given, errors=_ANY)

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
        where: tuple[str, ...] = (f"--git-dir={work.git_dir}", "-c", f"core.bigFileThreshold={TEXT_BYTES}")
        if files:
            # A name that is `.git` for a Mac or for Windows is an error everywhere.
            names = ("-c", "core.protectHFS=true", "-c", "core.protectNTFS=true", "-c", "core.bare=false")
            where = (*where, f"--work-tree={work.stage}", *names)
        return self._copies.git(work.until, step, *args, at=work.stage, before=where, given=given, env=env, errors=_ANY)

    def _collect(self, work: _Work) -> list[str]:
        """Makes the tree with what the agent has now. Returns what is not in it."""
        base = {}
        for line in filter(None, self._git(work, "ls-tree", "-r", "-l", "-z", work.base).split("\0")):
            about, path = line.split("\t", 1)
            mode, _, name, size = about.split()
            base[path] = _Entry(mode, name, 0 if size == "-" else int(size))
        copy = _Copy(self._copies.root / work.thread / "project", base, work)
        found = copy.names()
        # A folder has a slash at its end, because some rules are for folders only.
        known = {folder for path in base for folder in (path, f"{path}/", *_folders(path))}
        ignored = self._ignored(work, [path for path in (*found, *copy.left_out) if path not in known])
        changed = copy.stage(found - ignored)
        # First what is gone, because a folder can be where a file was.
        gone = [path for path in base if path not in found and not copy.unclear(path)]
        self._git(work, "read-tree", work.base)
        self._named(work, gone, "update-index", "-z", "--force-remove", "--stdin")
        self._named(work, changed, "update-index", "-z", "--add", "--stdin")
        # A name that another system takes for `.git` is left out by Git, which says so only in a warning.
        there = set(self._git(work, "ls-files", "-z").split("\0"))
        work.tree = self._git(work, "write-tree").strip()
        left_out = (copy.left_out - ignored).union(path for path in changed if path not in there)
        return sorted({_shown(path.rstrip("/")) for path in left_out})

    def _ignored(self, work: _Work, paths: list[str]) -> set[str]:
        """Which of them the rules ignore. Without the dot, Git would take a name such as `:!a` for a pattern."""
        try:
            said = self._named(work, (f"./{path}" for path in paths), "check-ignore", "-z", "--stdin")
        except StepFailed as error:
            if str(error).endswith("ended with 1"):  # None of them.
                return set()
            raise
        return {path.removeprefix("./") for path in said}

    def _named(self, work: _Work, paths: Iterable[str], step: str, *args: str) -> list[str]:
        """Runs a step for these files, and returns those that it names."""
        names = b"".join(os.fsencode(path) + b"\0" for path in paths)
        if not names:
            return []
        with tempfile.TemporaryFile(dir=work.stage.parent) as file:
            file.write(names)
            file.seek(0)
            return [name for name in self._git(work, step, *args, given=file, files=True).split("\0") if name]

    def _differences(self, work: _Work) -> tuple[tuple[ChangedFile, ...], int]:
        """Without the rules of the agent. With them, it could say that a text is none, and nobody would see it."""
        raw = self._git(work, "diff-tree", "-r", "-z", "--no-renames", "--raw", work.base, work.tree).split("\0")
        lines = self._git(work, "diff-tree", "-r", "-z", "--no-renames", "--numstat", work.base, work.tree).split("\0")
        counts = {path: (one, two) for one, two, path in (line.split("\t", 2) for line in lines if line)}
        pairs = list(zip(raw[0::2], raw[1::2], strict=False))
        if len(pairs) > CHANGED:
            raise KernelDenied("agent_changes_too_large")
        files = []
        for about, path in pairs[:SHOWN]:
            was, now, _, _, how = about.removeprefix(":").split(" ")
            added, removed = (None if count == "-" else int(count) for count in counts[path])
            files.append(
                ChangedFile(
                    path=_shown(path),
                    kind="ADDED" if how == "A" else "DELETED" if how == "D" else "CHANGED",
                    was=_IS.get(was, "FILE"),
                    is_now=_IS.get(now, "FILE"),
                    added=added,
                    removed=removed,
                    text=None,
                    unseen="NO_TEXT",
                )
            )
        # The small ones first. Otherwise an agent could use up the room with long texts, and nobody saw a short one.
        room = ALL_CHARS
        for number in sorted(range(len(files)), key=lambda one: (files[one].added or 0) + (files[one].removed or 0)):
            if files[number].added is None:
                continue
            patch = ("-p", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames")
            where = f":(literal){pairs[number][1]}"
            text = _shown(self._git(work, "diff-tree", *patch, work.base, work.tree, "--", where)) if room else None
            if text is None or room < len(text) <= SHOWN_CHARS:
                files[number] = files[number].model_copy(update={"unseen": "TOGETHER"})
            elif len(text) > SHOWN_CHARS:
                files[number] = files[number].model_copy(update={"unseen": "LONG"})
            else:
                files[number] = files[number].model_copy(update={"text": text, "unseen": None})
                room -= len(text)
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
        self.repositories = {path for path, entry in base.items() if entry.mode == "160000"}  # In the project.
        self._empty: set[str] = set()  # Of these repositories, as they were in the beginning.
        self.left_out: set[str] = set()  # A folder ends with a slash.
        self._room = CHANGED_BYTES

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
                if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)) or not _usual(path):
                    self.left_out.add(path)
                    continue
                found.add(path)
                if name in _RULES and stat.S_ISREG(mode):
                    with suppress(_Left):  # `stage` says so.
                        self._copy(path, name, at, RULES_BYTES)
        for path in self.repositories - found:
            replaced = any(folder.rstrip("/") in found for folder in _folders(path))  # By a file. Then it is deleted.
            if path not in self._empty and not replaced:
                self.left_out.add(f"{path}/")
        return found

    def stage(self, wanted: Collection[str]) -> list[str]:
        """Copies what is not the same as in the commit, and returns it."""
        changed, new = [], 0
        for inside, _, files, at in self._walk():
            for name in files:
                if (path := inside + name) not in wanted:
                    continue
                try:
                    if not self._differs(path, name, at):
                        continue
                    self._copy(path, name, at, RULES_BYTES if name in _RULES else None)
                    changed.append(path)
                    new += path not in self._base
                    if new > CHANGED:  # Whether the others are changes is only known when Git has seen them.
                        raise KernelDenied("agent_changes_too_large")
                except _Left:
                    self.left_out.add(path)
        return changed

    def unclear(self, path: str) -> bool:
        """It was left out, or its folder was. Then nobody may say that the agent deleted it."""
        return path in self._empty or any(one in self.left_out for one in (path, f"{path}/", *_folders(path)))

    def _walk(self) -> Iterator[tuple[str, list[str], list[str], int]]:
        """Folders come as open ones, so that none can become a link in between."""

        def fail(error: OSError) -> None:
            raise error

        for path, folders, files, at in os.fwalk(self._folder, onerror=fail, follow_symlinks=False):
            self._in_time()
            inside = "" if path == str(self._folder) else os.path.relpath(path, self._folder) + "/"
            for name in list(folders):
                one = inside + name
                if stat.S_ISLNK(os.stat(name, dir_fd=at, follow_symlinks=False).st_mode):
                    folders.remove(name)
                    files.append(name)
                elif not inside and name == ".git":
                    folders.remove(name)
                elif one in self.repositories:
                    folders.remove(name)  # Its own files are not in the copy, and the project only names its commit.
                    if _is_empty(name, at):
                        self._empty.add(one)
                elif (
                    not _usual(one)
                    or one.count("/") >= DEPTH
                    or not os.access(name, os.R_OK | os.X_OK, dir_fd=at, follow_symlinks=False)
                    or _has_git(name, at)
                ):
                    folders.remove(name)
                    self.left_out.add(f"{one}/")
            yield inside, folders, files, at

    def _in_time(self) -> None:
        if time.monotonic() > self._work.until:
            raise StepFailed("reading the copy took too long")

    def _differs(self, path: str, name: str, at: int) -> bool:
        """From the commit, byte for byte. The rules for line ends can say later that it is the same."""
        if (entry := self._base.get(path)) is None:
            return True
        if (leads := _leads(name, at)) is not None:
            return entry != _Entry("120000", self._hash([leads], len(leads)), len(leads))
        with _opened(name, at) as (source, about):
            mode = "100755" if about.st_mode & 0o100 else "100644"
            return (entry.mode, entry.size) != (mode, about.st_size) or self._hash(
                self._parts(source, about.st_size), about.st_size
            ) != entry.name

    def _copy(self, path: str, name: str, at: int, limit: int | None = None) -> None:
        """Into the folder for Git. What is bigger than `limit` is no error then."""
        target = self._work.stage / path
        if (leads := _leads(name, at)) is not None:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.unlink(missing_ok=True)
            os.symlink(leads, os.fsencode(target))
            return
        with _opened(name, at) as (source, about):
            if limit is not None and about.st_size > limit:
                raise _Left
            self._room -= about.st_size
            if self._room < 0:
                raise KernelDenied("agent_changes_too_large")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.unlink(missing_ok=True)
            with open(target, "xb") as new:
                for part in self._parts(source, about.st_size):  # And no more, if it grows.
                    new.write(part)
            target.chmod(0o700 if about.st_mode & 0o100 else 0o600)

    def _parts(self, source: IO[bytes], size: int) -> Iterator[bytes]:
        while size > 0 and (part := source.read(min(size, 1024 * 1024))):
            self._in_time()
            size -= len(part)
            yield part

    def _hash(self, parts: Iterable[bytes], size: int) -> str:
        """The name that Git gives to these bytes."""
        made = hashlib.sha256() if len(self._work.base) == 64 else hashlib.sha1(usedforsecurity=False)
        made.update(b"blob %d\0" % size)
        for part in parts:
            made.update(part)
        return made.hexdigest()


def _leads(name: str, at: int) -> bytes | None:
    """Where a link leads. None: it is none."""
    if not stat.S_ISLNK(os.stat(name, dir_fd=at, follow_symlinks=False).st_mode):
        return None
    return os.fsencode(os.readlink(name, dir_fd=at))


@contextmanager
def _opened(name: str, at: int) -> Iterator[tuple[IO[bytes], os.stat_result]]:
    """An ordinary file. It must not wait for a pipe that was put there just now."""
    try:
        file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=at)
    except PermissionError:
        raise _Left from None
    with open(file, "rb") as source:
        about = os.fstat(file)
        if not stat.S_ISREG(about.st_mode):
            raise _Left
        yield source, about


def _folders(path: str) -> Iterator[str]:
    """All that it is in, each with a slash at its end."""
    parts = path.split("/")
    return ("/".join(parts[:end]) + "/" for end in range(1, len(parts)))


def _usual(path: str) -> bool:
    """Not `.git` for some system, and not too long."""
    return folded_name(path.rsplit("/", 1)[-1]) != ".git" and len(os.fsencode(path)) <= PATH_BYTES


def _is_empty(name: str, at: int) -> bool:
    try:
        folder = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=at)
    except PermissionError:  # Nobody knows.
        return False
    try:
        return not os.listdir(folder)
    finally:
        os.close(folder)


def _has_git(name: str, at: int) -> bool:
    try:
        os.stat(f"{name}/.git", dir_fd=at, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _bytes(error: UnicodeError) -> tuple[str, int]:
    assert isinstance(error, UnicodeDecodeError)
    return "".join(f"\u27e80x{byte:02X}\u27e9" for byte in error.object[error.start : error.end]), error.end


codecs.register_error("panestria-bytes", _bytes)


def _shown(text: str) -> str:
    """For people, and for JSON, which has no place for other bytes.

    They are written out. With one sign for all of them, two different lines would look the same.
    """
    return text.encode("utf-8", _ANY).decode("utf-8", "panestria-bytes")
