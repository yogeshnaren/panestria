"""The sentences that people read about a code: each code exists, and each command in a sentence exists too."""

from __future__ import annotations

import json
import os
import pty
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from panestria.api.auth import error_body
from panestria.cli.main import app
from panestria.explanations import EXPLANATIONS, explain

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
    for command in re.findall(r"`panestria ([a-z -]+)`", sentence):
        shown = CliRunner().invoke(app, [*shlex.split(command), "--help"])
        assert shown.exit_code == 0 and "Usage" in shown.output, command


def test_an_error_of_the_server_says_it_to_people_and_keeps_its_code_for_programs() -> None:
    body = error_body("model_busy")
    assert (body["code"], body["message"]) == ("model_busy", EXPLANATIONS["model_busy"])
    assert error_body("a_code_without_a_sentence")["message"] == "a_code_without_a_sentence"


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
