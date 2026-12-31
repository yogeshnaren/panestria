"""What an agent changed, and the branch with it. Real Git, real folders; the agent is this test."""

from __future__ import annotations

import io
import json
import os
import subprocess
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from panestria.contracts.threads import Changes, TakenChanges
from panestria.execution import agent_results
from panestria.execution.agent_copies import ProjectCopies, StepFailed
from panestria.execution.agent_results import AgentResults
from panestria.kernel.errors import KernelDenied
from panestria.kernel.threads import ThreadRun


def git(folder: Path, *args: str, check: bool = True) -> str:
    who = ("-c", "user.name=Owner", "-c", "user.email=owner@example.invalid")
    env = {"PATH": "/usr/bin:/bin", "HOME": str(folder), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
    return subprocess.run(
        ("git", *who, *args), cwd=folder, env=env, check=check, capture_output=True, text=True
    ).stdout.strip()


class Case:
    def __init__(self, tmp: Path, *how: str) -> None:
        self.tmp, self.project = tmp, tmp / "project"
        self.project.mkdir()
        git(self.project, "init", "-q", "-b", "main", *how)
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

    def take(self, tree: str | None = None) -> TakenChanges:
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
    assert (files["src/b.py"].was, files["src/b.py"].is_now) == ("FILE", "PROGRAM")
    assert (files["a.txt"].was, files["a.txt"].is_now) == ("FILE", "FILE")
    assert (files["picture"].text, files["picture"].unseen, files["picture"].added) == (None, "NO_TEXT", None)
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


def test_it_says_what_became_a_program(case: Case) -> None:
    (case.copy / "a.txt").chmod(0o700)
    (case.copy / "run.sh").write_text("#!/bin/sh\nls\n")  # It was one before.
    (case.copy / "old.txt").chmod(0o611)  # Only for others, which Git does not count.
    assert {file.path: (file.was, file.is_now) for file in case.changes().files} == {
        "a.txt": ("FILE", "PROGRAM"),
        "run.sh": ("PROGRAM", "PROGRAM"),
    }
    (case.copy / "run.sh").write_text("#!/bin/sh\n")
    (case.copy / "run.sh").chmod(0o600)
    (case.copy / "a.txt").unlink()
    (case.copy / "a.txt").symlink_to("run.sh")
    found = {file.path: file for file in case.changes().files}
    assert {path: (file.was, file.is_now) for path, file in found.items()} == {
        "a.txt": ("FILE", "LINK"),
        "run.sh": ("PROGRAM", "FILE"),
    }
    assert "@@" not in (found["run.sh"].text or "") and found["run.sh"].text  # Only the page can say it in words.


def test_a_branch_gets_exactly_what_the_owner_saw(case: Case) -> None:
    (case.copy / "a.txt").write_text("new\n")
    (case.copy / "run.sh").unlink()
    (case.copy / "link").symlink_to("a.txt")
    head = git(case.project, "rev-parse", "HEAD")
    seen = case.changes()
    assert seen.branch is None
    _, _, status = case.state()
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
    assert case.changes().branch == taken.branch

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
    assert all((file.was, file.is_now) == ("NONE", "LINK") for file in found.files if file.kind == "ADDED")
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
    found = case.changes()
    assert found.files == () and set(found.left_out) == {"pipe", "a.txt", "old.txt", "other", "src/.GIT"}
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
    assert [file.unseen for file in found.files] == [None, None, "TOGETHER"]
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
    git(case.project, "branch", "panestria/a\u2028b")
    git(case.project, "branch", f"panestria/{case.id[:8]}")
    assert case.take().branch.endswith("-2")
    git(case.project, "branch", "-D", f"panestria/{case.id[:8]}-2")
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


def test_a_name_cannot_hide_anything(case: Case) -> None:
    """Names that mean something else to Git or to Python: a line end, a pattern, bytes that are no text."""
    for name in ("evil\r.py", "two\r\nlines", ":!x", ":(exclude)a.txt", ":/a.txt", " a\tb ", '"q"', "-n", "ü"):
        path = case.copy / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"This is {name!r}\n")
    (case.copy / "debug\r.log").write_text("x")
    strange = os.path.join(os.fsencode(case.copy), b"\xff")
    with open(strange, "w") as file:
        file.write("strange\n")
    os.mkfifo(os.path.join(os.fsencode(case.copy), b"pipe\xff"))
    (case.copy / "bytes").write_bytes(b"no text: \xff\n")
    found = case.changes()
    assert found.left_out == ("pipe⟨0xFF⟩",) and found.count == 11
    assert all(file.kind == "ADDED" and file.added == 1 and file.text for file in found.files)
    assert {file.path for file in found.files} >= {"evil\r.py", "two\r\nlines", ":!x", ":/a.txt", "⟨0xFF⟩"}
    json.dumps([found.left_out, *(file.text for file in found.files)], ensure_ascii=False).encode()
    subprocess.run(("git", "add", "-A"), cwd=case.copy, check=True)  # This agent is harmless.
    assert git(case.copy, "write-tree") == found.tree


