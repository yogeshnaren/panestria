"""The sign-in to an agent in its real container. The program is a stand-in: no Codex, no account and no internet."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from agent_container_support import FIXTURES, OFFERED, SIGNED_IN, SMALL, docker, sha256, soon, stand_in
from panestria.brokers.harness.codex_sign_in import CodexSignIn
from panestria.contracts.threads import SignInPage
from panestria.execution.agent_programs import AgentPrograms
from panestria.execution.agent_sign_in import AgentSignIn, run_name
from panestria.sandbox import agent_container
from panestria.sandbox.agent_container import ENVIRONMENT, PROGRAMS, STATE

pytestmark = pytest.mark.docker_boundary
CHILD = FIXTURES / "agent_sign_in_child.py"


class Case:
    def __init__(self, folder: Path) -> None:
        self.folder, self.root, self.names = folder, folder / "agents", set[str]()
        self.kept = self.root / "sign-in/codex"

    def steps(self, *steps: Any) -> dict[str, Any]:
        """The project of this container is empty, so the steps come as a second program."""
        installed = self.folder / "installed"
        installed.mkdir(exist_ok=True)
        shutil.copy(FIXTURES / "fake_codex.py", installed)
        (installed / "steps.json").write_text(json.dumps([*OFFERED, *steps]))
        versions = {"0.163.0": {name: sha256(installed / name) for name in ("fake_codex.py", "steps.json")}}
        AgentPrograms(self.root / "programs").keep(versions, installed)
        program = ("/usr/local/bin/python", "-I", f"{PROGRAMS}/fake_codex.py", f"{PROGRAMS}/steps.json", "/tmp/record")
        return {"versions": versions, "argv": program}

    def sign_in(self, changed: dict[str, Any], during: Any = lambda: None) -> None:
        def show(_offer: SignInPage) -> None:
            self.names |= set(self.containers())
            during()

        pin = stand_in(sign_in="auth.json", signs_in=CodexSignIn, **changed)
        AgentSignIn(self.root, agents={"codex": pin}, limits=SMALL).sign_in("codex", show, seconds=20)

    def child(self, changed: dict[str, Any]) -> subprocess.Popen[str]:
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
        told = [sys.executable, str(CHILD), json.dumps([str(self.root), changed])]
        child = subprocess.Popen(told, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        assert child.stdout is not None and child.stdout.readline() == "offered\n"
        self.names |= set(self.containers())
        return child

    def containers(self, *more: str) -> list[str]:
        """Those of this test. Others may come and go at any time."""
        mine = f"label=panestria.run={run_name(self.kept, self.root).run}"
        kind = ("--filter", "label=panestria.purpose=agent")
        return docker("ps", *more, "--quiet", "--no-trunc", "--filter", mine, *kind).split()

    def nothing_is_left(self) -> bool:
        return not agent_container.using(self.root)


@pytest.fixture
def case(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Case]:
    case = Case(tmp_path_factory.mktemp("c"))
    yield case
    for run in {left.run for left in agent_container.using(case.root)}:
        assert agent_container.remove(run)
    assert case.nothing_is_left()


def test_the_program_signs_in_and_sees_nothing_else(case: Case, docker_way: str) -> None:
    seen = f"(ls -A . {STATE}; ls {Path.home()}; env | sort) > {STATE}/auth.json 2>&1"

    def during() -> None:
        (container,) = json.loads(docker("inspect", *case.containers()))
        mounted = {each["Destination"]: each["RW"] for each in container["Mounts"]}
        assert {name for name, writable in mounted.items() if writable} == {
            f"{STATE}/auth.json",
            str(case.kept / "new/empty"),
        }
        assert not (case.kept / "auth.json").exists()

    case.sign_in(case.steps(["run", seen], *SIGNED_IN), during)
    assert case.nothing_is_left() and sorted(path.name for path in case.kept.iterdir()) == ["auth.json", "lock"]
    said = (case.kept / "auth.json").read_text()
    assert said.startswith(f".:\n\n{STATE}:\nauth.json\nls: cannot access '{Path.home()}'")
    environment = dict(line.split("=", 1) for line in said.splitlines() if "=" in line)
    assert {name: environment.get(name) for name in ENVIRONMENT} == ENVIRONMENT


def test_a_sign_in_that_is_killed_is_ended_by_the_next_one(case: Case) -> None:
    child = case.child(case.steps(["sleep", 600]))
    child.kill()
    child.communicate()
    assert len(case.containers()) == 1 and (case.kept / "new/auth.json").exists()
    case.sign_in(case.steps(["run", f"echo new > {STATE}/auth.json"], *SIGNED_IN))
    assert case.nothing_is_left() and len(case.names) == 2
    assert (case.kept / "auth.json").read_text() == "new\n" and not (case.kept / "new").exists()


def test_the_program_ends_by_itself_when_its_reader_is_killed(case: Case) -> None:
    """As Codex does: it ends when nobody talks to it any more, so it does not wait for the owner for ever."""
    child = case.child(case.steps())
    child.kill()
    child.communicate()
    soon(lambda: not case.containers())


def test_nothing_is_left_after_ctrl_c(case: Case) -> None:
    child = case.child(case.steps(["sleep", 600]))
    child.send_signal(signal.SIGINT)
    _, said = child.communicate(timeout=30)
    assert "KeyboardInterrupt" in said and child.returncode != 0
    assert case.nothing_is_left() and [path.name for path in case.kept.iterdir()] == ["lock"]
