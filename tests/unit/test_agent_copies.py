"""Copies of a project for agent threads, made with the real Git."""

from __future__ import annotations

import errno
import json
import os
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from panestria.execution import agent_copies
from panestria.execution.agent_copies import Project, ProjectCopies
from panestria.explanations import explain
from panestria.kernel.errors import KernelDenied
from panestria.kernel.threads import ThreadRun


def git(folder: Path, *args: str) -> str:
    settings = ("user.name=owner", "user.email=owner@example.invalid", "protocol.file.allow=always")
    argv = ["git", "-C", str(folder), *(part for one in settings for part in ("-c", one)), *args]
    env = {"PATH": "/usr/bin:/bin", "HOME": str(folder), "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(argv, env=env, check=True, capture_output=True, text=True).stdout.strip()


def commit(folder: Path, name: str, text: str) -> str:
    (folder / name).parent.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(text)
    git(folder, "add", "-f", name)
    git(folder, "commit", "-q", "-m", f"Change {name}")
    return git(folder, "rev-parse", "HEAD")


def new_run(number: int = 1, vendor: str | None = None, thread_id: str = "") -> ThreadRun:
    return ThreadRun(thread_id or str(uuid4()), number, vendor, None)


class Copies(ProjectCopies):
    """For the runs of threads that all work on the project `source`."""

    def __init__(self, root: Path, source: Path, **kwargs: Any) -> None:
        super().__init__(root, **kwargs)
        self.source = str(source)

    def folder_of(self, run: ThreadRun) -> Path:
        return super().folder_of(replace(run, folder=self.source))


def everything(folder: Path) -> dict[str, Any]:
    """Every name with its content, its mode and its time."""
    seen = {}
    for path in sorted(folder.rglob("*")):
        info = path.lstat()
        text = os.readlink(path) if path.is_symlink() else path.read_bytes() if path.is_file() else None
        seen[str(path.relative_to(folder))] = (info.st_mode, info.st_mtime_ns, text)
    return seen


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # Not the settings of whoever runs these tests.
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    project = tmp_path / "my project"
    project.mkdir()
    git(project, "init", "-q", "-b", "main")
    commit(project, ".gitignore", ".env\n")
    commit(project, "src/app.py", "print(1)\n")
    return project


@pytest.fixture
def copies(tmp_path: Path, project: Path) -> Iterator[Copies]:
    yield Copies(tmp_path / "copies", project)
    assert not list((tmp_path / "copies").glob(".*")), "something unfinished was left"


def cause(caplog: pytest.LogCaptureFixture, run: ThreadRun) -> str:
    """What the one line in the log says."""
    (line,) = (json.loads(message) for message in caplog.messages)
    assert (line["event"], line["thread"]) == ("agent_copy_failed", run.thread_id)
    return str(line.get("cause") or line["errno"])


def denied(code: str) -> Any:
    assert explain(code)
    return pytest.raises(KernelDenied, match=f"^{code}$")


def test_a_copy_is_a_complete_repository_without_a_way_back(copies: Copies, project: Path) -> None:
    (project / ".env").write_text("SECRET=1")
    (project / "notes.txt").write_text("not committed")
    (project / "src/app.py").write_text("print(2)  # not committed")
    git(project, "remote", "add", "origin", "https://user:token@example.invalid/x.git")
    git(project, "tag", "v1")
    git(project, "branch", "other")
    before = everything(project)
    run = new_run()
    folder = copies.folder_of(run)
    assert everything(project) == before
    assert {path.name for path in folder.iterdir()} == {".git", ".gitignore", "src"}
    assert (folder / "src/app.py").read_text() == "print(1)\n"
    head = git(project, "rev-parse", "HEAD")
    assert git(folder, "log", "--format=%H", "--all") == git(project, "log", "--format=%H", "main")
    assert git(folder, "for-each-ref", "--format=%(refname) %(objectname)") == (
        f"refs/heads/panestria/{run.thread_id[:8]} {head}"
    )
    assert git(folder, "status", "--porcelain", "--branch") == f"## panestria/{run.thread_id[:8]}"
    assert git(folder, "remote") == "" and not (folder / ".git/objects/info/alternates").exists()
    assert (folder.parent / "commit").read_text().strip() == head
    git(folder, "fsck", "--full", "--strict")
    for path in filter(Path.is_file, folder.rglob("*")):
        assert path.stat().st_nlink == 1  # A second name would be the same file as the owner's.
        assert str(project).encode() not in path.read_bytes() and b"token" not in path.read_bytes()
    assert (folder.parent.stat().st_mode | folder.parent.parent.stat().st_mode) & 0o077 == 0


def test_every_thread_has_its_own_copy_and_keeps_it(copies: Copies, project: Path) -> None:
    run, other = new_run(), new_run()
    folder = copies.folder_of(run)
    (folder / "work.txt").write_text("of the agent")
    commit(project, "later.txt", "of the owner")
    assert copies.folder_of(new_run(2, "vendor-1", run.thread_id)) == folder
    assert copies.folder_of(new_run(2, None, run.thread_id.upper())) == folder  # The first one never opened.
    assert (folder / "work.txt").exists() and not (folder / "later.txt").exists()
    assert (copies.folder_of(other) / "later.txt").exists()
    assert not (copies.folder_of(other) / "work.txt").exists()


def test_a_thread_does_not_go_on_in_a_new_copy(copies: Copies, tmp_path: Path) -> None:
    run = new_run(2, "vendor-1")
    with denied("agent_copy_missing"):
        copies.folder_of(run)
    folder = copies.folder_of(new_run(1, None, run.thread_id))
    folder.rename(tmp_path / "moved")
    for vendor in (None, "vendor-1"):
        with denied("agent_copy_missing"):
            copies.folder_of(new_run(2, vendor, run.thread_id))


@pytest.mark.parametrize("kind", ["worktree", "detached", "bare", "borrowed", "sha256", "shallow"])
def test_every_kind_of_repository_becomes_a_complete_one(tmp_path: Path, project: Path, kind: str) -> None:
    source = tmp_path / "source"
    if kind == "worktree":
        git(project, "worktree", "add", "-q", "-b", "side", str(source))
        commit(source, "side.txt", "x")
    elif kind == "detached":
        git(project, "checkout", "-q", "--detach", "HEAD~1")
        source = project
    elif kind == "sha256":
        source.mkdir()
        git(source, "init", "-q", "--object-format=sha256")
        commit(source, "a", "x")
    else:
        how = {"bare": "--bare", "borrowed": "--shared", "shallow": "--depth=1"}[kind]
        git(tmp_path, "clone", "-q", how, f"file://{project}" if kind == "shallow" else str(project), str(source))
    folder = Copies(tmp_path / "copies", source).folder_of(new_run())
    assert git(folder, "rev-parse", "HEAD") == git(source, "rev-parse", "HEAD")
    assert git(folder, "ls-files") == git(source, "ls-tree", "-r", "--name-only", "HEAD")
    source.rename(tmp_path / "gone")
    (project if project.exists() else tmp_path / "gone").rename(tmp_path / "gone too")
    git(folder, "fsck", "--full")
    assert git(folder, "status", "--porcelain") == ""


def test_nothing_that_the_repository_names_is_started(copies: Copies, project: Path, tmp_path: Path) -> None:
    program, started = tmp_path / "program", tmp_path / "started"
    program.write_text(f'#!/bin/sh\necho "$0 $*" >> "{started}"\ncat\n')
    program.chmod(0o700)
    commit(project, ".gitattributes", "*.py filter=mine diff=mine\n")
    for name in ("filter.mine.smudge", "filter.mine.process", "core.fsmonitor", "core.sshCommand", "core.pager"):
        git(project, "config", name, str(program))
    git(project, "config", "uploadpack.packObjectsHook", str(program))
    hooks = project / ".git/hooks"
    hooks.mkdir(exist_ok=True)
    for name in ("post-checkout", "pre-commit", "reference-transaction", "post-index-change"):
        (hooks / name).symlink_to(program)
    folder = copies.folder_of(new_run())
    assert (folder / "src/app.py").read_text() == "print(1)\n"
    assert not started.exists() and not (folder / ".git/hooks").exists()
    assert git(folder, "config", "--local", "--list").splitlines() == [
        "core.repositoryformatversion=0",
        "core.filemode=true",
        "core.bare=false",
        "core.logallrefupdates=true",
    ]


def test_a_repository_that_would_load_missing_parts_is_not_copied(
    project: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    program, started, source = tmp_path / "program", tmp_path / "started", tmp_path / "source"
    program.write_text(f'#!/bin/sh\necho "$0 $*" >> "{started}"\nexit 1\n')
    program.chmod(0o700)
    git(project, "config", "uploadpack.allowFilter", "true")
    git(tmp_path, "clone", "-q", "--filter=blob:none", "--no-checkout", f"file://{project}", str(source))
    git(source, "config", "remote.origin.url", "ssh://example.invalid/x")
    git(source, "config", "core.sshCommand", str(program))
    before = everything(source)
    run = new_run()
    with denied("agent_project_not_usable"):
        Copies(tmp_path / "copies", source).folder_of(run)
    assert cause(caplog, run) == "it is a partial clone"
    assert not started.exists() and everything(source) == before


@pytest.mark.parametrize("setting", ["extensions.partialClone", "remote.x.promisor", "remote.x.partialCloneFilter"])
def test_every_sign_of_a_partial_clone_counts(
    copies: Copies, project: Path, caplog: pytest.LogCaptureFixture, setting: str
) -> None:
    git(project, "config", setting, "x")
    with denied("agent_project_not_usable"):
        copies.project(str(project))
    assert json.loads(caplog.messages[0])["cause"] == "it is a partial clone"


def test_the_settings_of_the_owner_and_the_server_do_not_count(
    copies: Copies, project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".gitconfig").write_text("[core]\n\tautocrlf = true\n")
    (tmp_path / ".config/git").mkdir(parents=True)
    (tmp_path / ".config/git/attributes").write_text("*.py text eol=crlf\n")
    git(tmp_path, "init", "-q")  # Around the project and its copies, as when somebody keeps a home folder in Git.
    git(tmp_path, "config", "url./nowhere.insteadOf", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_DIR", str(project / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(project))
    before = everything(project)
    assert (copies.folder_of(new_run()) / "src/app.py").read_bytes() == b"print(1)\n"
    assert everything(project) == before


def test_unusual_names(tmp_path: Path, project: Path) -> None:
    head = git(project, "rev-parse", "HEAD")
    project = project.rename(tmp_path / "-a: b\n'ü")
    refs = project / ".git" / "refs" / "remotes" / os.fsdecode(b"caf\xe9")
    refs.mkdir(parents=True)
    (refs / "HEAD").write_text(head + "\n")
    git(project, "update-ref", "refs/heads/HEAD", "HEAD~1")
    copies = Copies(tmp_path / "copies", project)
    assert copies.project(str(project)) == Project(str(project), ())
    assert git(copies.folder_of(new_run()), "rev-parse", "HEAD") == head


def test_a_project_has_one_name_and_is_only_read(
    copies: Copies, project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "link").symlink_to(project)
    monkeypatch.setenv("HOME", str(tmp_path))
    before = everything(project)
    names = (str(project), f"{project}/", f"{project}/src/..", str(tmp_path / "link"), "~/my project", "~/link/")
    assert {copies.project(name) for name in names} == {Project(str(project), ())}
    assert everything(project) == before and list((tmp_path / "copies").iterdir()) == []
    assert not caplog.messages


@pytest.mark.parametrize(
    ("name", "why"),
    [
        ("my project", "it is not a whole path"),
        ("", "it is not a whole path"),
        ("~nobody-with-this-name/x", "it is not a whole path"),
        ("/a\x00b", "no file can have such a name"),
        ("/\ud800", "no file can have such a name"),
        ("/" + "x" * 300, "git config cannot start, because the folder is not there or is closed"),
        ("round", "git config cannot start, because the folder is not there or is closed"),
    ],
)
def test_a_name_that_leads_to_no_project(
    copies: Copies,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    name: str,
    why: str,
) -> None:
    monkeypatch.chdir(tmp_path)  # "my project" is there, but only from here.
    (tmp_path / "round").symlink_to(tmp_path / "round")
    with denied("agent_project_not_usable"):
        copies.project(str(tmp_path / name) if name == "round" else name)
    (line,) = (json.loads(message) for message in caplog.messages)
    assert (line["event"], line["cause"]) == ("agent_copy_failed", why) and "thread" not in line


def test_the_inside_of_a_repository_is_no_project(
    copies: Copies, project: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with denied("agent_project_not_usable"):
        copies.project(f"{project}/.git")
    assert json.loads(caplog.messages[0])["cause"] == "it is the inside of a repository"
    git(tmp_path, "clone", "-q", "--bare", str(project), str(tmp_path / "bare.git"))
    assert copies.project(str(tmp_path / "bare.git")).folder == str(tmp_path / "bare.git")


def test_the_log_does_not_blame_git_for_a_fault_of_the_system(
    copies: Copies, project: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def full(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError(24, "Too many open files")

    monkeypatch.setattr(agent_copies.subprocess, "Popen", full)
    with denied("agent_copy_failed"):
        copies.project(str(project))
    assert json.loads(caplog.messages[0])["errno"] == "EMFILE" and "cause" not in caplog.text


@pytest.mark.parametrize("settings", [".gitconfig", "elsewhere/git/config"])
def test_what_is_not_committed_is_named(
    copies: Copies, project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settings: str
) -> None:
    for name in ("staged", "gone", "odd\nname ü.txt"):
        commit(project, name, "x")
    assert copies.project(str(project)) == Project(str(project), ())
    (project / "src/app.py").write_text("print(2)\n")
    (project / "staged").write_text("y")
    git(project, "mv", "staged", "moved")
    (project / "gone").unlink()
    (project / "odd\nname ü.txt").write_text("y")
    (project / "new/deep").mkdir(parents=True)
    (project / "new/deep/file").write_text("x")
    for ignored in (".env", ".idea"):
        (project / ignored).write_text("x")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "home/elsewhere"))
    (tmp_path / "home/elsewhere/git").mkdir(parents=True)
    own = "[core]\n\texcludesFile = ~/everywhere\n[status]\n\tshowUntrackedFiles = no\n"
    (tmp_path / "home" / settings).write_text(own)
    (tmp_path / "home/everywhere").write_text(".idea\n")
    changes = copies.project(str(project)).open_changes
    assert changes is not None and set(changes) == {
        "src/app.py", "staged", "moved", "gone", "odd\nname ü.txt", "new/",
    }  # fmt: skip


@pytest.mark.parametrize("many", [20, 21])
def test_not_every_change_is_named(copies: Copies, project: Path, many: int) -> None:
    for number in range(many):
        (project / f"{number:02}.txt").write_text("x")
    found = copies.project(str(project))
    assert found.open_changes == tuple(f"{number:02}.txt" for number in range(20))
    assert found.more_changes == (many == 21)


@pytest.mark.parametrize("where", ["the repository", "the settings of the owner"])
def test_looking_for_changes_starts_nothing_and_writes_nothing(
    copies: Copies, project: Path, tmp_path: Path, where: str
) -> None:
    program = tmp_path / "program"
    program.write_text(f"#!/bin/sh\necho ran >> '{tmp_path}/ran'\ncat\n")
    program.chmod(0o700)
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "post-index-change").symlink_to(program)
    commit(project, ".gitattributes", "*.py filter=a.b\n*.md filter=c\n")
    commit(project, "README.md", "x\n")
    file = str(project / ".git/config" if where == "the repository" else tmp_path / "home/.gitconfig")
    for name, value in {
        "core.fsmonitor": program, "core.hooksPath": hooks, "filter.a.b.clean": program, "filter.c.process": program,
        "filter.a.b.required": "true", "filter.c.required": "true",
    }.items():  # fmt: skip
        git(project, "config", "--file", file, name, str(value))
    os.utime(project / "src/app.py")  # So that Git has to read them.
    os.utime(project / "README.md")
    before = everything(project)
    assert copies.project(str(project)) == Project(str(project), ())
    assert not (tmp_path / "ran").exists() and everything(project) == before
    subprocess.run(["git", "status"], cwd=project, capture_output=True)
    assert (tmp_path / "ran").exists()  # Git alone would have started it.


@pytest.mark.parametrize("sign", ["promisor = true", "partialclonefilter = blob:none"])
@pytest.mark.parametrize("where", ["the repository", "the settings of the owner"])
def test_looking_for_changes_loads_no_missing_part(
    copies: Copies, project: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture, where: str, sign: str
) -> None:
    """Only with the owner's home does Git see that parts can be missing, and which program would bring them."""
    program = tmp_path / "home/program"
    program.write_text(f"#!/bin/sh\necho ran >> '{tmp_path}/ran'\nexit 1\n")
    program.chmod(0o700)
    remote = f'[remote "x"]\n\t{sign}\n\turl = .\n\tuploadpack = "{program}"\n'
    if where == "the repository":
        (tmp_path / "home/more").write_text(remote)
        git(project, "config", "include.path", "~/more")
    else:
        (tmp_path / "home/.gitconfig").write_text(remote)
    tree = git(project, "rev-parse", "HEAD^{tree}")
    (project / ".git/objects" / tree[:2] / tree[2:]).unlink()
    before = everything(project)
    assert copies.project(str(project)) == Project(str(project), None)
    assert not (tmp_path / "ran").exists() and everything(project) == before
    assert json.loads(caplog.messages[0])["cause"] == "it is a partial clone"
    subprocess.run(["git", "status"], cwd=project, capture_output=True)
    assert (tmp_path / "ran").exists()  # Git alone would have started it.


def test_looking_for_changes_starts_nothing_in_a_submodule(copies: Copies, project: Path, tmp_path: Path) -> None:
    program = tmp_path / "program"
    program.write_text(f"#!/bin/sh\necho ran >> '{tmp_path}/ran'\ncat\n")
    program.chmod(0o700)
    git(tmp_path, "clone", "-q", str(project), "other")
    commit(tmp_path / "other", ".gitattributes", "*.py filter=a\n")
    git(project, "submodule", "--quiet", "add", str(tmp_path / "other"), "sub")
    git(project, "commit", "-q", "-m", "A submodule")
    git(project / "sub", "config", "filter.a.clean", str(program))
    os.utime(project / "sub/src/app.py")
    before = everything(project)
    assert copies.project(str(project)) == Project(str(project), ())
    assert not (tmp_path / "ran").exists() and everything(project) == before
    subprocess.run(["git", "status"], cwd=project, capture_output=True)
    assert (tmp_path / "ran").exists()  # Git alone would have started it.


def test_a_fault_of_the_system_stops_no_thread(
    copies: Copies, project: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def full(*_: object) -> list[str]:
        raise OSError(errno.EMFILE, "x")

    monkeypatch.setattr(copies, "_changes", full)
    assert copies.project(str(project)) == Project(str(project), None)
    assert json.loads(caplog.messages[0])["errno"] == "EMFILE" and "cause" not in caplog.text


def test_a_file_is_named_once(copies: Copies, project: Path) -> None:
    git(project, "rm", "-q", "--cached", "src/app.py")  # Deleted for the next commit, and also a new file.
    (project / "src/other.py").write_text("x")
    git(project, "add", "src/other.py")
    assert copies.project(str(project)).open_changes == ("src/app.py", "src/other.py")


@pytest.mark.parametrize(
    "what", ["the name of a filter", "a name in another encoding", "status fails", "status takes too long"]
)
def test_changes_that_cannot_be_found_out_stop_no_thread(
    copies: Copies,
    project: Path,
    programs: Programs,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    what: str,
) -> None:
    (project / "new.txt").write_text("x")
    why = "a filter has a name that cannot be switched off"
    if what == "the name of a filter":
        git(project, "config", "filter.a=b.clean", "false")
    elif what == "a name in another encoding":
        with (project / ".git/config").open("ab") as settings:
            settings.write(b'[filter "\xff"]\n\tclean = false\n')
    else:
        programs.at, programs.script, why = "status", "exit 3", "git status ended with 3"
    if what == "status takes too long":
        monkeypatch.setattr(agent_copies, "CHECK_SECONDS", 3.0)
        programs.script, why = "sleep 20", "git status took too long"
    assert copies.project(str(project)) == Project(str(project), None)
    (line,) = map(json.loads, caplog.messages)
    assert (line["event"], line["cause"]) == ("agent_changes_unknown", why)


def test_what_an_agent_had_is_no_project(copies: Copies, tmp_path: Path, programs: Programs) -> None:
    """Git would start what the agent wrote into its settings."""
    copy = copies.folder_of(new_run())
    (tmp_path / "link").symlink_to(copy)
    programs.started.clear()
    for name in (copy, tmp_path / "link", copy.parent, tmp_path / "copies"):
        with denied("agent_project_not_usable"):
            copies.project(str(name))
        with denied("agent_project_not_usable"):
            Copies(tmp_path / "copies", name).folder_of(new_run())
    assert not programs.started


def test_a_thread_without_a_project_gets_no_copy(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    run = new_run()
    with denied("agent_project_not_usable"):
        ProjectCopies(tmp_path / "copies").folder_of(run)
    assert cause(caplog, run) == "the thread has no project"


def test_the_owner_does_not_wait_long_for_the_check(
    copies: Copies, project: Path, programs: Programs, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_copies, "CHECK_SECONDS", 0.5)
    programs.script = "sleep 20"
    began = time.monotonic()
    with denied("agent_copy_failed"):
        copies.project(str(project))
    assert time.monotonic() - began < 10


@pytest.mark.parametrize("neighbour", [False, True])
@pytest.mark.parametrize(
    "what", ["nothing there", "no repository", "an empty .git", "no commit", "a new branch", "a folder in it"]
)
def test_a_project_that_cannot_be_copied_is_refused(tmp_path: Path, project: Path, what: str, neighbour: bool) -> None:
    source = project / "src" if what == "a folder in it" else tmp_path / "other"
    if what in ("no repository", "an empty .git", "no commit"):
        source.mkdir()
    if what == "an empty .git":
        (source / ".git").mkdir()
    if what == "no commit":
        git(source, "init", "-q")
    if what == "a new branch":  # There are commits, but none on it.
        git(tmp_path, "clone", "-q", str(project), str(source))
        git(source, "checkout", "-q", "--orphan", "new")
    if neighbour:  # Git takes it for `source`, if that is no repository.
        git(tmp_path, "clone", "-q", "--bare", str(project), f"{source}.git")
    run = new_run()
    with denied("agent_project_not_usable"):
        Copies(tmp_path / "copies", source).folder_of(run)
    with denied("agent_project_not_usable"):
        ProjectCopies(tmp_path / "copies").project(str(source))
    assert list((tmp_path / "copies").iterdir()) == []
    assert Copies(tmp_path / "copies", project).folder_of(run).is_dir()  # It can be tried again.


@pytest.mark.parametrize("what", ["damaged", "lost"])
def test_a_copy_that_fails_leaves_nothing_and_says_why(
    copies: Copies, project: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture, what: str
) -> None:
    head = git(project, "rev-parse", "HEAD")
    file = project / ".git/objects" / head[:2] / head[2:]
    if what == "damaged":
        git(project, "repack", "-adq")
        (file,) = (project / ".git/objects/pack").glob("*.pack")
    whole = file.read_bytes()
    file.chmod(0o600)
    if what == "lost":
        file.unlink()
    else:
        file.write_bytes(whole[:40] + b"\x00" * 40 + whole[80:])
    run = new_run()
    with denied("agent_copy_failed"):
        copies.folder_of(run)
    assert list((tmp_path / "copies").iterdir()) == []
    assert cause(caplog, run) == "git fetch ended with 128, Git could not read all of the repository"
    file.write_bytes(whole)
    assert copies.folder_of(run).is_dir()


@pytest.mark.parametrize("name", ["core.hooksPath", "core.excludesFile", "core.attributesFile", "include.path"])
def test_a_setting_may_name_the_home_of_the_owner(copies: Copies, project: Path, name: str) -> None:
    git(project, "config", name, "~/somewhere")
    assert git(copies.folder_of(new_run()), "status", "--porcelain") == ""


class Programs:
    """Stands between Panestria and the programs that it starts."""

    def __init__(self, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.folder, self.real, self.started = folder, subprocess.Popen, list[tuple[str, ...]]()
        self.before: dict[str, Any] = {}  # What to do before a step of Git.
        self.script, self.at = "", "git"  # Instead of Git, or only of this step.
        self.last: Any = None
        monkeypatch.setattr(agent_copies.subprocess, "Popen", self.start)

    def start(self, argv: tuple[str, ...], **kwargs: Any) -> Any:
        self.started.append(argv)
        for step in [step for step in self.before if step in argv]:
            self.before.pop(step)()
        if self.script and self.at in argv:
            (self.folder / "git").write_text(f"#!/bin/sh\n{self.script}\n")
            (self.folder / "git").chmod(0o700)
            argv = (str(self.folder / "git"), *argv[1:])
        self.last = self.real(argv, **kwargs)
        return self.last


@pytest.fixture
def programs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Programs:
    (tmp_path / "bin").mkdir()
    return Programs(tmp_path / "bin", monkeypatch)


def test_a_copy_that_takes_too_long_is_given_up_with_everything_it_started(
    project: Path, tmp_path: Path, programs: Programs, caplog: pytest.LogCaptureFixture
) -> None:
    programs.script = "sleep 20 &\nwait"  # It waits for its own child, as `git fetch` does.
    began = time.monotonic()
    run = new_run()
    with denied("agent_copy_failed"):
        Copies(tmp_path / "copies", project, seconds=0.5).folder_of(run)
    assert time.monotonic() - began < 10  # Not as long as the child.
    assert cause(caplog, run) == "git config took too long"
    with pytest.raises(ProcessLookupError):
        for _ in range(500):  # The system still has to take note of the end of the child.
            os.killpg(programs.last.pid, 0)
            time.sleep(0.02)


def test_the_time_is_for_all_steps_together(project: Path, tmp_path: Path, programs: Programs) -> None:
    programs.script = 'sleep 0.4\nexec /usr/bin/git "$@"'
    with denied("agent_copy_failed"):
        Copies(tmp_path / "copies", project, seconds=1.0).folder_of(new_run())
    assert len(programs.started) < 4 and list((tmp_path / "copies").iterdir()) == []


NOT_READ = "Git could not read all of the repository"


@pytest.mark.parametrize(
    ("step", "says", "why"),
    [
        ("ls-remote", "detected dubious ownership in repository at", "the folder belongs to another user"),
        ("ls-remote", "unsafe repository", "the folder belongs to another user"),
        ("ls-remote", "does not appear to be a git repository", "it is not the top folder of a repository, or it"),
        ("ls-remote", "something new", ""),
        ("config", "bad config line 3 in file", ""),
        ("fetch", "write error: No space left on device", "the disk is full"),
        ("fetch", "Permission denied", "a file cannot be read or written"),
        ("fetch", "aborting due to possible repository corruption on the remote side", NOT_READ),
        ("fetch", "packed object is corrupt", NOT_READ),
        ("fetch", "upload-pack: not our ref", NOT_READ),
        ("checkout", "unable to write file", "a file cannot be written, perhaps because the disk is full"),
    ],
)
def test_the_log_names_the_cause_and_no_file(
    project: Path,
    tmp_path: Path,
    programs: Programs,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
    step: str,
    says: str,
    why: str,
) -> None:
    programs.at, programs.script = step, f"echo \"fatal: {says} '{project}'\" >&2\nexit 128"
    run = new_run()
    with denied("agent_project_not_usable" if step in ("config", "ls-remote") else "agent_copy_failed"):
        Copies(tmp_path / "copies", project).folder_of(run)
    start, _, told = cause(caplog, run).partition(", ")
    assert start == f"git {step} ended with 128" and told.startswith(why) and bool(told) == bool(why)
    assert str(project) not in caplog.text and capfd.readouterr() == ("", "")


def test_git_begins_no_work_of_its_own(project: Path, tmp_path: Path, programs: Programs) -> None:
    """A newer Git does that in the background, where no time limit ends it."""
    programs.script = f'GIT_TRACE={tmp_path}/trace exec /usr/bin/git "$@"'
    Copies(tmp_path / "copies", project).folder_of(new_run())
    trace = (tmp_path / "trace").read_text()
    assert "upload-pack" in trace and "git maintenance" not in trace and "git gc" not in trace


def test_without_git_the_log_says_so(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def missing(*_args: Any, **_kwargs: Any) -> Any:
        raise FileNotFoundError(2, "No such file or directory", "git")

    monkeypatch.setattr(agent_copies.subprocess, "Popen", missing)
    run = new_run()
    with denied("agent_copy_failed"):
        Copies(tmp_path / "copies", project).folder_of(run)
    assert cause(caplog, run) == "git config cannot start, because git is not in /usr/bin or /bin"


@pytest.mark.parametrize("what", ["moved away", "a file", "closed"])
def test_without_the_project_the_log_says_so(tmp_path: Path, caplog: pytest.LogCaptureFixture, what: str) -> None:
    project = tmp_path / what
    if what == "a file":
        project.write_text("x")
    elif what == "closed":
        project.mkdir(mode=0)
    run = new_run()
    with denied("agent_project_not_usable"):
        Copies(tmp_path / "copies", project).folder_of(run)
    assert cause(caplog, run) == "git config cannot start, because the folder is not there or is closed"


def test_a_full_disk_leaves_nothing(
    copies: Copies, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def full(_path: Path, _body: bytes) -> None:
        raise OSError(28, "No space left on device", "/private/path")

    monkeypatch.setattr(agent_copies, "write_private", full)
    run = new_run()
    with denied("agent_copy_failed"):
        copies.folder_of(run)
    assert cause(caplog, run) == "ENOSPC" and "/private/path" not in caplog.text
    assert list((tmp_path / "copies").iterdir()) == []


def test_a_commit_during_the_copy(copies: Copies, project: Path, programs: Programs) -> None:
    old = git(project, "rev-parse", "HEAD")
    programs.before["fetch"] = lambda: commit(project, "new.txt", "x")
    folder = copies.folder_of(new_run())
    assert (folder / "new.txt").exists()
    assert (folder.parent / "commit").read_text().strip() == git(folder, "rev-parse", "HEAD") != old


def test_a_copy_is_on_the_disk_before_it_counts_as_there(
    copies: Copies, tmp_path: Path, programs: Programs, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, there = new_run(), list[bool]()

    def look(_folder: Path = tmp_path) -> None:
        there.append((tmp_path / "copies" / run.thread_id).exists())

    programs.before["sync"] = look
    monkeypatch.setattr(agent_copies, "sync_folder", look)
    copies.folder_of(run)
    assert there == [False, True]


def test_what_a_killed_server_left_is_removed(copies: Copies, tmp_path: Path) -> None:
    run, other = new_run(), new_run()
    for one in (run, other):
        (tmp_path / "copies" / f".{one.thread_id}-abc/thread/project").mkdir(parents=True)
    (tmp_path / "copies").chmod(0o700)
    copies.folder_of(run)
    assert {path.name for path in (tmp_path / "copies").iterdir()} == {run.thread_id, f".{other.thread_id}-abc"}
    copies.folder_of(other)  # Another server may just be at it, so only this one may do that.


def test_a_folder_that_others_can_open_is_refused(project: Path, tmp_path: Path) -> None:
    (tmp_path / "copies").mkdir(mode=0o755)
    (tmp_path / "copies").chmod(0o755)
    with denied("agent_state_not_private"):
        Copies(tmp_path / "copies", project).folder_of(new_run())
    with denied("agent_state_not_private"):
        ProjectCopies(tmp_path / "copies").project(str(project))


def test_a_copy_that_cannot_be_looked_at_is_not_called_gone(copies: Copies, tmp_path: Path) -> None:
    run = new_run()
    copies.folder_of(run)
    (tmp_path / "copies" / run.thread_id).chmod(0)
    with denied("agent_state_not_private"):
        copies.folder_of(run)
    (tmp_path / "copies" / run.thread_id).chmod(0o700)
    assert copies.folder_of(run).is_dir()


def test_deleting_a_copy_takes_all_of_it_and_nothing_else(copies: Copies, project: Path, tmp_path: Path) -> None:
    one, other = new_run(), new_run()
    folder, kept = copies.folder_of(one), copies.folder_of(other)
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o500)
    (folder / "out").symlink_to(outside)
    (folder / "closed").mkdir()
    (folder / "closed/file").write_text("made by an agent")
    (folder / "closed").chmod(0)
    (left := copies.root / f".{one.thread_id}-0123").mkdir()  # Of a copy or a deletion that was cut off.
    before = everything(project), everything(kept)

    copies.delete(one.thread_id.upper())
    assert copies.parts(one.thread_id) == [] and not left.exists()
    assert stat.S_IMODE(outside.stat().st_mode) == 0o500
    assert (everything(project), everything(kept)) == before
    copies.delete(one.thread_id)  # Again, with nothing there.
    with denied("agent_copy_missing"):  # Its agent remembers files that are gone.
        copies.folder_of(replace(one, vendor_thread_id="vendor"))


def test_half_a_deletion_does_not_look_like_a_copy(copies: Copies, monkeypatch: pytest.MonkeyPatch) -> None:
    run = new_run()
    copies.folder_of(run)

    def broken(path: Path) -> None:
        raise OSError("the disk is broken")

    with monkeypatch.context() as patch:
        patch.setattr(agent_copies, "delete_whole", broken)
        with pytest.raises(OSError, match="broken"):
            copies.delete(run.thread_id)
    assert not copies.place(run).exists() and len(copies.parts(run.thread_id)) == 1
    copies.delete(run.thread_id)
    assert copies.parts(run.thread_id) == []


def test_a_link_in_place_of_a_copy_is_not_followed(copies: Copies, tmp_path: Path) -> None:
    run = new_run()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_text("of the owner")
    copies.root.mkdir(mode=0o700, exist_ok=True)
    (copies.root / run.thread_id).symlink_to(outside)
    copies.delete(run.thread_id)
    assert copies.parts(run.thread_id) == [] and (outside / "file").exists()


def test_a_copy_with_very_long_paths_can_be_deleted(copies: Copies) -> None:
    """A whole path has room for 4096 bytes. An agent that goes from folder to folder can make a longer one."""
    run = new_run()
    make = "import os\nfor _ in range(30):\n os.mkdir('x'*200)\n os.chdir('x'*200)\nopen('file','w').close()\n"
    make += "os.chmod('.',0o500)"
    subprocess.run([sys.executable, "-I", "-c", make], cwd=copies.folder_of(run), check=True)
    copies.delete(run.thread_id)
    assert copies.parts(run.thread_id) == []


def test_a_file_that_stays_is_no_success(copies: Copies, monkeypatch: pytest.MonkeyPatch) -> None:
    run = new_run()
    (copies.folder_of(run) / "stays").touch()
    works = os.unlink

    def unlink(path: Any, **kwargs: Any) -> None:
        if os.fspath(path).endswith("stays"):
            raise OSError(errno.EIO, "the disk is broken")
        works(path, **kwargs)

    with monkeypatch.context() as patch, pytest.raises(OSError, match="broken"):
        patch.setattr(os, "unlink", unlink)
        copies.delete(run.thread_id)
    assert copies.parts(run.thread_id)
    copies.delete(run.thread_id)
