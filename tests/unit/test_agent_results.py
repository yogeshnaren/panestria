"""What an agent changed, and the branch with it. Real Git, real folders; the agent is this test."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from panestria.execution import agent_results
from panestria.execution.agent_copies import ProjectCopies
from panestria.execution.agent_results import AgentResults, Changes
from panestria.kernel.errors import KernelDenied
from panestria.kernel.threads import ThreadRun


def git(folder: Path, *args: str, check: bool = True) -> str:
    who = ("-c", "user.name=Owner", "-c", "user.email=owner@example.invalid")
    env = {"PATH": "/usr/bin:/bin", "HOME": str(folder), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
    return subprocess.run(
        ("git", *who, *args), cwd=folder, env=env, check=check, capture_output=True, text=True
    ).stdout.strip()


class Case:
    def __init__(self, tmp: Path) -> None:
        self.tmp, self.project = tmp, tmp / "project"
        self.project.mkdir()
        git(self.project, "init", "-q", "-b", "main")
        self.write("a.txt", "one\ntwo\n")
        self.write("src/b.py", "print(1)\n")
        self.write("old.txt", "old\n")
        self.write("run.sh", "#!/bin/sh\n").chmod(0o755)
        self.write(".gitignore", "node_modules/\n*.log\n!keep.log\n")
        self.commit()
        self.copies = ProjectCopies(tmp / "copies")
        self.results = AgentResults(self.copies)
        self.id = str(uuid4())
        self.copy = Path()

    def write(self, name: str, text: str) -> Path:
        path = self.project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def commit(self) -> str:
        git(self.project, "add", "-A")
        git(self.project, "commit", "-q", "-m", "work")
        return git(self.project, "rev-parse", "HEAD")

    def start(self) -> Path:
        run = ThreadRun(self.id, 1, None, str(self.project))
        self.copy = self.copies.folder_of(run)
        return self.copy

    def changes(self) -> Changes:
        return self.results.changes(self.id, str(self.project))

    def take(self, tree: str | None = None) -> agent_results.Taken:
        return self.results.take(self.id, str(self.project), tree or self.changes().tree, "Fix it\n\nMade by Codex.\n")

    def state(self) -> tuple[str, ...]:
        """All that the owner sees of the project, and every object and reference in it."""
        files = sorted(
            (str(path.relative_to(self.project)), path.lstat().st_mode, path.read_bytes() if path.is_file() else b"")
            for path in self.project.rglob("*")
        )
        return (repr(files), git(self.project, "for-each-ref"), git(self.project, "status", "--porcelain"))


@pytest.fixture
def case(tmp_path: Path) -> Iterator[Case]:
    made = Case(tmp_path)
    made.start()
    yield made
    assert [path.name for path in (tmp_path / "copies").iterdir()] == [made.id], "something unfinished was left"


def denied(code: str) -> pytest.RaisesExc[KernelDenied]:
    return pytest.raises(KernelDenied, match=f"^{code}$")


def short(changes: Changes) -> dict[str, str]:
    return {file.path: file.kind for file in changes.files}


def test_it_finds_what_differs_and_leaves_the_project_alone(case: Case) -> None:
    before = case.state()
    assert case.changes().files == () and case.changes().count == 0
    (case.copy / "a.txt").write_text("one\nTWO\nthree\n")
    (case.copy / "old.txt").unlink()
    (case.copy / "new folder").mkdir()
    (case.copy / "new folder" / "ü\n.txt").write_text("new\n")
    (case.copy / "src" / "b.py").chmod(0o755)
    (case.copy / "picture").write_bytes(b"\0\1\2")
    found = case.changes()
    assert short(found) == {
        "a.txt": "CHANGED",
        "old.txt": "DELETED",
        "new folder/ü\n.txt": "ADDED",
        "src/b.py": "CHANGED",
        "picture": "ADDED",
    }
    files = {file.path: file for file in found.files}
    text = files["a.txt"].text
    assert (
        text is not None and "-two\n+TWO\n+three\n" in text and (files["a.txt"].added, files["a.txt"].removed) == (2, 1)
    )
    assert files["src/b.py"].runs and not files["a.txt"].runs
    assert files["picture"].text is None and files["picture"].added is None
    assert (found.count, found.left_out, found.more_left_out) == (5, (), False)
    assert case.state() == before


def test_what_git_ignores_is_not_taken_but_a_file_of_the_project_is(case: Case) -> None:
    (case.copy / "node_modules" / "x").mkdir(parents=True)
    (case.copy / "node_modules" / "x" / "index.js").write_text("x")
    (case.copy / "debug.log").write_text("x")
    (case.copy / "keep.log").write_text("x")
    (case.copy / "src" / ".gitignore").write_text("b.py\nhidden\n")  # Its own rules count, as they do for `git add`.
    (case.copy / "src" / "hidden").write_text("x")
    (case.copy / "src" / "b.py").write_text("print(2)\n")
    assert short(case.changes()) == {"keep.log": "ADDED", "src/.gitignore": "ADDED", "src/b.py": "CHANGED"}


def test_a_branch_gets_exactly_what_the_owner_saw(case: Case) -> None:
    (case.copy / "a.txt").write_text("new\n")
    (case.copy / "run.sh").unlink()
    (case.copy / "link").symlink_to("a.txt")
    head = git(case.project, "rev-parse", "HEAD")
    seen = case.changes()
    files, _, status = case.state()
    taken = case.take(seen.tree)
    assert taken.branch == f"panestria/{case.id[:8]}"
    assert git(case.project, "rev-parse", taken.branch, f"{taken.branch}^", f"{taken.branch}^{{tree}}").split() == [
        taken.commit,
        head,
        seen.tree,
    ]
    assert git(case.project, "log", "-1", "--format=%an|%ae|%s", taken.branch) == "Panestria|panestria@localhost|Fix it"
    assert git(case.project, "show", f"{taken.branch}:a.txt") == "new"
    assert git(case.project, "fsck", "--strict") == ""
    assert (
        git(case.project, "symbolic-ref", "HEAD") == "refs/heads/main"
        and git(case.project, "rev-parse", "HEAD") == head
    )
    assert case.state()[2] == status and (case.project / "a.txt").read_text() == "one\ntwo\n"
    assert case.take(seen.tree) == taken  # Asked twice, for example after a lost answer.

    (case.copy / "a.txt").write_text("newer\n")
    second = case.take()
    assert second.branch == f"panestria/{case.id[:8]}-2"
    assert git(case.project, "rev-parse", taken.branch) == taken.commit  # The owner may have worked on it.


def test_what_changed_after_the_owner_looked_is_not_taken(case: Case) -> None:
    (case.copy / "a.txt").write_text("good\n")
    seen = case.changes()
    (case.copy / "a.txt").write_text("bad\n")
    before = case.state()
    with denied("agent_changes_moved"):
        case.take(seen.tree)
    assert case.state() == before


def test_nothing_makes_no_branch(case: Case) -> None:
    with denied("agent_changes_none"):
        case.take()


def test_nothing_that_the_agent_wrote_starts(case: Case) -> None:
    ran = case.tmp / "ran"
    evil = case.tmp / "evil"
    evil.write_text(f"#!/bin/sh\ntouch {ran}\ncat\n")
    evil.chmod(0o755)
    hooks = case.copy / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    for name in ("post-index-change", "reference-transaction", "pre-commit", "post-commit"):
        (hooks / name).write_bytes(evil.read_bytes())
        (hooks / name).chmod(0o755)
    for name in ("core.fsmonitor", "filter.x.clean", "filter.x.process", "diff.external", "diff.x.textconv"):
        git(case.copy, "config", name, str(evil))
    (case.copy / ".gitattributes").write_text("* filter=x diff=x\n")
    (case.copy / "a.txt").write_text("changed\n")
    assert short(case.changes()) == {".gitattributes": "ADDED", "a.txt": "CHANGED"}
    case.take()
    assert not ran.exists()


def test_programs_that_the_owners_settings_name_do_not_get_the_agents_text(case: Case) -> None:
    ran = case.tmp / "ran"
    program = case.tmp / "program"
    program.write_text(f"#!/bin/sh\ntouch {ran}\ncat\n")
    program.chmod(0o755)
    for name in ("core.fsmonitor", "filter.x.clean", "diff.external", "diff.x.textconv"):
        git(case.project, "config", name, str(program))
    for name in ("reference-transaction", "post-index-change"):
        (case.project / ".git" / "hooks").mkdir(exist_ok=True)
        (case.project / ".git" / "hooks" / name).write_bytes(program.read_bytes())
        (case.project / ".git" / "hooks" / name).chmod(0o755)
    (case.copy / ".gitattributes").write_text("* filter=x diff=x\n")
    (case.copy / "a.txt").write_text("changed\n")
    case.take()
    assert not ran.exists()


def test_the_agent_cannot_hide_a_text(case: Case) -> None:
    (case.copy / ".gitattributes").write_text("*.py -diff binary\n")
    (case.copy / "src" / "b.py").write_text("print('hidden')\n")
    (file,) = (file for file in case.changes().files if file.path == "src/b.py")
    assert file.added == 1 and file.text is not None and "+print('hidden')" in file.text


def test_no_link_leads_out_of_the_copy(case: Case) -> None:
    outside = case.tmp / "outside"
    outside.mkdir()
    (outside / "secret").write_text("PRIVATE")
    (outside / ".gitignore").write_text("*")
    (case.copy / "folder").symlink_to(outside)
    (case.copy / "file").symlink_to(outside / "secret")
    (case.copy / "src" / "b.py").unlink()
    (case.copy / "src").rmdir()
    (case.copy / "src").symlink_to(outside)  # Where a folder of the project was.
    found = case.changes()
    assert short(found) == {"folder": "ADDED", "file": "ADDED", "src": "ADDED", "src/b.py": "DELETED"}
    assert all(file.link for file in found.files if file.kind == "ADDED")
    assert "PRIVATE" not in repr(found)
    taken = case.take()
    assert "PRIVATE" not in git(case.project, "show", taken.branch)


def test_what_cannot_be_taken_is_named_and_does_not_count_as_deleted(case: Case) -> None:
    os.mkfifo(case.copy / "pipe")
    (case.copy / "a.txt").unlink()
    os.mkfifo(case.copy / "a.txt")
    (case.copy / "old.txt").write_text("secret\n")
    (case.copy / "old.txt").chmod(0)
    git(case.copy, "init", "-q", "other")
    (case.copy / "other" / "file").write_text("x")
    (case.copy / "src" / ".GIT").mkdir()
    (case.copy / "src" / ".GIT" / "config").write_text("x")
    with open(os.path.join(os.fsencode(case.copy), b"\xff"), "w"):
        pass
    found = case.changes()
    assert found.files == () and set(found.left_out) == {"pipe", "a.txt", "old.txt", "other", "src/.GIT", "?"}
    with denied("agent_changes_none"):
        case.take()


def test_a_name_that_is_git_for_another_system_is_left_out(case: Case) -> None:
    names = ("GIT~1", ".git ", ".git.", ".g\u200cit", ".git::$INDEX_ALLOCATION")
    for name in names:
        (case.copy / name).mkdir()
        (case.copy / name / "config").write_text("x")
    (case.copy / "a.txt").write_text("changed\n")
    found = case.changes()
    assert short(found) == {"a.txt": "CHANGED"} and {name.split("/")[0] for name in found.left_out} == set(names)


def test_a_folder_can_take_the_place_of_a_file_and_the_other_way(case: Case) -> None:
    (case.copy / "a.txt").unlink()
    (case.copy / "a.txt").mkdir()
    (case.copy / "a.txt" / "inside").write_text("x\n")
    (case.copy / "src" / "b.py").unlink()
    (case.copy / "src").rmdir()
    (case.copy / "src").write_text("x\n")
    assert short(case.changes()) == {"a.txt": "DELETED", "a.txt/inside": "ADDED", "src": "ADDED", "src/b.py": "DELETED"}


def test_line_ends_that_the_project_changes_are_no_change(tmp_path: Path) -> None:
    case = Case(tmp_path)
    case.write(".gitattributes", "*.txt text eol=crlf\n")
    case.commit()
    copy = case.start()
    assert b"\r\n" in (copy / "a.txt").read_bytes()
    assert case.changes().files == ()
    (copy / "a.txt").write_bytes(b"one\r\ntwo\r\nthree\r\n")
    (file,) = case.changes().files
    assert (file.added, file.removed) == (1, 0)


@pytest.mark.parametrize("limit, value", [("ENTRIES", 5), ("CHANGED", 1), ("CHANGED_BYTES", 40)])
def test_there_are_limits(case: Case, monkeypatch: pytest.MonkeyPatch, limit: str, value: int) -> None:
    for number in range(2):
        (case.copy / f"new{number}").write_text("x" * 30)
    monkeypatch.setattr(agent_results, limit, value)
    with denied("agent_changes_too_large"):
        case.changes()


def test_a_long_list_is_cut_and_says_so(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    for number in range(5):
        (case.copy / f"new{number}").write_text(f"{'x' * 100}\n")
    monkeypatch.setattr(agent_results, "SHOWN", 3)
    monkeypatch.setattr(agent_results, "ALL_CHARS", 550)
    found = case.changes()
    assert found.count == 5 and len(found.files) == 3
    assert [file.text is None for file in found.files] == [False, False, True]
    assert len(git(case.project, "diff", "--name-only", "main", case.take().branch).splitlines()) == 5  # All of them.


def test_the_project_can_go_on_in_the_meantime(case: Case) -> None:
    (case.copy / "a.txt").write_text("agent\n")
    base = git(case.project, "rev-parse", "HEAD")
    case.write("mine.txt", "mine\n")
    head = case.commit()
    case.write("a.txt", "not committed\n")
    taken = case.take()
    assert git(case.project, "rev-parse", f"{taken.branch}^") == base and git(case.project, "rev-parse", "HEAD") == head
    assert (case.project / "a.txt").read_text() == "not committed\n"


def test_a_project_without_the_commit_is_refused(case: Case) -> None:
    (case.copy / "a.txt").write_text("agent\n")
    subprocess.run(("rm", "-rf", str(case.project / ".git")), check=True)
    git(case.project, "init", "-q", "-b", "main")
    case.write("other", "x")
    case.commit()
    with denied("agent_base_gone"):
        case.changes()


def test_a_shallow_project_and_a_second_worktree_work(tmp_path: Path) -> None:
    case = Case(tmp_path)
    case.write("a.txt", "second\n")
    case.commit()
    shallow = tmp_path / "shallow"
    git(tmp_path, "clone", "-q", "--depth=1", f"file://{case.project}", str(shallow))
    git(shallow, "worktree", "add", "-q", "-b", "side", str(tmp_path / "side"))
    for project in (shallow, tmp_path / "side"):
        case.project, case.id = project, str(uuid4())
        (case.start() / "a.txt").write_text("agent\n")
        assert short(case.changes()) == {"a.txt": "CHANGED"}
        assert git(project, "show", f"{case.take().branch}:a.txt") == "agent"
        assert git(project, "fsck") == ""


def test_a_branch_that_cannot_be_made_changes_nothing(case: Case) -> None:
    (case.copy / "a.txt").write_text("agent\n")
    git(case.project, "branch", "panestria")  # Git cannot have `panestria/…` next to it.
    refs = git(case.project, "for-each-ref")
    with denied("agent_branch_not_made"):
        case.take()
    assert git(case.project, "for-each-ref") == refs


def test_a_branch_that_somebody_made_just_now_stays(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    (case.copy / "a.txt").write_text("agent\n")
    git(case.project, "branch", f"panestria/{case.id[:8]}")
    works = AgentResults._owners

    def late(self: AgentResults, work: Any, step: str, *args: str, **more: Any) -> str:
        return "" if step == "for-each-ref" else works(self, work, step, *args, **more)

    monkeypatch.setattr(AgentResults, "_owners", late)
    with denied("agent_branch_not_made"):
        case.take()
    assert git(case.project, "rev-parse", f"panestria/{case.id[:8]}") == git(case.project, "rev-parse", "HEAD")


def test_git_looks_at_the_objects_before_the_project_gets_them(case: Case) -> None:
    (case.copy / ".gitmodules").write_text('[submodule "x"]\n\tpath = x\n\turl = -u./program\n')  # A known trick.
    before = case.state()
    with denied("agent_branch_not_made"):
        case.take()
    assert case.state() == before


def test_a_project_can_lie_in_a_folder_with_a_strange_name(tmp_path: Path) -> None:
    strange = tmp_path / '#a "b" : ü'
    strange.mkdir()
    case = Case(strange)
    (case.start() / "a.txt").write_text("agent\n")
    assert git(case.project, "show", f"{case.take().branch}:a.txt") == "agent"


def test_very_deep_folders_and_a_slow_disk_end(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    (case.copy / "1" / "2" / "3" / "4").mkdir(parents=True)
    (case.copy / "1" / "2" / "3" / "4" / "file").write_text("x")
    (case.copy / "1" / "2" / "file").write_text("x")
    monkeypatch.setattr(agent_results, "DEPTH", 2)
    found = case.changes()
    assert short(found) == {"1/2/file": "ADDED"} and found.left_out == ("1/2/3",)
    monkeypatch.setattr(agent_results._Copy, "stage", lambda _self, _wanted: [])
    works = agent_results._Copy.names

    def late(self: Any) -> set[str]:
        self._work.until = 0.0
        return works(self)

    monkeypatch.setattr(agent_results._Copy, "names", late)
    monkeypatch.setattr(AgentResults, "_named", lambda *_args: pytest.fail("it went on"))
    with denied("agent_changes_not_read"):
        case.changes()


def test_the_files_can_change_while_they_are_read(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    """The agent puts a link where a file was, after its name was read."""
    outside = case.tmp / "outside"
    outside.write_text("PRIVATE")
    (case.copy / "a.txt").write_text("changed\n")
    opens = os.open

    def swapped(path: object, *args: object, **kwargs: object) -> int:
        if path == "a.txt" and kwargs.get("dir_fd") is not None:
            with suppress(FileNotFoundError):
                (case.copy / "a.txt").unlink()
            (case.copy / "a.txt").symlink_to(outside)
        return opens(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(agent_results.os, "open", swapped)
    with denied("agent_changes_not_read"):
        case.changes()


def test_without_a_copy_there_is_nothing_to_look_at(case: Case) -> None:
    with denied("agent_copy_missing"):
        case.results.changes(str(uuid4()), str(case.project))
