"""`panestria` loads one command to run it, and shows the same commands as if all were loaded."""

from __future__ import annotations

import subprocess
import sys

import pytest
import typer
from typer.testing import CliRunner

from panestria.cli.main import _COMMANDS, app

LOADED = """
import sys
sys.argv = ["panestria", *sys.argv[1:]]
from panestria.cli.main import app
try:
    app()
finally:
    print("LOADED", *sorted(name for name in sys.modules if name.startswith("panestria.cli.")))
"""


@pytest.mark.parametrize(("command", "module"), [(name, module) for name, module, _ in _COMMANDS])
def test_a_command_loads_without_the_modules_of_the_others(command: str, module: str) -> None:
    result = subprocess.run(
        [sys.executable, "-c", LOADED, command, "--help"], capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == 0, result.stderr
    loaded = set(result.stdout.strip().splitlines()[-1].split()[1:])
    assert f"panestria.cli.{module}" in loaded
    # Some modules use a part of another one. None may bring all of them back.
    others = {f"panestria.cli.{name}" for _, name, _ in _COMMANDS} - {"panestria.cli.main"}
    assert len(loaded & others) <= 3, loaded


def test_every_name_is_listed_once_and_belongs_to_its_command() -> None:
    names = [name for name, _, _ in _COMMANDS]
    assert len(names) == len(set(names))
    group = typer.main.get_command(app)
    assert list(group.commands) == names  # type: ignore[attr-defined]
    assert [command.name for command in group.commands.values()] == names  # type: ignore[attr-defined]


def test_an_unknown_command_is_refused_with_a_suggestion() -> None:
    result = CliRunner().invoke(app, ["versio"])
    assert result.exit_code == 2
    assert "No such command 'versio'" in result.stderr
    assert "version" in result.stderr.split("versio'", 1)[1]
