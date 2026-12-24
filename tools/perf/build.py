"""Build: Git snapshot and capture, one check in a sandbox, and the sandbox launcher alone."""

from __future__ import annotations

import json
import os
import random
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

from common import CannotMeasure, Report, timed

from panestria.sandbox import compiled
from panestria.sandbox.profiles import SandboxProfile
from panestria.sandbox.runner import DockerSandbox
from panestria.verification.candidate import capture_candidate
from panestria.verification.git_snapshot import materialize

PYTHON = "/usr/local/bin/python"
# The limits of a worker's commands (execution/scoped_bash.py) and of the final check (verification/sandboxed.py).
WORKER = replace(SandboxProfile(), uid=os.getuid(), gid=os.getgid())
FINAL = replace(WORKER, name="restricted-offline", cpu_nanos=1_000_000_000, pids=64)


def measure_git(report: Report, folder: Path, quick: bool) -> None:
    files, rounds = (60, 1) if quick else (1900, 3)
    for name, title, own_folders in (("few", "few folders", False), ("many", "many folders", True)):
        repository, base, head = synthetic_repository(folder / name, files, own_folders=own_folders)
        samples = []
        for number in range(rounds):
            target = folder / f"{name}-snapshot-{number}"
            samples += timed(1, materialize, repository, base, head, target)
            shutil.rmtree(target)
        report.add(f"snapshot_{name}", f"Snapshot of {files} files, {title}", "ms", samples)

        workspace = folder / f"{name}-workspace"
        materialize(repository, head, head, workspace)
        paths = sorted(path for path in workspace.rglob("*") if path.is_file())
        for path in paths:
            path.chmod(0o600)
        for number, path in enumerate(paths[:3]):
            path.write_text(f"changed = {number}\n")
        samples = timed(rounds, capture_candidate, repository, head, workspace)
        report.add(f"capture_{name}", f"Capture of {files} files with three changes, {title}", "ms", samples)


def synthetic_repository(folder: Path, files: int, *, own_folders: bool) -> tuple[Path, str, str]:
    """A bare repository with two commits. With ``own_folders``, every seventh file has a folder of its own."""
    chance = random.Random(7)
    work, bare = folder / "work", folder / "repository.git"
    for i in range(files):
        path = work / f"pkg{i % 20}" / (f"own{i}" if own_folders and i % 7 == 0 else "") / f"mod{i}.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = (f"def f{i}_{k}(x): return x + {chance.randrange(10**6)}" for k in range(chance.randrange(20, 200)))
        path.write_text("\n".join(lines))
    person = {
        f"GIT_{role}_{key}": "synthetic@example.invalid"
        for role in ("AUTHOR", "COMMITTER")
        for key in ("NAME", "EMAIL")
    }
    environment = {**os.environ, **person, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}

    def git(*arguments: str) -> str:
        command = ["git", "-C", str(work), *arguments]
        return subprocess.run(command, check=True, env=environment, capture_output=True, text=True).stdout.strip()

    git("init", "--quiet")
    git("add", ".")
    git("commit", "--quiet", "--message", "base")
    base = git("rev-parse", "HEAD")
    (work / "pkg0" / ("own0" if own_folders else "") / "mod0.py").write_text("x = 1\n")
    git("commit", "--quiet", "--all", "--message", "change")
    git("clone", "--quiet", "--bare", "--no-hardlinks", ".", str(bare))
    return bare.resolve(), base, git("rev-parse", "HEAD")


class Watched(DockerSandbox):
    """The product's runner. It remembers how the last container was created."""

    created: list[str]

    def _docker(self, args: list[str], **options: Any) -> Any:
        if args[0] == "create":
            self.created = list(args)
        return super()._docker(args, **options)


def measure_sandbox(report: Report, folder: Path, quick: bool) -> None:
    rounds = 2 if quick else 10
    workspace = folder / "sandbox/workspace"
    workspace.mkdir(parents=True)
    # The imports are what a small real test needs; most of its time is Python compiling them.
    (workspace / "test_x.py").write_text(
        "import asyncio, dataclasses, http.client, json, pathlib, subprocess, unittest\n"
        "class T(unittest.TestCase):\n"
        "    def test_a(self): self.assertEqual(1, 1)\n"
    )
    # The compiled library of a prepared installation, but in this benchmark's own folder instead of the home folder.
    compiled.library_directory = lambda: folder / "worker-python" / "library"
    try:
        compiled.prepare_compiled_library()
        time_sandbox(report, workspace, rounds)
    except compiled.CompiledLibraryUnavailable as reason:
        raise CannotMeasure(f"the sandbox's Python library could not be compiled: {reason}") from None
    finally:
        if (folder / "worker-python").exists():
            compiled.remove_copy(folder / "worker-python")


def time_sandbox(report: Report, workspace: Path, rounds: int) -> None:
    sandbox = Watched(workspace.parent)

    def run(profile: SandboxProfile, *argv: str) -> bytes:
        receipt = sandbox.run(workspace, argv, profile)
        if receipt.reason != "completed" or receipt.exit_code != 0:
            raise CannotMeasure(f"the sandbox reported {receipt.reason}: {receipt.output[-300:]!r}")
        return receipt.output

    test = (PYTHON, "-m", "unittest", "-q", "test_x")
    for name, title, profile in (
        ("sandbox_worker", "One trivial check in a worker's sandbox", WORKER),
        ("sandbox_final", "The same check with the limits of the final check", FINAL),
    ):
        run(profile, *test)
        report.add(name, title, "ms", timed(rounds, run, profile, *test))

    # The command that the runner put before the check is the launcher. Time it alone, inside the same sandbox.
    created = sandbox.created
    image = created.index(WORKER.image)
    entry = created[created.index("--entrypoint") + 1]
    launcher = [entry, *created[image + 1 : len(created) - len(test)]]
    code = (
        "import json,subprocess,time\n"
        "t=[]\n"
        f"for _ in range({rounds * 2}):\n"
        f" a=time.perf_counter();subprocess.run({[*launcher, '/bin/true']!r},check=True)\n"
        " t.append((time.perf_counter()-a)*1000);time.sleep(0.1)\n"
        "print(json.dumps(t))"
    )
    samples = json.loads(run(WORKER, PYTHON, "-S", "-c", code))
    report.add("sandbox_launcher", "The sandbox launcher alone, with a worker's limits", "ms", samples)