def test_a_name_that_is_no_text_can_be_deleted(tmp_path: Path) -> None:
    case = Case(tmp_path)
    strange = os.path.join(os.fsencode(case.project), b"\xfe")
    with open(strange, "w"):
        pass
    case.commit()
    os.unlink(os.path.join(os.fsencode(case.start()), b"\xfe"))
    assert short(case.changes()) == {"⟨0xFE⟩": "DELETED"}


def test_a_change_of_line_ends_only_can_be_seen(case: Case) -> None:
    (case.copy / "a.txt").write_bytes(b"one\r\ntwo\n")
    (file,) = case.changes().files
    assert file.text is not None and file.text.endswith("-one\n+one\r\n two\n")


def test_work_in_a_repository_inside_of_the_project_is_named(tmp_path: Path) -> None:
    case = Case(tmp_path)
    head = git(case.project, "rev-parse", "HEAD")
    for name in ("libs/one", "libs/two", "three"):
        git(case.project, "update-index", "--add", "--cacheinfo", f"160000,{head},{name}")
    git(case.project, "commit", "-q", "-m", "submodules")
    copy = case.start()
    assert (copy / "libs" / "one").is_dir()
    assert (case.changes().count, case.changes().left_out) == (0, ())
    (copy / "libs" / "one" / "new.py").write_text("x")
    (copy / "libs" / "two").rmdir()
    (copy / "three").rmdir()
    (copy / "three").symlink_to("a.txt")
    found = case.changes()
    assert short(found) == {"three": "CHANGED"} and found.left_out == ("libs/one", "libs/two")


def test_work_in_a_repository_is_named_whatever_the_agent_does_around_it(tmp_path: Path) -> None:
    case = Case(tmp_path)
    head = git(case.project, "rev-parse", "HEAD")
    git(case.project, "update-index", "--add", "--cacheinfo", f"160000,{head},libs/one")
    case.write(".gitignore", "libs/\n")  # What the project has in there is not ignored.
    git(case.project, "add", ".gitignore")
    git(case.project, "commit", "-q", "-m", "submodule")
    one = case.start() / "libs" / "one"
    one.chmod(0)
    assert (case.changes().count, case.changes().left_out) == (0, ("libs/one",))
    one.chmod(0o700)
    (one / "closed").mkdir(mode=0)
    assert (case.changes().count, case.changes().left_out) == (0, ("libs/one",))
    (one / "closed").rmdir()
    one.rmdir()
    os.mkfifo(one)
    assert case.changes().left_out == ("libs/one",)
    one.unlink()
    one.parent.rmdir()
    assert (case.changes().count, case.changes().left_out) == (0, ("libs/one",))
    one.parent.write_text("a file\n")
    found = case.changes()
    assert short(found) == {"libs": "ADDED", "libs/one": "DELETED"}
    assert found.left_out == () and case.take().branch


