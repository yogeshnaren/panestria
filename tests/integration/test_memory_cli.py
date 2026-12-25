"""``panestria memory`` against the running owner app, exactly as an owner types it.

Only the model is a fixture: it answers READY and keeps the prompt that it was given.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx2 as httpx
import pytest
from click.testing import Result
from test_local_provider import transport, valid_frames
from test_owner_serve import Owner, owner_setup, running  # noqa: F401  (a fixture)
from typer.testing import CliRunner

from panestria.cli import memory, memory_client
from panestria.cli.main import app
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
    # The source that the answer names leads to the memory.
    source = answer["sources"][0]["source_id"]
    assert f"Memory {item_id}: active\n" in panestria.run("memory", "show", source).stdout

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


def test_a_memory_counts_only_in_its_time(panestria: Installed) -> None:
    tomorrow = (datetime.now() + timedelta(days=1)).date().isoformat()
    today, yesterday = datetime.now().date().isoformat(), (datetime.now() - timedelta(days=1)).date().isoformat()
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
    for wrong in (["--from", "soon"], ["--until", "9999-12-31"]):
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
    assert panestria.refused("memory", "list", "--before", "second-page") == "invalid_memory_query"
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
    for words in (" ", "x" * 1001, "a\0b"):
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


def test_the_note_about_a_long_text_is_true(panestria: Installed) -> None:
    for words, fits in ((180, True), (250, False)):
        text = f"My {words} words: " + "green tea " * (words // 2)
        assert ("too long" not in panestria.run("memory", "add", text).stdout) is fits
        assert (text.strip() in panestria.ask("Which green tea do I drink?" + " Please think." * 10)[0]) is fits


def test_text_from_two_places_and_a_strange_key_are_refused(panestria: Installed, tmp_path: Path) -> None:
    file = tmp_path / "fact.txt"
    file.write_text("I drink tea.")
    assert panestria.refused("memory", "add", "I eat.", "--file", str(file), status=2) == "memory_text_twice"
    for key in ("", " ", "x" * 129, "a\nb", "a\0b"):
        assert panestria.refused("memory", "add", "I eat.", "--key", key, status=2) == "memory_key_invalid"
    assert panestria.listed() == []


def test_a_terminal_never_gets_a_command_from_a_stored_text(panestria: Installed) -> None:
    # Colours, a window title, a bell, a return to the start of the line, a right-to-left override, a zero-width space.
    unusual = "Red \x1b[31mtext\x1b]0;title\x07 end\rover \u202egnp.exe\u200b ünï 🫖 日本\nID  active  yes  false"
    item_id = panestria.saved(unusual, "--pin")
    assert panestria.listed()[0]["body"] == unusual  # Programs get the exact text, escaped by JSON.
    raw = panestria.run("memory", "list", "--json").stdout
    assert not set("\x1b\x07\r\u202e\u200b") & set(raw)
    for command in (["list"], ["search", "Red"], ["show", item_id]):
        shown = panestria.run("memory", *command).stdout
        assert not set("\x1b\x07\r\u202e\u200b") & set(shown), command
        assert "🫖 日本" in shown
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
    long = panestria.saved("Tone. " + "a" * 1000)
    assert panestria.refused("memory", "pin", long) == "memory_pin_budget_exceeded"
    assert panestria.refused("memory", "add", "b" * 1000, "--pin") == "memory_pin_budget_exceeded"
    panestria.run("memory", "forget", long)
    panestria.run("memory", "forget", long)  # Again is no mistake.
    for command in (["correct", long, "Tone."], ["pin", long]):
        assert panestria.refused("memory", *command) == "memory_suppressed"
    assert [memory["state"] for memory in panestria.listed()] == ["SUPPRESSED"]


@pytest.mark.usefixtures("home")
def test_without_a_server_nothing_is_saved_and_the_command_says_so(owner_setup: Owner) -> None:  # noqa: F811
    here = Installed(owner_setup)
    for command in (["add", "I drink tea."], ["list"], ["search", "tea"], ["show", "abcd1234"], ["forget", "abcd1234"]):
        assert here.refused("memory", *command, status=2) == "server_not_running"


def test_a_change_without_an_answer_is_reported_as_uncertain(
    panestria: Installed, monkeypatch: pytest.MonkeyPatch
) -> None:
    bounded = memory_client.MemoryClient._bounded

    async def silent(self: Any, method: str, route: str, body: Any) -> dict[str, Any]:
        answer = await bounded(self, method, route, body)
        if method == "POST":
            raise httpx.ReadTimeout("synthetic")
        return answer

    monkeypatch.setattr(memory_client.MemoryClient, "_bounded", silent)
    result = panestria.run("memory", "add", "I drink tea.", status=2)
    assert "may or may not be saved" in result.stderr and "panestria memory list" in result.stderr
    assert [memory["body"] for memory in panestria.listed()] == ["I drink tea."]  # Sent once, and it was saved.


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
