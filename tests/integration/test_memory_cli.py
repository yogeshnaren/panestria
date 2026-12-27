"""``panestria memory`` against the running owner app, exactly as an owner types it.

Only the model is a fixture: it answers READY and keeps the prompt that it was given.
"""

from __future__ import annotations

import contextlib
import json
import os
import pty
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx2 as httpx
import psycopg
import pytest
from click.testing import Result
from test_local_provider import transport, valid_frames
from test_owner_serve import Owner, owner_setup, running  # noqa: F401  (a fixture)
from typer.testing import CliRunner

from panestria.api.routes import memory_v2
from panestria.cli import memory, memory_client, tui_client
from panestria.cli.main import app
from panestria.cli.tui_client import TerminalUnavailable
from panestria.contracts.memory import MemorySubmission
from panestria.kernel.goals import Actor
from panestria.kernel.uow import UnitOfWork
from panestria.memory import service

IDENTITY = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


@dataclass
class Installed:
    owner: Owner
    prompts: list[httpx.Request] = field(default_factory=list)

    def run(self, *arguments: str, given: str | bytes | None = None, status: int = 0) -> Result:
        result = CliRunner().invoke(app, list(arguments), input=given)
        assert result.exit_code == status, result.output
        return result

    def refused(self, *arguments: str, given: str | bytes | None = None, status: int = 1) -> str:
        """The code. People get one sentence: what is wrong, and what to do."""
        result = self.run(*arguments, given=given, status=status)
        sentence = result.stderr
        assert result.stdout == "" and sentence.endswith("\n") and sentence.count("\n") == 1 and ";" in sentence
        answer = json.loads(self.run(*arguments, "--json", given=given, status=status).stderr)
        assert answer["message"] == sentence.strip()
        code: str = answer["code"]
        assert code not in sentence
        return code

    def saved(self, text: str, *options: str) -> str:
        result = json.loads(self.run("memory", "add", text, *options, "--json").stdout)
        item_id: str = result["item_id"]
        return item_id

    def listed(self) -> list[dict[str, Any]]:
        memories: list[dict[str, Any]] = json.loads(self.run("memory", "list", "--json").stdout)["memories"]
        return memories

    def post(self, route: str, document: dict[str, Any]) -> dict[str, Any]:
        """What a program can save with the API, and no command."""
        headers = {"Authorization": "Bearer " + self.owner.token}
        with httpx.Client(trust_env=False) as client:
            response = client.post(self.owner.config.origin + route, json=document, headers=headers)
        assert response.status_code == 201, response.text
        result: dict[str, Any] = response.json()
        return result

    def ask(self, question: str) -> tuple[str, dict[str, Any]]:
        """The prompt that reached the model, and the answer with its receipt."""
        answer = json.loads(self.run("ask", question, "--json").stdout)
        sent = [json.loads(call.content) for call in self.prompts if call.url.path == "/api/generate"]
        return sent[-1]["prompt"], answer


