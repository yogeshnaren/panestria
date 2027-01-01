"""Panestria's own copies of the vendors' programs. The programs here are only text."""

from __future__ import annotations

import hashlib
import json
import os
import stat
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
VERSIONS = {"0.163.0": FILES}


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
    programs.keep(VERSIONS, installed)
    programs.keep(VERSIONS, installed)  # Once more, for example after a copy was damaged.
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
        programs.keep(VERSIONS, installed)
    assert kept(tmp_path).items() <= ALL.items() and FILES[name] not in kept(tmp_path)
    with denied("agent_program_missing"):
        programs.paths(FILES)
    with denied("agent_program_not_installed"):
        programs.keep(VERSIONS, installed / name / "below")


def test_the_copy_is_checked_and_not_what_was_copied(
    programs: AgentPrograms, installed: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner's own program can change at any moment, for example by an update."""
    read, real = list[Path](), agent_programs._sha256
    monkeypatch.setattr(agent_programs, "_sha256", lambda path: read.append(path) or real(path))
    programs.keep(VERSIONS, installed)
    assert {path.name for path in read} == set(TEXTS)
    assert {path.parent.parent for path in read} == {tmp_path / "home/agents/programs"}
    assert all(path.parent.name.startswith(".new-") for path in read)  # So that it is found after a kill.


@pytest.mark.parametrize("what", ["open to others", "a link", "a file"])
def test_a_folder_that_is_not_private_is_not_used(
    programs: AgentPrograms, installed: Path, tmp_path: Path, what: str
) -> None:
    folder = tmp_path / "home/agents/programs"
    folder.parent.mkdir(mode=0o700, parents=True)
    if what == "a link":
        folder.symlink_to(installed)
    elif what == "a file":
        folder.touch()
    else:
        folder.mkdir()
        folder.chmod(0o755)
    with denied("agent_state_not_private"):
        programs.keep(VERSIONS, installed)


def test_two_commands_can_clean_up_at_the_same_time(
    programs: AgentPrograms, installed: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    programs.keep(VERSIONS, installed)
    folder = tmp_path / "home/agents/programs"
    listed = [folder / ("0" * 64), folder / ".new-of-another", *folder.iterdir()]
    monkeypatch.setattr(Path, "iterdir", lambda _folder: iter(listed))
    programs.forget_others(FILES.values())
    monkeypatch.undo()
    assert kept(tmp_path) == ALL


def test_what_is_not_used_any_more_is_removed(programs: AgentPrograms, installed: Path, tmp_path: Path) -> None:
    programs.keep(VERSIONS, installed)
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
    monkeypatch.setattr(agents, "AGENTS", {"codex": replace(AGENTS["codex"], versions=VERSIONS)})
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


def test_a_newer_version_changes_nothing_as_long_as_the_copies_are_good(
    owner: pytest.MonkeyPatch, installed: Path, tmp_path: Path
) -> None:
    assert CliRunner().invoke(app, ["agents", "add", "codex"]).exit_code == 0
    (installed / "codex").write_text("a newer one")
    assert CliRunner().invoke(app, ["agents", "add", "codex"]).exit_code == 0
    damaged = tmp_path / "home/agents/programs" / FILES["codex-code-mode-host"]
    damaged.chmod(0o700)
    damaged.write_text("damaged")
    damaged.chmod(0o500)
    refused = CliRunner().invoke(app, ["agents", "add", "codex"])
    assert refused.exit_code == 2 and json.loads(refused.stderr)["code"] == "agent_program_not_tested"
    assert kept(tmp_path)[FILES["codex"]] == TEXTS["codex"]


def another_version(installed: Path, text: str) -> dict[str, str]:
    """The owner updates the program, or goes back to an older one."""
    for name in TEXTS:
        (installed / name).write_text(f"{name} {text}")
    return {name: hashlib.sha256((installed / name).read_bytes()).hexdigest() for name in TEXTS}


def test_the_tested_version_that_the_owner_has_is_taken(
    owner: pytest.MonkeyPatch, installed: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def add() -> Any:
        done = CliRunner().invoke(app, ["agents", "add", "codex"])
        assert done.exit_code == 0, done.stderr
        return json.loads(done.stdout)

    assert add() == {"agent": "codex", "version": "0.163.0"}
    newer = another_version(installed, "0.170.0")
    kept_one = {"agent": "codex", "version": "0.163.0", "not_taken": "agent_program_not_tested"}
    assert add() == kept_one and kept(tmp_path) == ALL  # Not tested yet, so what works stays.
    versions = {"0.170.0": newer, "0.163.0": FILES}
    owner.setattr(agents, "AGENTS", {"codex": replace(AGENTS["codex"], versions=versions)})
    assert add() == {"agent": "codex", "version": "0.170.0"}
    assert kept(tmp_path).keys() == set(newer.values())
    (installed / "codex").write_bytes(TEXTS["codex"])  # One file of each version is neither of them.
    assert add() == {"agent": "codex", "version": "0.170.0", "not_taken": "agent_program_not_tested"}
    owner.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    agents.add_command(agents.Agent.codex)
    said = capsys.readouterr().out
    assert said.startswith("Codex 0.170.0 is tested") and "is not a tested version" in said
    owner.undo()


def test_an_older_tested_version_is_taken_too(owner: pytest.MonkeyPatch, installed: Path, tmp_path: Path) -> None:
    newer = {name: "1" * 64 for name in FILES}
    versions = {"0.170.0": newer, "0.163.0": FILES}
    owner.setattr(agents, "AGENTS", {"codex": replace(AGENTS["codex"], versions=versions)})
    folder = tmp_path / "home/agents/programs"
    folder.mkdir(mode=0o700, parents=True)
    owner.setattr(AgentPrograms, "newest", lambda *_: "0.170.0")  # There is a good copy of the newer one.
    (folder / ("1" * 64)).write_text("the newer one")
    done = CliRunner().invoke(app, ["agents", "add", "codex"])
    assert json.loads(done.stdout) == {"agent": "codex", "version": "0.163.0"} and kept(tmp_path) == ALL


def test_the_copies_stay_without_an_installed_program(
    owner: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert CliRunner().invoke(app, ["agents", "add", "codex"]).exit_code == 0
    (tmp_path / "bin/codex").unlink()
    done = CliRunner().invoke(app, ["agents", "add", "codex"])
    said = {"agent": "codex", "version": "0.163.0", "not_taken": "agent_program_not_installed"}
    assert json.loads(done.stdout) == said and kept(tmp_path) == ALL
    owner.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    agents.add_command(agents.Agent.codex)
    assert "No complete program was found" in capsys.readouterr().out


def test_versions_are_in_the_order_of_their_numbers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "agent_versions.json").write_text(json.dumps({"codex": {"0.9.0": {}, "0.100.0": {}, "0.99.1": {}}}))
    monkeypatch.setattr(agent_programs, "__file__", str(tmp_path / "agent_programs.py"))
    assert [*agent_programs.tested("codex")] == ["0.100.0", "0.99.1", "0.9.0"]


def test_a_copy_that_cannot_be_started_is_replaced(owner: pytest.MonkeyPatch, tmp_path: Path) -> None:
    folder = tmp_path / "home/agents/programs"
    assert CliRunner().invoke(app, ["agents", "add", "codex"]).exit_code == 0
    (folder / FILES["codex"]).chmod(0o400)
    assert CliRunner().invoke(app, ["agents", "add", "codex"]).exit_code == 0
    assert stat.S_IMODE((folder / FILES["codex"]).stat().st_mode) == 0o500
    folder.chmod(0o755)  # Good copies do not hide it.
    refused = CliRunner().invoke(app, ["agents", "add", "codex"])
    assert refused.exit_code == 2 and json.loads(refused.stderr)["code"] == "agent_state_not_private"


def test_a_refused_version_removes_nothing(owner: pytest.MonkeyPatch, installed: Path, tmp_path: Path) -> None:
    assert CliRunner().invoke(app, ["agents", "add", "codex"]).exit_code == 0
    newer = {name: "1" * 64 for name in FILES}  # A newer Panestria, with the old version still installed.
    owner.setattr(agents, "AGENTS", {"codex": replace(AGENTS["codex"], versions={"0.164.0": newer})})
    assert CliRunner().invoke(app, ["agents", "add", "codex"]).exit_code == 2
    assert kept(tmp_path) == ALL


def test_the_folder_of_the_installation(owner: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "home").mkdir(mode=0o700)
    (tmp_path / "link").symlink_to(tmp_path / "home")
    owner.setenv("PANESTRIA_HOME", str(tmp_path / "link"))
    assert CliRunner().invoke(app, ["agents", "add", "codex"]).exit_code == 0
    assert kept(tmp_path) == ALL
    owner.setenv("PANESTRIA_HOME", "relative")
    refused = CliRunner().invoke(app, ["agents", "add", "codex"])
    said = json.loads(refused.stderr.splitlines()[-1])  # Before it is the hint that every command prints.
    assert (refused.exit_code, said) == (2, {"code": "panestria_home_must_be_absolute"})


def test_the_command_takes_a_folder(owner: pytest.MonkeyPatch, installed: Path, tmp_path: Path) -> None:
    (tmp_path / "bin/codex").unlink()
    arguments = ["agents", "add", "codex"]
    refused = CliRunner().invoke(app, arguments)
    said = {"code": "agent_program_not_installed", "agent": "codex", "tested_versions": ["0.163.0"]}
    assert (refused.exit_code, json.loads(refused.stderr), kept(tmp_path)) == (2, said, {})
    (tmp_path / "bin/codex").write_text("another one, which would be found")
    (tmp_path / "bin/codex").chmod(0o755)
    (tmp_path / "more").mkdir()
    (tmp_path / "more/codex").symlink_to(installed / "codex")
    for named in (installed, tmp_path / "more", tmp_path / "more/codex"):  # Also through the vendor's link.
        assert CliRunner().invoke(app, [*arguments, "--from", str(named)]).exit_code == 0
        assert kept(tmp_path) == ALL
        for path in (tmp_path / "home/agents/programs").iterdir():
            path.unlink()
    for named in (tmp_path, tmp_path / "nothing"):
        refused = CliRunner().invoke(app, [*arguments, "--from", str(named)])
        assert (refused.exit_code, json.loads(refused.stderr)) == (2, said)
    (tmp_path / "round").symlink_to("round")
    refused = CliRunner().invoke(app, [*arguments, "--from", str(tmp_path / "round")])
    assert json.loads(refused.stderr)["error"] == "ELOOP"


def test_a_person_gets_sentences(owner: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    owner.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    agents.add_command(agents.Agent.codex)
    said = capsys.readouterr().out
    assert said.startswith("Codex 0.163.0 is tested with Panestria")
    assert said.endswith("panestria agents sign-in codex\n")


def test_every_agent_with_a_program_can_be_added() -> None:
    assert {agent.value for agent in agents.Agent} == set(AGENTS)
    assert agent_programs.folder_of("sh").is_dir()
