"""`panestria` loads one command to run it, and shows the same commands as if all were loaded."""

from __future__ import annotations

import os
import subprocess
import sys
from typing import Any

import click
import pytest
import typer
from typer.testing import CliRunner

from panestria.cli.main import _COMMANDS, _Commands, app

SERVER = {"fastapi", "uvicorn"}
LOADED = """
import sys
sys.argv = ["panestria", *sys.argv[1:]]
from panestria.cli.main import app
try:
    app()
finally:
    print("LOADED", *sorted(name for name in sys.modules if name.startswith(("panestria.c", "fastapi", "uvicorn"))))
"""


@pytest.mark.parametrize(("command", "module"), [(name, module) for name, module, *_ in _COMMANDS.values()])
def test_a_command_loads_without_the_modules_of_the_others(command: str, module: str) -> None:
    result = subprocess.run(
        [sys.executable, "-c", LOADED, command, "--help"], capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == 0, result.stderr
    loaded = set(result.stdout.strip().splitlines()[-1].split()[1:])
    assert f"panestria.cli.{module}" in loaded
    # Some modules use a part of another one. None may bring all of them back.
    others = {f"panestria.cli.{module}" for _, module, *_ in _COMMANDS.values()} - {"panestria.cli.main"}
    assert len(loaded & others) <= 3, loaded
    assert "panestria.cli.failure" not in loaded  # Only after an error.
    # The web server takes longer to load than most commands take to run. Only `phone` still always loads it.
    assert command == "phone" or not loaded & SERVER


@pytest.mark.parametrize("command", ["health", "db status", "goal status 1 --base-url http://127.0.0.1:1 --token t"])
def test_a_command_that_runs_does_not_load_the_web_server(command: str) -> None:
    result = subprocess.run(
        [sys.executable, "-c", LOADED, *command.split()],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env={**os.environ, "PANESTRIA_DATABASE_URL": "postgresql://user:placeholder@127.0.0.1:1/none"},
    )
    assert result.returncode in {1, 2} and "Traceback" not in result.stderr, result.stderr
    loaded = set(result.stdout.strip().splitlines()[-1].split()[1:])
    assert loaded and not loaded & SERVER


def test_the_first_page_names_every_command_and_loads_none() -> None:
    for arguments in ([], ["--help"], ["versio"]):
        result = subprocess.run(
            [sys.executable, "-c", LOADED, *arguments],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            env={**os.environ, "COLUMNS": "80"},
        )
        assert result.stdout.strip().splitlines()[-1] == "LOADED panestria.cli panestria.cli.main", result.stdout
        if arguments != ["versio"]:
            lines = [line.strip("│ ") for line in click.unstyle(result.stdout).splitlines()]
            for name, _, _, text in _COMMANDS.values():
                (line,) = [line for line in lines if line.split(maxsplit=1)[:1] == [name]]
                assert line.removeprefix(name).strip() == text  # Whole, also in a terminal of 80 columns.


def test_a_fault_in_the_module_of_a_command_is_no_wrong_name(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(name: str) -> Any:
        raise KeyError(name)

    monkeypatch.setattr("panestria.cli.main.import_module", broken)
    result = CliRunner().invoke(app, ["health"])
    assert result.exit_code == 1 and "builtins.KeyError" in result.stderr and "No such command" not in result.output


def test_a_group_without_a_description_has_the_one_of_the_first_page() -> None:
    page = CliRunner().invoke(app, ["goal", "--help"]).stdout
    assert "Submit, follow and cancel one goal through the API." in " ".join(click.unstyle(page).split())


# A command has the start of its help, a group its own commands.
EXPECTED: dict[str, str | set[str]] = {
    "approve": "Approve one exact digest",
    "deny": "Deny one exact digest",
    "approvals": "List pending approvals for this owner and project",
    "ask": "Ask offline; provide a question argument, a file or bounded ",
    "tui": "Open the keyboard offline Ask application; run the local ser",
    "memory": {"add", "correct", "forget", "list", "pin", "purge", "restore", "search", "show", "unpin"},
    "serve": "Run your agents, Ask and, with a Build configuration, Build on",
    "service": {"install", "logs", "status", "uninstall"},
    "pair-code": "Print a one-use browser code for one session scope; never pr",
    "setup": "Prepare everything that Ask and the dashboard need: database",
    "doctor": "Check whether Panestria can run on this computer, and say how",
    "model": {"pull", "graphics-card"},
    "uninstall": "Remove the container that setup has made. All data stays, un",
    "explain": "Say in plain words what a code means that Panestria has shown",
    "version": "Print the installed package version",
    "health": "Print bounded readiness of the database and its schema revis",
    "goal": {"cancel", "events", "status", "submit"},
    "artifact": {"show"},
    "native": {"inspect", "qualify-build"},
    "build": {
        "approve",
        "cancel",
        "capture-reference",
        "confirm-policy",
        "goals",
        "metrics",
        "prepare-policy",
        "prepare-recall",
        "progress",
        "reference",
        "remember-reference",
        "status",
        "storage-preview",
        "submit",
        "suppress-recall",
        "tui",
    },
    "connections": {
        "init",
        "native-template",
        "prepare-public-fetch",
        "propose",
        "review",
        "revoke",
        "scope",
        "serve",
        "show",
    },
    "db": {"status", "upgrade"},
    "backup": {"verify"},
    "restore": "Bring a backup back, into an empty database only. Use only ",
    "examples": {"export", "inspect", "prepare", "record", "validate-export", "withdraw"},
    "background": {
        "account",
        "draft",
        "enqueue",
        "link-account",
        "list",
        "next",
        "prepare",
        "probe-account",
        "reconcile-run",
        "run",
        "run-next",
        "runs",
        "show",
        "withdraw",
        "work",
    },
    "profile": {"ask-tui", "key-check", "key-create", "qualify", "serve", "style-tui"},
    "plan": {
        "accept",
        "cancel",
        "claim",
        "claims",
        "complete-node",
        "handoff",
        "inspect",
        "inspect-handoff",
        "integrate",
        "inventory",
        "prepare",
        "progress",
        "propose",
        "propose-repair",
        "queue",
        "release-final",
        "release-returned",
        "repair-turns",
        "revise",
        "run",
        "stage",
        "validate",
    },
    "phone": {"devices", "pair-code", "revoke", "serve"},
    "quota": {"current", "report", "show"},
    "research": {
        "check-draft-review",
        "collect",
        "confirm-policy",
        "guide",
        "inspect",
        "inspect-draft",
        "inspect-draft-review",
        "plan-queries",
        "prepare-draft-review",
        "prepare-policy",
        "query-plan",
        "record-draft-review",
        "review-draft",
        "stage",
        "synthesize",
    },
    "sandbox": {"prepare-image"},
    "agents": {"add", "sign-in"},
    "claude-desktop": {"add", "remove", "run"},
    "local": {"init", "model-manifest", "pair-code", "serve", "setup", "token-create"},
    "activity": {"init", "serve", "tui"},
    "mission-control": {"pair-code", "serve"},
    "storage": {"inspect", "watch"},
    "metrics": {"ask-eval", "capture", "capture-ask", "capture-research", "overview", "show"},
}


def test_every_name_runs_its_own_command() -> None:
    group: Any = typer.main.get_command(app)
    assert set(group.commands) == set(EXPECTED)
    for name, command in group.commands.items():
        assert command.name == name
        expected = EXPECTED[name]
        if isinstance(expected, str):
            assert command.help.startswith(expected), name
        else:
            assert set(command.commands) == expected, name


def test_a_command_registered_on_the_app_is_refused() -> None:
    other = typer.Typer(cls=_Commands)
    other.command("extra")(lambda: None)
    with pytest.raises(TypeError, match="extra"):
        typer.main.get_group(other)


def test_an_unknown_command_is_refused_with_a_suggestion() -> None:
    result = CliRunner().invoke(app, ["versio"])
    assert result.exit_code == 2
    assert "No such command 'versio'" in result.stderr
    assert "version" in result.stderr.split("versio'", 1)[1]


@pytest.mark.parametrize("command", ["version", "ask", "memory", "health", "db"])
def test_a_command_that_needs_no_goal_does_not_load_its_types(command: str) -> None:
    result = subprocess.run(
        [sys.executable, "-c", LOADED, command, "--help"], capture_output=True, text=True, timeout=60
    )
    loaded = set(result.stdout.strip().splitlines()[-1].split()[1:])
    assert f"panestria.cli.{'main' if command == 'version' else command}" in loaded
    assert not loaded & {"panestria.contracts.goal", "panestria.contracts.acceptance"}


def test_version_reads_no_package_list_before_it_is_needed() -> None:
    code = "import sys, panestria.cli.main; print('importlib.metadata' in sys.modules)"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=True)
    assert result.stdout == "False\n"