@pytest.fixture
def home(owner_setup: Owner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:  # noqa: F811
    folder = tmp_path / "home" / "local"
    folder.mkdir(parents=True, mode=0o700)
    shutil.copy2(owner_setup.path, folder / "local.json")
    monkeypatch.setenv("PANESTRIA_HOME", str(folder.parent))
    return folder.parent


@pytest.fixture
def panestria(home: Path, owner_setup: Owner, monkeypatch: pytest.MonkeyPatch) -> Iterator[Installed]:  # noqa: F811
    with running(owner_setup, monkeypatch) as server:
        model, calls = transport(valid_frames())
        application: Any = server.config.app
        application.state.ask_api.provider.transport = model
        yield Installed(owner_setup, calls)


def test_a_saved_fact_is_used_until_it_is_corrected_or_forgotten(panestria: Installed) -> None:
    saved = panestria.run("memory", "add", "I drink tea, not coffee.").stdout
    short = re.fullmatch(r"Saved as ([0-9a-f]{8})\. Ask uses it for questions that share a word with it\.\n", saved)
    assert short
    item_id = panestria.listed()[0]["item_id"]
    assert item_id.startswith(short[1])

    prompt, answer = panestria.ask("Do I drink coffee?")
    assert "I drink tea, not coffee." in prompt
    assert [source["item_id"] for source in answer["sources"]] == [item_id]
    # Both ids that the answer names lead to the memory.
    source = answer["sources"][0]["source_id"]
    for named in (source, answer["sources"][0]["revision_id"]):
        assert f"Memory {item_id}: active\n" in panestria.run("memory", "show", named).stdout

    # A person gets the short id, with a command that shows the memory.
    named = panestria.run("ask", "Do I drink coffee?").stdout.splitlines()[-1]
    assert named == f"Memory 1: {short[1]} | panestria memory show {short[1]}"

    changed = panestria.run("memory", "correct", short[1], "I drink coffee again, but no tea.").stdout
    assert changed == f"Corrected {short[1]}. Ask uses it for questions that share a word with it.\n"
    prompt, answer = panestria.ask("Do I drink coffee?")
    assert "I drink coffee again, but no tea." in prompt and "I drink tea, not coffee." not in prompt
    assert answer["sources"][0]["source_id"] != source
    assert f"Memory {item_id}: active\n" in panestria.run("memory", "show", source).stdout

    forgotten = panestria.run("memory", "forget", short[1]).stdout
    assert "answers no longer use" in forgotten and "Its text is not deleted" in forgotten
    prompt, answer = panestria.ask("Do I drink coffee?")
    assert "I drink coffee again" not in prompt and answer["sources"] == []
    shown = panestria.run("memory", "show", short[1]).stdout
    assert "Answers do not use it, because it is forgotten." in shown
    assert "I drink tea, not coffee." in shown and "I drink coffee again, but no tea." in shown

    panestria.run("memory", "restore", short[1])
    assert "I drink coffee again" in panestria.ask("Do I drink coffee?")[0]


def in_a_terminal(answer: str, command: list[str], **process: Any) -> tuple[int, str, str]:
    """The exit code, what a person sees and types, and what goes to standard output."""
    person, terminal = pty.openpty()
    with os.fdopen(person, "rb+", buffering=0) as screen:
        with subprocess.Popen(command, stdin=terminal, stdout=subprocess.PIPE, stderr=terminal, **process) as run:
            os.close(terminal)
            seen = b""
            with contextlib.suppress(OSError):  # Linux says so when the last program has closed the terminal.
                while more := screen.read(4096):
                    if b"[y/N]: " in more:
                        screen.write(answer.encode())
                    seen += more
            printed = run.communicate(timeout=60)[0].decode()
    return run.returncode, seen.decode().replace("\r\n", "\n"), printed


def test_a_memory_is_deleted_for_good_after_a_question(panestria: Installed, home: Path) -> None:
    item_id = panestria.saved("I drink tea.")
    other = panestria.saved("Ana says that I drink tea, always.")
    short = item_id[:8]
    panestria.run("memory", "correct", short, "I drink coffee.\x1b[2J")
    panestria.ask("What do I drink?")
    question = (
        f"Memory {short}: I drink coffee.[2J\n"
        "This deletes for good:\n"
        "- 2 texts of this memory\n"
        "- the digests of 1 answer that used it\n"
        f"Other memories with the same words stay: {other[:8]}\n"
        "It cannot be undone.\n"
        "Delete this memory for good? [y/N]: "
    )
    refusal = "Nothing is deleted; the memory is as it was.\n"
    command = [str(Path(sys.executable).with_name("panestria")), "memory", "purge", short]
    environment = {**os.environ, "PANESTRIA_HOME": str(home)}
    for answer in ("n\n", "\n"):
        assert in_a_terminal(answer, command, env=environment) == (1, question + answer + refusal, "")
    assert panestria.listed()[1]["state"] == "ACTIVE"
    done = f"Deleted for good: {short}. Copies outside of the database stay, for example in backups.\n"
    assert in_a_terminal("y\n", command, env=environment) == (0, question + "y\n", done)

    assert [memory["item_id"] for memory in panestria.listed()] == [other]
    prompt, _ = panestria.ask("What do I drink?")
    assert "coffee" not in prompt
    shown = panestria.run("memory", "show", short).stdout
    assert re.fullmatch(
        rf"Memory {item_id}: deleted for good, \d{{4}}-\d\d-\d\d \d\d:\d\d\n"
        r"With it went: 2 texts of this memory; the digests of 1 answer that used it\n",
        shown,
    )
    left = json.loads(panestria.run("memory", "show", short, "--json").stdout)
    assert (left["state"], left["item_id"], left["texts"]) == ("PURGED", item_id, 2)
    for command in ("forget", "restore", "pin", "unpin"):
        assert panestria.refused("memory", command, short) == "memory_purged"
    assert panestria.refused("memory", "correct", short, "I drink water.") == "memory_purged"


def test_a_script_has_to_say_that_it_deletes(panestria: Installed) -> None:
    item_id = panestria.saved("I drink tea.")
    # Not even a yes that somebody pipes in is an answer: it may be meant for another command.
    for given in (None, "y\n"):
        assert panestria.refused("memory", "purge", item_id, given=given, status=2) == "memory_purge_needs_yes"
    assert panestria.listed()[0]["state"] == "ACTIVE"
    result = json.loads(panestria.run("memory", "purge", item_id[:8], "--yes", "--json").stdout)
    assert (result["item_id"], result["state"], result["old_copies_removed"]) == (item_id, "PURGED", True)
    # Repeating it is safe, and it needs no question, because there is nothing left to delete.
    again = panestria.run("memory", "purge", item_id[:8])
    assert again.stdout.startswith(f"Deleted for good: {item_id[:8]}. ") and again.stderr == ""
    assert panestria.refused("memory", "purge", "ffffffff", "--yes") == "memory_unknown"


def test_a_repeated_purge_never_deletes_another_memory(panestria: Installed, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(service, "uuid4", lambda: UUID("abcd1234" + str(uuid4())[8:]))
        panestria.saved("I drink tea.")
        panestria.run("memory", "purge", "abcd", "--yes")
        kept = panestria.saved("I drink coffee.")
    assert panestria.refused("memory", "purge", "abcd", "--yes") == "memory_id_ambiguous"
    assert [memory["item_id"] for memory in panestria.listed()] == [kept]
    # For everything else the one that still exists is meant.
    assert panestria.run("memory", "forget", "abcd").stdout.startswith("Forgotten")


@pytest.mark.parametrize(
    ("reason", "warning", "advice"),
    [
        ("in_use", "memory_old_copies", "another program reads the database"),
        ("too_slow", "memory_old_copies_slow", "--rewrite"),
        ("failed", "memory_old_copies_failed", "disk is full"),
    ],
)
def test_old_copies_that_stay_are_told(
    panestria: Installed, monkeypatch: pytest.MonkeyPatch, reason: str, warning: str, advice: str
) -> None:
    item_id, asked = panestria.saved("I drink tea."), []

    def left(_: object, *, rewrite: bool) -> str:
        asked.append(rewrite)
        return reason

    with monkeypatch.context() as patch:
        patch.setattr(memory_v2, "remove_old_copies", left)
        told = panestria.run("memory", "purge", item_id, "--yes").stdout
        assert "Deleted for good" in told and "still have old copies of it" in told and advice in told
        result = json.loads(panestria.run("memory", "purge", item_id, "--rewrite", "--json").stdout)
        assert (result["old_copies_removed"], result["old_copies_reason"]) == (False, reason)
        assert result["warning"]["code"] == warning and asked == [False, True]
    assert "old copies" not in panestria.run("memory", "purge", item_id).stdout


def test_a_purge_may_take_long_and_without_an_answer_it_can_be_repeated(
    panestria: Installed, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = panestria.saved("I drink tea."), panestria.saved("I drink coffee.")
    purge = memory_v2._PURGE.purge

    def slow(*arguments: Any) -> dict[str, object]:
        time.sleep(1)
        return purge(*arguments)

    with monkeypatch.context() as patch:
        patch.setattr(memory_v2._PURGE, "purge", slow)
        patch.setattr(tui_client, "CONTROL_SECONDS", 0.8)
        assert "Deleted for good" in panestria.run("memory", "purge", first, "--yes").stdout
        patch.setattr(memory_client, "PURGE_SECONDS", 0.5)
        assert panestria.refused("memory", "purge", second, "--yes") == "memory_purge_unconfirmed"
    assert "Deleted for good" in panestria.run("memory", "purge", second, "--yes").stdout
    assert panestria.listed() == []


def test_a_purge_goes_on_until_it_is_done(panestria: Installed, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = panestria.saved("I drink tea."), panestria.saved("I drink coffee.")
    for _ in range(3):
        panestria.ask("What do I drink?")
    purge = memory_v2._PURGE.purge
    monkeypatch.setattr("panestria.memory.purge._ANSWERS_AT_ONCE", 2)
    with monkeypatch.context() as patch:
        patch.setattr(memory_v2._PURGE, "purge", lambda *args: purge(*args, seconds=0))
        done = panestria.run("memory", "purge", first, "--yes")
        quiet = panestria.run("memory", "purge", second, "--yes", "--json")
    assert (quiet.stderr, json.loads(quiet.stdout)["state"]) == ("", "PURGED")
    assert done.stderr == "Still deleting: 2 answers done.\nStill deleting: 3 answers done.\n"
    assert done.stdout.startswith("Deleted for good") and panestria.listed() == []


def test_a_purge_that_has_begun_has_to_be_finished(panestria: Installed, monkeypatch: pytest.MonkeyPatch) -> None:
    item_id = panestria.saved("I drink tea.")

    def broken(*_: object) -> None:
        raise psycopg.errors.QueryCanceled("too long")

    with monkeypatch.context() as patch:
        patch.setattr(memory_v2._PURGE, "purge", broken)
        panestria.run("memory", "purge", item_id, "--yes", status=1)
    assert panestria.listed()[0]["state"] == "SUPPRESSED"
    go_on = (
        f"The deletion of {item_id[:8]} has begun, but is not finished. Its text is still there. "
        f"Go on with: panestria memory purge {item_id[:8]}\n"
    )
    row = f"{item_id[:8]}  deleting   no      I drink tea.\n"
    assert panestria.run("memory", "list").stdout.endswith(row + go_on)
    assert panestria.run("memory", "show", item_id).stdout.startswith(f"Memory {item_id}: deleting\n{go_on}Details:")
    assert json.loads(panestria.run("memory", "show", item_id, "--json").stdout)["purging"] is True
    assert panestria.refused("memory", "restore", item_id) == "memory_purge_begun"
    assert "Deleted for good" in panestria.run("memory", "purge", item_id, "--yes").stdout


def test_a_pinned_memory_is_part_of_every_question(panestria: Installed) -> None:
    item_id = panestria.saved("Answer me in short sentences.", "--kind", "preference")
    question = "Which planet is the largest?"
    assert panestria.ask(question)[1]["sources"] == []
    assert "It is part of every question." in panestria.run("memory", "pin", item_id).stdout
    prompt, answer = panestria.ask(question)
    assert "Answer me in short sentences." in prompt and answer["sources"][0]["item_id"] == item_id
    panestria.run("memory", "pin", item_id)  # Again: nothing changes, and the history does not grow.
    memory = panestria.listed()[0]
    assert (memory["pinned"], memory["revision"], memory["kind"]) == (True, 2, "preference")
    # A correction keeps the pin and the kind.
    panestria.run("memory", "correct", item_id, "Answer me in long sentences.")
    assert "Answer me in long sentences." in panestria.ask(question)[0]
    panestria.run("memory", "unpin", item_id)
    assert panestria.ask(question)[1]["sources"] == []


def test_of_two_facts_with_one_key_the_newest_counts(panestria: Installed) -> None:
    older = panestria.saved("My car is red.", "--key", "car")
    panestria.saved("My car is blue.", "--key", "car")
    prompt, _ = panestria.ask("What colour is my car?")
    assert "My car is blue." in prompt and "My car is red." not in prompt
    # A corrected fact is the newest one, and it keeps its key.
    panestria.run("memory", "correct", older, "My car is green.")
    prompt, _ = panestria.ask("What colour is my car?")
    assert "My car is green." in prompt and "My car is blue." not in prompt
    # A pin beside a newer fact with its key would make Ask refuse the question.
    panestria.run("memory", "pin", older)
    assert panestria.refused("memory", "add", "My car is black.", "--key", "car") == "memory_key_pinned"
    assert "My car is green." in panestria.ask("What colour is my car?")[0]
    # What `forget` says about `restore` is true.
    undo = panestria.run("memory", "forget", older).stdout.rpartition("panestria ")[2].split()
    assert "My car is blue." in panestria.ask("What colour is my car?")[0]
    panestria.run(*undo)
    prompt, _ = panestria.ask("What colour is my car?")
    assert "My car is green." in prompt and "My car is blue." not in prompt


def test_a_pin_does_not_make_a_fact_newer(panestria: Installed) -> None:
    older = panestria.saved("My car is red.", "--key", "car", "--from", "2020-01-01")
    newer = panestria.saved("My car is blue.", "--key", "car")
    assert panestria.refused("memory", "pin", older) == "memory_key_pinned"  # It would lose, and Ask drops no pin.
    for command in ("pin", "unpin"):
        for item_id in (newer, older) if command == "unpin" else (newer,):
            before = next(memory for memory in panestria.listed() if memory["item_id"] == item_id)
            panestria.run("memory", command, item_id)
            after = next(memory for memory in panestria.listed() if memory["item_id"] == item_id)
            assert after["valid_from"] == before["valid_from"]
    assert "My car is blue." in panestria.ask("What colour is my car?")[0]
    panestria.run("memory", "forget", newer)
    panestria.run("memory", "pin", older)
    panestria.run("memory", "unpin", older)
    panestria.run("memory", "restore", newer)
    prompt, _ = panestria.ask("What colour is my car?")
    assert "My car is blue." in prompt and "My car is red." not in prompt


def test_a_correction_keeps_everything_but_the_text(panestria: Installed) -> None:
    now = datetime.now(UTC)
    document = {
        "schema_version": 2,
        "body": "My ticket is green.",
        "label": "CONFIDENTIAL",
        "kind": "procedure",
        "source_uri": "synthetic:ticket",
        "conflict_key": "ticket\x1b[31m\nand more",
        "valid_from": (now - timedelta(days=3)).isoformat(),
        "valid_until": (now + timedelta(days=3)).isoformat(),
        "retain_until": (now + timedelta(days=5)).isoformat(),
    }
    ended = {**document, "body": "My old ticket.", "valid_until": (now - timedelta(days=1)).isoformat()}
    for sent in (ended, document):
        panestria.post("/v2/memory", sent)
    current, over = panestria.listed()
    for item_id in (current["item_id"], over["item_id"]):
        panestria.run("memory", "correct", item_id, "My ticket is red.")
    for old in (current, over):
        new = next(memory for memory in panestria.listed() if memory["item_id"] == old["item_id"])
        changed = {name for name in old if old[name] != new[name]}
        assert new["body"] == "My ticket is red."
        # Only what counts today begins again, as the newest fact of its key.
        assert changed == {
            *("body", "revision", "revision_id", "row_version", "source_id", "sha256", "written_at"),
            *(["valid_from"] if old is current else []),
        }
    # A program can save such a key. The terminal gets nothing of it that it would obey.
    shown = panestria.run("memory", "show", current["item_id"]).stdout
    assert "key ticket[31m and more, counts" in shown and "\x1b" not in shown
    assert "its time has ended" in panestria.run("memory", "show", over["item_id"]).stdout


def test_a_memory_that_no_question_finds_is_shown_as_such(panestria: Installed) -> None:
    panestria.post("/v2/memory", {"schema_version": 2, "body": "My tea is secret.", "label": "RESTRICTED"})
    item_id = panestria.listed()[0]["item_id"]
    assert panestria.run("memory", "list").stdout.splitlines()[1].split()[1:3] == ["not", "used"]
    assert "No question finds it, because it is RESTRICTED." in panestria.run("memory", "show", item_id).stdout
    assert panestria.ask("Which tea is secret?")[1]["sources"] == []
    assert "It is part of every question." in panestria.run("memory", "pin", item_id).stdout
    assert panestria.run("memory", "list").stdout.splitlines()[1].split()[1:3] == ["active", "yes"]


def test_the_history_shows_more_texts_than_one_page_has(panestria: Installed) -> None:
    item_id = panestria.saved("Text 1.")
    actor = Actor(str(panestria.owner.config.owner_id), str(panestria.owner.config.project_id))
    with psycopg.connect(panestria.owner.task["dsn"]) as c:
        for number in range(2, 123):
            document = MemorySubmission(body=f"Text {number}.", label="CONFIDENTIAL")
            service.MemoryService().correct(UnitOfWork(c), actor, item_id, number - 2, document)
    shown = re.findall(r"(?m)^    Text (\d+)\.$", panestria.run("memory", "show", item_id).stdout)
    assert shown == [str(number) for number in range(1, 123)]


def test_a_text_from_before_the_labels_has_no_date(panestria: Installed) -> None:
    """Its label has a date, but that is the day of the upgrade."""
    item_id = panestria.saved("I drink tea.")
    assert re.search(
        r"(?m)^Text 1, \d{4}-\d\d-\d\d \d\d:\d\d \(current\):$", panestria.run("memory", "show", item_id).stdout
    )
    with psycopg.connect(panestria.owner.task["dsn"]) as c:
        c.execute("SET LOCAL session_replication_role=replica")  # Such records are immutable.
        c.execute(
            "UPDATE panestria.memory_classification SET origin='MIGRATION' WHERE source_id IN"
            " (SELECT source_id FROM panestria.memory_revision WHERE item_id=%s)",
            (item_id,),
        )
    assert "\nText 1 (current):\n" in panestria.run("memory", "show", item_id).stdout


def _today() -> date:
    """The date for a whole test. In the last minute of a day, this waits for the next one."""
    now = datetime.now()
    left = (datetime.combine(now.date() + timedelta(days=1), datetime.min.time()) - now).total_seconds()
    if left < 60:
        time.sleep(left + 0.1)
    return datetime.now().date()


def test_a_memory_counts_only_in_its_time(panestria: Installed) -> None:
    now = _today()
    yesterday, today, tomorrow = ((now + timedelta(days=days)).isoformat() for days in (-1, 0, 1))
    later = panestria.run("memory", "add", "My holiday is in Rome.", "--from", tomorrow).stdout
    assert f"It counts from {tomorrow} 00:00 on." in later
    panestria.saved("My holiday bag is green.", "--until", today)  # The whole day.
    prompt, _ = panestria.ask("Where is my holiday?")
    assert "My holiday bag is green." in prompt and "Rome" not in prompt
    assert [row.split()[1] for row in panestria.run("memory", "list").stdout.splitlines()[1:]] == ["active", "later"]
    # A correction does not make it count earlier.
    panestria.run("memory", "correct", later[9:17], "My holiday is in Paris.")
    assert "Paris" not in panestria.ask("Where is my holiday?")[0]
    for wrong in (["--until", yesterday], ["--from", tomorrow, "--until", today]):
        assert panestria.refused("memory", "add", "x", *wrong, status=2) == "memory_time_order"
    for wrong in (
        ["--from", "soon"],
        ["--until", "9999-12-31"],
        ["--from", "9999-12-31T01:00+00:00"],
        ["--from", "0001-01-01"],
    ):
        assert panestria.refused("memory", "add", "x", *wrong, status=2) == "memory_time_invalid"


def test_the_list_is_read_in_pages(panestria: Installed) -> None:
    assert panestria.run("memory", "list").stdout.startswith("Nothing is saved here. Save a fact with: ")
    for number in range(3):
        panestria.saved(f"Fact {number}.")
    first = panestria.run("memory", "list", "--limit", "2").stdout.splitlines()
    assert first[0].split() == ["ID", "STATE", "PINNED", "TEXT"]
    assert [line.split(maxsplit=3)[1:] for line in first[1:3]] == [
        ["active", "no", "Fact 2."],
        ["active", "no", "Fact 1."],
    ]
    command = first[3].removeprefix("There are more: panestria ").split()
    second = panestria.run(*command).stdout.splitlines()
    assert len(second) == 2 and second[1].endswith("Fact 0.")
    for wrong in ("second-page", "\udcff"):  # The second is how Python passes a byte that is no text.
        assert panestria.refused("memory", "list", "--before", wrong) == "invalid_memory_query"
    assert panestria.refused("memory", "list", "--before", str(uuid4())) == "not_found"


def test_in_a_terminal_a_memory_is_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setenv("COLUMNS", "60")
    memory._print_rows([("abcd1234-", "active", False, text) for text in ("I drink\ntea.", "x" * 32, "日本" * 20)])
    assert [line[29:] for line in capsys.readouterr().out.splitlines()] == [
        "TEXT",
        "I drink tea.",
        "x" * 30 + "…",
        "日本" * 7 + "日…",  # These characters are twice as wide.
    ]


def test_search_shows_what_ask_would_find(panestria: Installed) -> None:
    tea = panestria.saved("I drink tea.")
    panestria.saved("Answer briefly.", "--pin")
    lines = panestria.run("memory", "search", "drinking").stdout.splitlines()  # Another form of the same word.
    assert lines[1].startswith(tea[:8]) and lines[2] == "Pinned, so also part of the question:"
    assert lines[4].endswith("Answer briefly.")
    panestria.run("memory", "forget", tea)
    assert panestria.run("memory", "search", "drinking").stdout.startswith("No memory that is in use shares a word")
    for words in (" ", "x" * 1001, "a\0b", "\udcff tea"):
        assert panestria.refused("memory", "search", words, status=2) == "memory_words_invalid"


@pytest.mark.parametrize("way", ["argument", "file", "standard input"])
def test_the_text_comes_from_one_place_and_has_a_limit(panestria: Installed, tmp_path: Path, way: str) -> None:
    def add(text: str | bytes, *, status: int = 0) -> str:
        raw = text.encode() if isinstance(text, str) else text
        file = tmp_path / "fact.txt"
        file.write_bytes(raw)
        arguments = {"argument": [raw.decode(errors="surrogateescape")], "file": ["--file", str(file)]}.get(way, [])
        given = raw if way == "standard input" else None
        if status:
            return panestria.refused("memory", "add", *arguments, given=given, status=status)
        return panestria.run("memory", "add", *arguments, given=given).stdout

    add("  I drink tea.\n\n")
    assert panestria.listed()[0]["body"] == "I drink tea."
    # Two bytes each, so the limit is about bytes. It can be saved, but Ask has no room for it.
    assert "But it is too long to fit beside a question" in add("é" * 2048)
    assert panestria.listed()[0]["body"] == "é" * 2048
    assert "too long" not in add("x" * 500)
    assert add("x" * 4097, status=2) == "memory_text_too_long"
    assert add(" \n\t", status=2) == "memory_text_missing"
    assert add(b"\xff\xfe", status=2) == "memory_text_invalid"
    assert add("a\0b", status=2) == "memory_text_invalid"
    assert len(panestria.listed()) == 3


@pytest.mark.parametrize("charter", [False, True])
def test_the_warning_about_a_long_text_is_true(
    home: Path,
    owner_setup: Owner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    charter: bool,
) -> None:
    for settings in (owner_setup.path, home / "local" / "local.json"):
        settings.write_text(json.dumps({**json.loads(settings.read_text()), "assistant_charter": charter}))
    with running(owner_setup, monkeypatch) as server:
        model, calls = transport(valid_frames())
        application: Any = server.config.app
        application.state.ask_api.provider.transport = model
        here = Installed(owner_setup, calls)

        def used(text: str) -> bool:
            return text in here.ask("Which green tea do I drink?".ljust(200, "?"))[0]

        def text_of(size: int) -> str:
            return ("My text: " + "green tea " * 200)[: size - 1] + "."

        # The guide names these sizes.
        for size, fits in ((610 if charter else 1090, True), (640 if charter else 1120, False)):
            text = text_of(size)
            saved = json.loads(here.run("memory", "add", text, "--json").stdout)
            warning = saved.get("warning", {"code": None})["code"]
            assert (warning, used(text)) == ((None, True) if fits else ("memory_too_long_for_ask", False))
            here.run("memory", "forget", saved["item_id"])
        # Beside a pin there is less room.
        text = text_of(500 if charter else 800)
        saved = here.run("memory", "add", text).stdout
        assert "But" not in saved and used(text)
        pin = here.saved("Answer me in short sentences. " * 60, "--pin")
        restored = here.run("memory", "restore", saved[9:17]).stdout
        assert "But it does not fit beside a question and the pinned memories" in restored and not used(text)
        short = here.run("memory", "add", text_of(300)).stdout
        assert "But" not in short and used(text_of(300))  # A short one has room beside any pin.
        here.run("memory", "forget", short[9:17])
        here.run("memory", "forget", pin)
        assert "But" not in here.run("memory", "restore", saved[9:17]).stdout and used(text)
        long = text_of(1200)
        assert "But it is too long to fit" in here.run("memory", "correct", saved[9:17], long).stdout


def test_a_text_that_no_question_can_find_is_told(panestria: Installed) -> None:
    result = panestria.run("memory", "add", "This is it.").stdout
    assert 'But it has only words like "this" and "is", which a search ignores' in result
    assert panestria.ask("This is it.")[1]["sources"] == []
    # Whatever is not used anyway has no such warning.
    tomorrow = (_today() + timedelta(days=1)).isoformat()
    for options in (["--pin"], ["--from", tomorrow]):
        assert "But" not in panestria.run("memory", "add", "This is it.", *options).stdout
    now = datetime.now(UTC)
    ended = {"schema_version": 2, "body": "x" * 1500, "label": "CONFIDENTIAL"}
    times = {
        "valid_from": (now - timedelta(days=2)).isoformat(),
        "valid_until": (now - timedelta(days=1)).isoformat(),
    }
    item_id = panestria.post("/v2/memory", {**ended, **times})["item_id"]
    changed = panestria.run("memory", "correct", item_id, "y" * 1500).stdout
    assert changed == f"Corrected {item_id[:8]}. Answers do not use it, because its time has ended.\n"


def test_a_warning_never_hides_that_the_text_is_saved(panestria: Installed, monkeypatch: pytest.MonkeyPatch) -> None:
    def lost(self: Any, words: str) -> list[dict[str, Any]]:
        raise TerminalUnavailable("memory_unanswered")

    monkeypatch.setattr(memory_client.MemoryClient, "search", lost)
    assert panestria.run("memory", "add", "I drink tea.").stdout.startswith("Saved as ")


def test_text_from_two_places_and_a_strange_key_are_refused(panestria: Installed, tmp_path: Path) -> None:
    file = tmp_path / "fact.txt"
    file.write_text("I drink tea.")
    assert panestria.refused("memory", "add", "I eat.", "--file", str(file), status=2) == "memory_text_twice"
    for key in ("", " ", "x" * 129, "a\nb", "a\0b"):
        assert panestria.refused("memory", "add", "I eat.", "--key", key, status=2) == "memory_key_invalid"
    assert panestria.listed() == []


def test_a_terminal_never_gets_a_command_from_a_stored_text(panestria: Installed) -> None:
    # Colours, a window title, a bell, a return to the start of the line, a right-to-left override, a zero-width space.
    unusual = (
        "Red \x1b[31mtext\x1b]0;title\x07 end\rover \u202egnp.exe\u200b ünï 🫖 日本 one\ttwo\nID  active  yes  false"
    )
    item_id = panestria.saved(unusual, "--pin")
    assert panestria.listed()[0]["body"] == unusual  # Programs get the exact text, escaped by JSON.
    raw = panestria.run("memory", "list", "--json").stdout
    assert not set("\x1b\x07\r\u202e\u200b") & set(raw)
    for command in (["list"], ["search", "Red"], ["show", item_id]):
        shown = panestria.run("memory", *command).stdout
        assert not set("\x1b\x07\r\u202e\u200b") & set(shown), command
        assert "🫖 日本" in shown
        assert "one two" in " ".join(shown.split())  # A tab still separates words.
        # A line of the text cannot pass for a line of the command.
        assert not re.search(r"(?m)^ID  active", shown)
    assert unusual.split("\n")[1] in panestria.ask("Anything?")[0]


def test_ids_may_be_short_when_only_one_memory_fits(panestria: Installed, monkeypatch: pytest.MonkeyPatch) -> None:
    item_id = panestria.saved("I drink tea.")
    assert f"Memory {item_id}" in panestria.run("memory", "show", item_id[:4].upper()).stdout
    for command in ("show", "forget", "restore", "pin", "unpin"):
        assert panestria.refused("memory", command, "0" * 8 if item_id[0] != "0" else "1" * 8) == "memory_unknown"
        for wrong in ("abc", "%%%%", "not-an-id", item_id + "0"):
            assert panestria.refused("memory", command, wrong, status=2) == "memory_id_invalid"
    monkeypatch.setattr(service, "uuid4", lambda: UUID("abcd1234" + str(uuid4())[8:]))
    first, second = panestria.saved("I eat rice."), panestria.saved("I eat bread.")
    assert panestria.refused("memory", "forget", "abcd1234") == "memory_id_ambiguous"
    panestria.run("memory", "forget", second)
    assert [memory["item_id"] for memory in panestria.listed() if memory["state"] == "ACTIVE"] == [first, item_id]


def test_two_simultaneous_corrections_lose_nothing_silently(
    panestria: Installed, monkeypatch: pytest.MonkeyPatch
) -> None:
    item_id = panestria.saved("I drink tea.")
    find = memory_client.MemoryClient.find

    def overtaken(self: memory_client.MemoryClient, given: str) -> Any:
        """Between reading the memory and correcting it, somebody else corrects it."""
        memory = find(self, given)
        monkeypatch.setattr(memory_client.MemoryClient, "find", find)
        self.correct(memory, body="I drink water.")
        return memory

    monkeypatch.setattr(memory_client.MemoryClient, "find", overtaken)
    result = panestria.run("memory", "correct", item_id, "I drink coffee.", status=1)
    assert result.stderr.startswith("Somebody changed this memory at the same moment, so nothing was saved;")
    memory = panestria.listed()[0]
    assert (memory["body"], memory["revision"]) == ("I drink water.", 2)


def test_limits_of_pins_and_a_forgotten_memory_are_explained(panestria: Installed) -> None:
    long = panestria.saved("Tone. " + "a" * 2200)
    assert panestria.refused("memory", "pin", long) == "memory_pin_budget_exceeded"
    assert panestria.refused("memory", "add", "b" * 2200, "--pin") == "memory_pin_budget_exceeded"
    panestria.run("memory", "forget", long)
    panestria.run("memory", "forget", long)  # Again is no mistake.
    for command in (["correct", long, "Tone."], ["pin", long]):
        assert panestria.refused("memory", *command) == "memory_suppressed"
    assert [memory["state"] for memory in panestria.listed()] == ["SUPPRESSED"]


def test_a_corrected_note_from_a_build_is_not_pinned_and_the_command_says_why(panestria: Installed) -> None:
    source = "panestria:offline-build-recall:v1:" + "0" * 64
    note = {"schema_version": 2, "body": "The parser is done.", "label": "CONFIDENTIAL", "source_uri": source}
    item_id = panestria.post("/v2/memory", note)["item_id"]
    panestria.run("memory", "correct", item_id, "The parser needs a test, I think.")
    assert panestria.refused("memory", "pin", item_id) == "memory_pin_needs_own_text"
    assert "began as a note from a Build" in panestria.run("memory", "pin", item_id, status=1).stderr
    panestria.saved("The parser needs a test, I think.", "--pin")


@pytest.mark.usefixtures("home")
def test_without_a_server_nothing_is_saved_and_the_command_says_so(owner_setup: Owner) -> None:  # noqa: F811
    here = Installed(owner_setup)
    for command in (["add", "I drink tea."], ["list"], ["search", "tea"], ["show", "abcd1234"], ["forget", "abcd1234"]):
        assert here.refused("memory", *command, status=2) == "server_not_running"


@pytest.mark.parametrize(
    "lost",
    # The database can also be lost after it has saved the change, and then the server knows no more than that.
    [
        httpx.ReadTimeout("synthetic"),
        TerminalUnavailable("database_unavailable"),
        TerminalUnavailable("internal_error"),
        json.JSONDecodeError("", "", 0),
    ],
)
def test_a_change_without_an_answer_is_reported_as_uncertain(
    panestria: Installed, monkeypatch: pytest.MonkeyPatch, lost: Exception
) -> None:
    bounded = memory_client.MemoryClient._bounded

    async def silent(self: Any, method: str, route: str, body: Any, on_text=None) -> dict[str, Any]:
        answer = await bounded(self, method, route, body)
        if method == "POST":
            raise lost
        return answer

    monkeypatch.setattr(memory_client.MemoryClient, "_bounded", silent)
    result = panestria.run("memory", "add", "I drink tea.", status=1)
    assert "may or may not be saved" in result.stderr and "panestria memory list" in result.stderr
    assert [memory["body"] for memory in panestria.listed()] == ["I drink tea."]  # Sent once, and it was saved.


def test_ctrl_c_after_the_text_was_sent_says_that_it_may_be_saved(
    panestria: Installed, monkeypatch: pytest.MonkeyPatch
) -> None:
    bounded = memory_client.MemoryClient._bounded

    async def stopped(self: Any, method: str, route: str, *request: Any) -> dict[str, Any]:
        answer = await bounded(self, method, route, *request)
        if method == at or route.startswith(at):
            raise KeyboardInterrupt
        return answer

    with monkeypatch.context() as patched:
        patched.setattr(memory_client.MemoryClient, "_bounded", stopped)
        at = "POST"
        assert "may or may not be saved" in panestria.run("memory", "add", "I drink tea.", status=130).stderr
        at = "GET"
        assert "saved" not in panestria.run("memory", "list", status=130).stderr
        at = "/v2/memory/search"  # That is only for a warning, after the text was saved.
        assert "Saved as" in panestria.run("memory", "add", "I like blue.").stdout
        gone, at = panestria.saved("I like red."), "POST"
        told = panestria.run("memory", "purge", gone, "--yes", status=130).stderr
        assert "did not confirm that the memory is deleted" in told and "run the same command again" in told
    assert {memory["body"] for memory in panestria.listed()} == {"I drink tea.", "I like blue."}


def test_a_change_that_waits_too_long_for_another_one_is_uncertain(panestria: Installed) -> None:
    item_id = panestria.saved("I drink tea.")
    with psycopg.connect(panestria.owner.task["dsn"]) as c:
        c.execute("SELECT 1 FROM panestria.memory_item WHERE id=%s FOR UPDATE", (item_id,))
        stderr = panestria.run("memory", "forget", item_id, status=1).stderr
    assert "may or may not be saved" in stderr
    assert panestria.listed()[0]["state"] == "ACTIVE"


def test_another_program_at_the_address_is_named(owner_setup: Owner, home: Path) -> None:  # noqa: F811
    here = Installed(owner_setup)
    for answer in (b"<html>Hello</html>", b"[]"):

        class Another(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(answer)  # noqa: B023

            def log_message(self, *_: object) -> None:
                pass

        with HTTPServer(("127.0.0.1", owner_setup.config.bind_port), Another) as server:
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            try:
                for command in (["list"], ["add", "I drink tea."]):
                    assert here.refused("memory", *command, status=2) == "memory_answer_unusable"
            finally:
                server.shutdown()
                worker.join()


def test_in_a_real_shell_closed_input_and_output_are_no_accident(panestria: Installed, home: Path) -> None:
    def shell(command: str) -> subprocess.CompletedProcess[str]:
        given = ["bash", "-c", f"set -o pipefail; {sys.executable} -m panestria.cli.main {command}"]
        environment = {**os.environ, "PANESTRIA_HOME": str(home)}
        return subprocess.run(given, env=environment, capture_output=True, text=True, timeout=60, check=False)

    # The reader ends before the command writes, so the write fails. The command says nothing, and the memory is saved:
    # for every command, 1 can mean that (docs/testing/CLI_EXIT_CODES.md).
    done = shell("memory add 'I drink tea.' | true")
    assert (done.returncode, done.stderr) == (1, "")
    assert [memory["body"] for memory in panestria.listed()] == ["I drink tea."]
    done = shell("memory add <&-")
    assert done.returncode == 2 and done.stderr.startswith("There is no text to save;")
    for command in (r"memory search $'\xff tea'", r"memory list --before $'\xff'", r"memory add $'\xff'"):
        done = shell(command)
        assert done.returncode in (1, 2) and done.stderr.count("\n") == 1 and "Traceback" not in done.stderr


def test_a_text_goes_only_to_the_app_of_this_installation(
    panestria: Installed, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = home / "local" / "local.json"
    settings.write_text(json.dumps({**json.loads(settings.read_text()), "project_id": str(uuid4())}))
    assert panestria.refused("memory", "add", "I drink tea.") == "server_scope_mismatch"
    assert (
        json.loads(panestria.run("memory", "list", "--config", str(panestria.owner.path), "--json").stdout)["memories"]
        == []
    )
    token = home / "local" / "other.token"
    token.write_text("another-synthetic-token-of-some-length")
    token.chmod(0o600)
    settings.write_text(json.dumps({**json.loads(settings.read_text()), "token_file": str(token)}))
    assert panestria.refused("memory", "list") == "authentication_lost"


@pytest.mark.parametrize(
    ("folder", "sentence"),
    [
        (None, "Panestria is not set up on this computer;"),
        ("relative/folder", "PANESTRIA_HOME is not an absolute path;"),
    ],
)
def test_a_computer_without_an_installation_is_told_what_to_do(
    tmp_path: Path, folder: str | None, sentence: str
) -> None:
    """In a process of its own, as a shell starts it."""
    clean = {key: value for key, value in os.environ.items() if not key.startswith("PANESTRIA_")}
    command = [sys.executable, "-m", "panestria.cli.main", "memory", "add", "I drink tea."]
    environment = {**clean, "PANESTRIA_HOME": folder or str(tmp_path)}
    result = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 2 and result.stdout == ""
    assert result.stderr.splitlines()[-1].startswith(sentence) and "Traceback" not in result.stderr