def test_a_project_with_other_hashes_works(tmp_path: Path) -> None:
    case = Case(tmp_path, "--object-format=sha256")
    copy = case.start()
    (copy / "link").symlink_to("a.txt")
    assert short(case.changes()) == {"link": "ADDED"}
    (copy / "a.txt").write_text("agent\n")
    assert git(case.project, "show", f"{case.take().branch}:a.txt") == "agent"
    assert len(case.changes().tree) == 64


@pytest.mark.parametrize("hashes", ["sha1", "sha256"])
def test_only_what_differs_is_copied_for_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hashes: str) -> None:
    case = Case(tmp_path, f"--object-format={hashes}")
    (case.project / "link").symlink_to("a.txt")
    case.write("big", "x" * 5000)
    case.commit()
    copy = case.start()
    monkeypatch.setattr(agent_results, "CHANGED_BYTES", 1000)
    assert case.changes().count == 0  # A project may be bigger than the limit for changes.
    monkeypatch.setattr(agent_results._Copy, "_copy", lambda *args: pytest.fail(str(args[1])))
    monkeypatch.setattr(agent_results, "_RULES", ())
    assert case.changes().count == 0
    (copy / "big").chmod(0o755)
    with pytest.raises(pytest.fail.Exception, match="big"):
        case.changes()


def test_many_files_with_rules_do_not_fill_the_disk(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_results, "RULES_BYTES", 100)
    monkeypatch.setattr(agent_results, "CHANGED_BYTES", 300)
    (case.copy / "node_modules" / "big").mkdir(parents=True)
    with open(case.copy / "node_modules" / "big" / ".gitattributes", "wb") as sparse:
        sparse.truncate(2**33)
    assert case.changes().count == 0
    for number in range(5):
        (case.copy / "node_modules" / str(number)).mkdir()
        (case.copy / "node_modules" / str(number) / ".gitignore").write_text("x" * 90)
    with denied("agent_changes_too_large"):
        case.changes()


def test_big_rules_do_not_reach_git(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_results, "RULES_BYTES", 100)
    (case.copy / ".gitattributes").write_text("*.txt text\n" * 100)
    (case.copy / ".gitignore").write_text("*.txt\n" * 100)
    (case.copy / "new.txt").write_text("x\n")
    found = case.changes()
    assert short(found) == {"new.txt": "ADDED"} and found.left_out == (".gitattributes", ".gitignore")


