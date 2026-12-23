"""The limits file and its rules, and the counts that need no database: Git processes and loaded packages.

The other counts are in tests/integration/test_perf_request_budgets.py. Rules: docs/testing/PERF_BUDGETS.md.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from panestria.verification.candidate import capture_candidate
from panestria.verification.git_snapshot import materialize
from perf_budget_support import BUDGETS, ROOT, Limits, check, limits, problems, started, unexplained_raises


def limits_before_this_change() -> Limits:
    """The limits on the commit that CI compares with, else where this branch left main."""

    def git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=30)

    base = os.environ.get("CI_BASE", "")
    if git("cat-file", "-e", base + "^{commit}").returncode:
        base = git("merge-base", "HEAD", "origin/main").stdout.strip()
    if not base:
        assert not os.environ.get("CI"), "CI has no commit to compare the limits with"
        pytest.skip("No CI_BASE and no origin/main to compare the limits with")
    shown = git("show", f"{base}:{BUDGETS.relative_to(ROOT)}")
    before: Limits = json.loads(shown.stdout)["limits"] if shown.returncode == 0 else {}  # The file is new.
    return before


def test_each_limit_says_what_it_counts() -> None:
    for name, entry in limits().items():
        assert type(entry["limit"]) is int and entry["limit"] >= 0, name
        assert entry["counts"].strip() and set(entry) <= {"limit", "counts", "reason"}, name


def test_a_raised_limit_has_a_reason() -> None:
    raised = unexplained_raises(limits_before_this_change(), limits())
    assert not raised, f"Raised without a new 'reason' in {BUDGETS.name}: {raised}. See docs/testing/PERF_BUDGETS.md."


def test_only_a_new_reason_explains_a_raised_limit() -> None:
    before: Limits = {"a": {"limit": 3}, "b": {"limit": 3, "reason": "An earlier raise."}}
    assert unexplained_raises(before, {"a": {"limit": 3}, "b": {"limit": 2}, "new": {"limit": 9}}) == []
    assert unexplained_raises(before, {"a": {"limit": 4}, "b": {"limit": 4, "reason": "An earlier raise."}}) == [
        "a",
        "b",
    ]
    assert unexplained_raises(before, {"a": {"limit": 4, "reason": " "}}) == ["a"]
    assert unexplained_raises(before, {"b": {"limit": 4, "reason": "Another check."}}) == []


def test_a_count_must_be_exactly_its_limit() -> None:
    allowed: Limits = {"work": {"limit": 3}}
    assert problems({"work": 3}, allowed) == []
    (above,), (below,) = problems({"work": 4}, allowed), problems({"work": 2}, allowed)
    assert "is 4, above its limit of 3" in above and "'reason'" in above
    assert "is 2, below its limit of 3" in below and "set the limit to 2" in below
    assert "has no limit" in problems({"other": 0}, allowed)[0]


def test_git_processes_per_snapshot_and_capture(tmp_path: Path) -> None:
    repository, workspace = tmp_path.resolve() / "protected.git", tmp_path.resolve() / "workspace"
    for number in range(12):
        file = workspace / f"folder{number % 3}/file{number}.txt"
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(f"synthetic {number}\n")

    def git(*args: str) -> str:
        identity = ("-c", "user.name=Synthetic", "-c", "user.email=synthetic@panestria.invalid")
        command = ["git", *identity, f"--git-dir={repository}", f"--work-tree={workspace}", *args]
        env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
        return subprocess.check_output(command, env=env, text=True).strip()

    subprocess.run(["git", "init", "--quiet", "--bare", str(repository)], check=True)
    git("add", "--all")
    git("commit", "--quiet", "--message", "synthetic base")
    base = git("rev-parse", "HEAD")
    (workspace / "folder0/file0.txt").write_text("changed\n")

    with started("git") as capture:
        candidate = capture_candidate(repository, base, workspace)
    with started("git") as snapshot:
        taken = materialize(repository, base, candidate, tmp_path / "snapshot")
    assert len(taken.files) == 12 and taken.changed_paths == ("folder0/file0.txt",)
    check({"Capture of 12 files: git processes": len(capture), "Snapshot of 12 files: git processes": len(snapshot)})


# Prints what the rest of the program loads. The machine's own start-up hooks, such as the
# sitecustomize of Ubuntu's Python, are already loaded before it and do not count.
REPORT = """
import sys
before = set(sys.modules)
import atexit, json
atexit.register(lambda: print("\\n" + json.dumps(sorted({n.partition(".")[0] for n in set(sys.modules) - before}))))
"""
# The same start as the installed `panestria` program.
COMMAND = REPORT + "sys.argv[0] = 'panestria'\nfrom panestria.cli.main import app\napp()"
# Every server also prepares its readiness check at its start, which loads Alembic and the migrations.
# E26 in the efficiency plan ends that. It then removes the line with `assert`.
SERVER = (
    REPORT
    + """
import panestria.api.owner
from panestria.api.health import default_readiness_probe
default_readiness_probe.prepare()
assert "downgrade_guard" in sys.modules, "prepare() hides its errors: the migrations did not load"
"""
)
PROGRAMS = {
    "panestria version": (COMMAND, "version"),
    "panestria ask --help": (COMMAND, "ask", "--help"),
    "panestria db status --help": (COMMAND, "db", "status", "--help"),
    "Server start": (SERVER,),
}


@pytest.mark.parametrize("name", PROGRAMS)
def test_packages_loaded_per_command(tmp_path: Path, name: str) -> None:
    """Third-party packages, not modules: modules differ between Python versions and platforms.

    The environment is almost empty, because coverage would load itself into the new process.
    """
    ran = subprocess.run(
        [sys.executable, "-c", *PROGRAMS[name]],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert ran.returncode == 0, ran.stderr
    # migrations/downgrade_guard.py is Panestria's own; cython_runtime is part of another package, like "_x" below.
    own = {"panestria", "downgrade_guard", "cython_runtime"}
    loaded = set(json.loads(ran.stdout.splitlines()[-1])) - sys.stdlib_module_names - own
    packages = sorted(package for package in loaded if not package.startswith("_"))
    check({f"{name}: third-party packages": len(packages)}, "Loaded: " + ", ".join(packages))
