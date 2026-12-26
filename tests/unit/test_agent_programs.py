"""Panestria's own copies of the vendors' programs. The programs here are only text."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from panestria.cli import agents
from panestria.cli.main import app
from panestria.execution import agent_programs
from panestria.execution.agent_launcher import AGENTS
from panestria.execution.agent_programs import AgentPrograms
from panestria.kernel.errors import KernelDenied

TEXTS = {"codex": b"the program", "codex-code-mode-host": b"the second program"}
FILES = {name: hashlib.sha256(text).hexdigest() for name, text in TEXTS.items()}


@pytest.fixture
def installed(tmp_path: Path) -> Path:
    folder = tmp_path / "installed"
    folder.mkdir()
    for name, text in TEXTS.items():
        (folder / name).write_bytes(text)
        (folder / name).chmod(0o755)
    return folder


@pytest.fixture
def programs(tmp_path: Path) -> AgentPrograms:
    return AgentPrograms(tmp_path / "home" / "agents" / "programs")


def kept(tmp_path: Path) -> dict[str, bytes]:
    folder = tmp_path / "home/agents/programs"
    return {path.name: path.read_bytes() for path in folder.iterdir()} if folder.exists() else {}


def denied(code: str) -> Any:
    return pytest.raises(KernelDenied, match=f"^{code}$")


ALL = {FILES[name]: text for name, text in TEXTS.items()}


def test_a_copy_is_private_and_nobody_changes_it_by_mistake(
    programs: AgentPrograms, installed: Path, tmp_path: Path
) -> None:
    programs.keep(FILES, installed)
    programs.keep(FILES, installed)  # Once more, for example after a copy was damaged.
    assert kept(tmp_path) == ALL
    paths = programs.paths(FILES)
    assert {name: path.read_bytes() for name, path in paths.items()} == TEXTS
    assert {path.stat().st_mode & 0o777 for path in paths.values()} == {0o500}
    assert paths["codex"].parent.stat().st_mode & 0o777 == 0o700
    (installed / "codex").write_text("the owner has a newer one")
    assert programs.paths(FILES)["codex"].read_bytes() == TEXTS["codex"]


@pytest.mark.parametrize("name", TEXTS)
@pytest.mark.parametrize("what", ["another", "missing"])
def test_only_a_complete_and_tested_program_is_kept(
    programs: AgentPrograms, installed: Path, tmp_path: Path, name: str, what: str
) -> None:
    if what == "another":
        (installed / name).write_text("another version")
    else:
        (installed / name).unlink()
    with denied("agent_program_not_tested" if what == "another" else "agent_program_not_installed"):
        programs.keep(FILES, installed)
    assert kept(tmp_path).items() <= ALL.items() and FILES[name] not in kept(tmp_path)
    with denied("agent_program_missing"):
        programs.paths(FILES)
    with denied("agent_program_not_installed"):
        programs.keep(FILES, installed / name / "below")


def test_what_is_not_used_any_more_is_removed(programs: AgentPrograms, installed: Path, tmp_path: Path) -> None:
    programs.keep(FILES, installed)
    folder = tmp_path / "home/agents/programs"
    (folder / ("0" * 64)).write_text("an older version")
    (folder / "notes").write_text("not a program")
    for name, age in ((".new-killed", 2 * 3600), (".new-at-work", 60)):
        (folder / name).mkdir()
        os.utime(folder / name, (time.time() - age,) * 2)
    programs.forget_others(FILES.values())
    assert {path.name for path in folder.iterdir()} == {*FILES.values(), "notes", ".new-at-work"}


# The command.


@pytest.fixture
def owner(tmp_path: Path, installed: Path, monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    monkeypatch.setenv("PANESTRIA_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(agents, "AGENTS", {"codex": replace(AGENTS["codex"], files=FILES)})
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "codex").symlink_to(installed / "codex")  # As the vendor installs it.
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    return monkeypatch


def test_the_command_finds_what_the_owner_has_installed(owner: pytest.MonkeyPatch, tmp_path: Path) -> None:
    old = tmp_path / "home/agents/programs" / ("0" * 64)
    old.parent.mkdir(mode=0o700, parents=True)
    old.write_text("an older version")
    done = CliRunner().invoke(app, ["agents", "add", "codex"])
    assert (done.exit_code, json.loads(done.stdout)) == (0, {"agent": "codex", "version": "0.163.0"})
    assert kept(tmp_path) == ALL


def test_the_command_takes_a_folder(owner: pytest.MonkeyPatch, installed: Path, tmp_path: Path) -> None:
    owner.setenv("PATH", "")
    arguments = ["agents", "add", "codex"]
    refused = CliRunner().invoke(app, arguments)
    said = {"code": "agent_program_not_installed", "agent": "codex", "tested_version": "0.163.0"}
    assert (refused.exit_code, json.loads(refused.stderr), kept(tmp_path)) == (2, said, {})
    assert CliRunner().invoke(app, [*arguments, "--from", str(installed)]).exit_code == 0
    assert kept(tmp_path) == ALL


def test_a_person_gets_sentences(owner: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    owner.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    agents.add_command(agents.Agent.codex)
    said = capsys.readouterr().out
    assert said.startswith("Codex 0.163.0 is tested with Panestria") and "cannot start it yet" in said


def test_every_agent_with_a_program_can_be_added() -> None:
    assert {agent.value for agent in agents.Agent} == set(AGENTS)
    assert agent_programs.folder_of("sh").is_dir()
