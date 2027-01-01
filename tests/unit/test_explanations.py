"""The sentences that people read about a code: each code exists, and each command in a sentence exists too."""

from __future__ import annotations

import inspect
import io
import json
import os
import pty
import re
import shlex
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import click
import pytest
import typer
from typer.testing import CliRunner

from panestria.api.auth import error_body
from panestria.api.views import GoalStatus
from panestria.cli import goals, memory
from panestria.cli.main import _Errors, app
from panestria.explanations import EXPLANATIONS, explain
from panestria.kernel.sessions import SessionService
from panestria.resources.admission import HostCapacity, admit

SOURCE = Path(__file__).resolve().parents[2] / "src/panestria"


def test_each_code_is_one_that_the_program_uses() -> None:
    found = subprocess.run(
        ["grep", "-rhoE", "--include=*.py", "--exclude=explanations.py", r'"[a-z][a-z0-9_]+"', str(SOURCE)],
        capture_output=True,
        text=True,
        check=True,
    )
    # A gateway puts its name before the reason of the sandbox.
    codes = {code.removeprefix("scoped_gateway_") for code in EXPLANATIONS}
    assert not codes - {word.strip('"') for word in found.stdout.split()}


@pytest.mark.parametrize("sentence", EXPLANATIONS.values(), ids=EXPLANATIONS.keys())
def test_a_sentence_is_short_and_names_only_commands_that_exist(sentence: str) -> None:
    assert sentence[0].isupper() and sentence.endswith(".") and 25 <= len(sentence) <= 260
    for written in re.findall(r"`panestria ([^`]+)`", sentence):
        command: Any = typer.main.get_command(app)
        rest, context, name = shlex.split(written), None, None
        while isinstance(command, click.Group):
            context = click.Context(command, parent=context, info_name=command.name)
            name, command, rest = command.resolve_command(context, rest)
        command.make_context(name, rest, parent=context)  # Raises without something that the command requires.


def test_the_numbers_in_the_sentences_are_those_of_the_program() -> None:
    enough: dict[str, Any] = {"ram_available_gib": 4.5, "disk_free_gib": 2.0, "logical_cores": 4, "on_ac_power": True}
    assert admit(HostCapacity(**enough), gpu=False).decision == "PERMIT"
    for name, less, code, words in (
        ("ram_available_gib", 4.4, "foreground_ram_pressure", "about 4.5 GB"),
        ("disk_free_gib", 1.9, "disk_pressure", "Less than 2 GB"),
        ("logical_cores", 3, "cpu_headroom_unknown_or_insufficient", "at least 4 "),
    ):
        assert admit(HostCapacity(**{**enough, name: less}), gpu=False).reasons == (code,)
        assert words in EXPLANATIONS[code]
    too_small = EXPLANATIONS["computer_too_small_for_model"]
    assert "4 processor threads" in too_small and "4.5 GB" in too_small
    lifetime = inspect.signature(SessionService.issue_pairing_code).parameters["ttl_seconds"].default
    assert lifetime == 120 and "two minutes" in EXPLANATIONS["invalid_pairing_code"]
    assert (memory.TEXT_LIMIT, memory._KEY_LIMIT, memory._WORDS_LIMIT) == (4096, 128, 1000)
    for code, words in (
        ("memory_text_too_long", "4096"),
        ("memory_key_invalid", "128"),
        ("memory_words_invalid", "1000"),
    ):
        assert words in EXPLANATIONS[code]


@pytest.mark.parametrize("write", [print, typer.echo])
def test_the_sentence_has_a_line_of_its_own(write: Callable[..., None]) -> None:
    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    screen = Terminal()
    write('{"code": "model_busy"}', file=_Errors(screen))  # `print` ends the line with a second call.
    assert screen.getvalue() == '{"code": "model_busy"}\n' + EXPLANATIONS["model_busy"] + "\n"


def test_an_error_of_the_server_says_it_to_people_and_keeps_its_code_for_programs() -> None:
    body = error_body("model_busy")
    assert (body["code"], body["message"]) == ("model_busy", EXPLANATIONS["model_busy"])
    assert error_body("a_code_without_a_sentence")["message"] == "a_code_without_a_sentence"


def test_the_goal_commands_print_the_same_line_as_without_sentences(capsys: pytest.CaptureFixture[str]) -> None:
    for code in ("not_found", "a_code_without_a_sentence"):
        body = error_body(code)
        with pytest.raises(typer.Exit):
            goals._finish(404, json.dumps(body).encode(), GoalStatus)
        assert json.loads(capsys.readouterr().err) == {**body, "message": code}


@pytest.mark.parametrize("text", ["", "MODEL_BUSY", "model busy", "model_busy\n", "a" * 81, "\x1b[31m"])
def test_any_other_text_has_no_explanation(text: str) -> None:
    assert explain(text) is None


def test_the_command_explains_one_code_or_lists_all() -> None:
    one = CliRunner().invoke(app, ["explain", ' "Model_Busy" '])
    assert (one.exit_code, one.stdout) == (0, EXPLANATIONS["model_busy"] + "\n")
    listed = CliRunner().invoke(app, ["explain"])
    assert listed.exit_code == 0 and all(code in listed.stdout for code in EXPLANATIONS)
    unknown = CliRunner().invoke(app, ["explain", "no_such_code"])
    assert unknown.exit_code == 1 and unknown.stdout == "" and "code_without_explanation" in unknown.stderr


@pytest.mark.parametrize("command", ["ask Hello", "serve", "db status", "memory list", "goal status 1"])
def test_a_person_at_a_terminal_reads_a_sentence_and_a_program_only_the_line(command: str, tmp_path: Path) -> None:
    if command == "goal status 1":
        command += " --base-url http://127.0.0.1:1 --token t"
    program = [sys.executable, "-m", "panestria.cli.main", *command.split()]
    environment = {**os.environ, "HOME": str(tmp_path), "PANESTRIA_HOME": str(tmp_path / "none")}
    environment.pop("PANESTRIA_DATABASE_URL", None)
    screen, terminal = pty.openpty()
    try:
        subprocess.run(program, stdout=subprocess.DEVNULL, stderr=terminal, env=environment, timeout=60, check=False)
        seen = os.read(screen, 65536).decode().splitlines()
    finally:
        os.close(screen)
        os.close(terminal)
    piped = subprocess.run(program, capture_output=True, text=True, env=environment, timeout=60, check=False)
    assert piped.stdout == ""
    if command == "memory list":  # It has only the sentence.
        assert seen == piped.stderr.splitlines() and seen[0].endswith(".")
        return
    (line,) = piped.stderr.splitlines()
    code = json.loads(line)["code"]
    assert json.loads(seen[0])["code"] == code and seen[1:] == [EXPLANATIONS[code]]