def test_too_many_new_files_are_refused_before_they_are_copied(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    for number in range(50):
        (case.copy / f"new{number}").write_text("x")
    copied = []
    works = agent_results._Copy._copy
    monkeypatch.setattr(agent_results._Copy, "_copy", lambda *args: (copied.append(args[1]), works(*args))[1])
    monkeypatch.setattr(agent_results, "CHANGED", 3)
    with denied("agent_changes_too_large"):
        case.changes()
    assert len(copied) < 10


def test_a_file_that_grows_while_it_is_read_ends(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    (case.copy / "a.txt").write_text("12345\n")
    works = agent_results._opened

    @contextmanager
    def grows(name: str, at: int) -> Iterator[Any]:
        with works(name, at) as (source, about):
            if name == "a.txt":
                with open(case.copy / "a.txt", "a") as more:
                    more.write("more\n")
            yield source, about

    monkeypatch.setattr(agent_results, "_opened", grows)
    (file,) = case.changes().files
    assert file.text is not None and file.text.count("more") == 1  # What came while it was compared, and nothing later.


def test_a_big_file_does_not_take_longer_than_allowed(case: Case) -> None:
    work: Any = SimpleNamespace(until=0.0)
    with pytest.raises(StepFailed, match="too long"):
        list(agent_results._Copy(case.copy, {}, work)._parts(io.BytesIO(b"x"), 1))


def test_a_deletion_waits_for_a_look(case: Case) -> None:
    with ThreadPoolExecutor(1) as other:
        with case.copies.alone(case.id):
            deleting = other.submit(case.copies.delete, case.id.upper())
            time.sleep(0.2)
            assert not deleting.done() and case.copy.is_dir()
        deleting.result(5)
    assert not case.copy.exists()
    case.start()


def test_long_texts_do_not_push_out_a_short_one(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    for number in range(6):
        (case.copy / f"a{number}").write_text("x\n" * 100)
    (case.copy / "long").write_text("x\n" * 500)
    (case.copy / "z.sh").write_text("curl example.invalid\n")
    (case.copy / "zz").symlink_to("/etc/passwd")
    monkeypatch.setattr(agent_results, "SHOWN_CHARS", 1000)
    monkeypatch.setattr(agent_results, "ALL_CHARS", 1800)
    files = {file.path: file for file in case.changes().files}
    assert list(files) == ["a0", "a1", "a2", "a3", "a4", "a5", "long", "z.sh", "zz"]
    assert "+curl example.invalid" in (files["z.sh"].text or "") and "+/etc/passwd" in (files["zz"].text or "")
    assert {file.unseen for path, file in files.items() if path.startswith("a")} == {None, "TOGETHER"}
    assert files["long"].unseen == "LONG" and all(
        (file.text is None) == (file.unseen is not None) for file in files.values()
    )
    for number in range(6):
        (case.copy / f"a{number}").write_text("x" * 700 + "\n")  # One line can be long, too.
    (case.copy / "z.sh").write_text("curl example.invalid\n" * 5)
    files = {file.path: file for file in case.changes().files}
    assert files["z.sh"].text and [files[f"a{number}"].unseen for number in range(6)].count("TOGETHER") == 5


def test_other_bytes_do_not_look_alike(case: Case) -> None:
    case.copy.joinpath("a.txt").write_bytes(b"caf\xe8 \xff\xfe\n")
    (file,) = case.changes().files
    assert file.text is not None and "+caf⟨0xE8⟩ ⟨0xFF⟩⟨0xFE⟩\n" in file.text


def test_a_big_text_is_not_compared(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    (case.copy / "small").write_text("x\n" * 100)
    monkeypatch.setattr(agent_results, "TEXT_BYTES", 1000)
    (case.copy / "big").write_text("x\n" * 1000)
    found = {file.path: (file.added, file.text is None) for file in case.changes().files}
    assert found == {"big": (None, True), "small": (100, False)}
    monkeypatch.setattr(agent_results, "SHOWN_CHARS", 200)
    assert {file.path: (file.added, file.text is None) for file in case.changes().files}["small"] == (100, True)


def test_a_closed_folder_is_named_and_the_rest_can_be_taken(case: Case) -> None:
    for name in ("src", "node_modules"):
        (case.copy / name).mkdir(exist_ok=True)
        (case.copy / name).chmod(0)
    (case.copy / "a.txt").write_text("agent\n")
    found = case.changes()
    assert short(found) == {"a.txt": "CHANGED"} and found.left_out == ("src",)  # Git ignores the other one.
    (case.copy / ".gitignore").write_text("node_modules/\nsrc/\n")
    assert case.changes().left_out == ("src",)  # The project has files there.
    assert git(case.project, "show", f"{case.take().branch}:src/b.py") == "print(1)"
    for name in ("src", "node_modules"):
        (case.copy / name).chmod(0o700)


def test_the_list_of_what_is_left_out_is_cut_and_says_so(case: Case) -> None:
    for number in range(agent_results.LEFT_OUT + 1):
        os.mkfifo(case.copy / f"pipe{number:02}")
    (case.copy / "node_modules").mkdir()
    git(case.copy / "node_modules", "init", "-q", "package")
    found = case.changes()
    assert len(found.left_out) == agent_results.LEFT_OUT and found.more_left_out and "pipe00" in found.left_out


def test_many_deleted_and_strange_files_are_quick(tmp_path: Path) -> None:
    case = Case(tmp_path)
    for number in range(3000):
        case.write(f"many/{number}", "")
    case.commit()
    copy = case.start()
    for number in range(3000):
        (copy / "many" / str(number)).unlink()
        os.mkfifo(copy / f"pipe{number}")
    began = time.monotonic()
    assert case.changes().count == 3000 and time.monotonic() - began < 5


def test_a_path_that_is_too_long_is_named(case: Case) -> None:
    folder = os.open(case.copy, os.O_RDONLY)
    for _ in range(30):
        os.mkdir("x" * 200, dir_fd=folder)
        inner = os.open("x" * 200, os.O_RDONLY, dir_fd=folder)
        os.close(folder)
        folder = inner
    os.close(folder)
    (case.copy / "a.txt").write_text("agent\n")
    found = case.changes()
    assert short(found) == {"a.txt": "CHANGED"} and len(found.left_out) == 1
    case.copies.delete(case.id)
    case.start()


def test_any_message_will_do(case: Case) -> None:
    (case.copy / "a.txt").write_text("agent\n")
    seen = case.changes()
    taken = case.results.take(case.id, str(case.project), seen.tree, "a\0b \ud800 ü")
    assert git(case.project, "log", "-1", "--format=%s", taken.branch) == "ab ? ü"


def test_the_same_contents_on_another_commit_are_another_branch(case: Case) -> None:
    (case.copy / "a.txt").write_text("agent\n")
    seen = case.changes()
    case.take(seen.tree)
    other = git(case.project, "commit-tree", seen.tree, "-m", "mine")  # Without a parent.
    git(case.project, "update-ref", f"refs/heads/panestria/{case.id[:8]}", other)
    assert case.take(seen.tree).branch == f"panestria/{case.id[:8]}-2"


def test_asking_twice_at_once_gives_one_branch(case: Case) -> None:
    (case.copy / "a.txt").write_text("agent\n")
    seen = case.changes()
    with ThreadPoolExecutor(4) as several:
        taken = set(several.map(lambda _: case.take(seen.tree), range(8)))
    assert len({one.branch for one in taken}) == 1
    assert git(case.project, "for-each-ref", "refs/heads/panestria").count("\n") == 0


def test_the_files_can_be_deleted_while_somebody_looks(case: Case) -> None:
    (case.copy / "a.txt").write_text("agent\n")

    def look(_: int) -> None:
        with suppress(KernelDenied):
            assert case.changes().count == 1

    with ThreadPoolExecutor(4) as several:
        for _ in range(8):
            looks = several.map(look, range(4))
            time.sleep(0.02)
            case.copies.delete(case.id)  # Never an error.
            list(looks)
            case.copies.delete(case.id)
            (case.start() / "a.txt").write_text("agent\n")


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


@pytest.mark.parametrize("what", ["link", "pipe"])
def test_the_files_can_change_while_they_are_read(case: Case, monkeypatch: pytest.MonkeyPatch, what: str) -> None:
    """The agent puts something else where a file was, after Panestria saw the file."""
    outside = case.tmp / "outside"
    outside.write_text("PRIVATE")
    path = case.copy / "a.txt"
    path.write_text("changed\n")
    opens = os.open

    def swapped(name: Any, *args: Any, **kwargs: Any) -> int:
        if name == "a.txt" and kwargs.get("dir_fd") is not None:
            path.unlink()
            if what == "link":
                path.symlink_to(outside)
            else:
                os.mkfifo(path)
        return opens(name, *args, **kwargs)

    # A reader that waits for the pipe would wait for ever. This one makes it an error.
    waits = threading.Timer(5, lambda: opens(path, os.O_WRONLY | os.O_NONBLOCK))
    waits.start()
    monkeypatch.setattr(agent_results.os, "open", swapped)
    began = time.monotonic()
    if what == "link":
        with denied("agent_changes_not_read"):
            case.changes()
    else:
        assert (case.changes().count, case.changes().left_out) == (0, ("a.txt",))
    waits.cancel()
    assert time.monotonic() - began < 4


def test_without_a_copy_there_is_nothing_to_look_at(case: Case) -> None:
    with denied("agent_copy_missing"):
        case.results.changes(str(uuid4()), str(case.project))
