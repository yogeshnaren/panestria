"""``panestria memory``: what Ask knows about its owner. It talks to the running app, as ``ask`` and ``tui`` do."""

from __future__ import annotations

import json
import shutil
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from enum import Enum
from pathlib import Path
from typing import Annotated, Any

import typer

from panestria.cli.memory_client import MemoryClient
from panestria.cli.tui import literal, wrapped
from panestria.cli.tui_client import TerminalUnavailable
from panestria.config_local import LocalApplicationRejected, chosen_settings
from panestria.contracts.classification import CanonicalClass
from panestria.contracts.memory import EARLIEST, LATEST, MemoryRecord, MemorySubmissionV2, PurgedMemory

memory_app = typer.Typer(no_args_is_help=True, help="Save, find, correct, forget and delete what Ask knows about you.")

TEXT_LIMIT = 4096  # As for a question. Ask could not use more: a whole prompt is smaller.
_KEY_LIMIT = 128
_WORDS_LIMIT = 1000  # They are part of the address of the request.
# Ask finds a memory by its words, but the words of a RESTRICTED one are never indexed. Of the labels that are,
# this is the strictest: nothing but the local model may read it.
_LABEL: CanonicalClass = "CONFIDENTIAL"

_SENTENCES = {
    "setup_required": "Panestria is not set up on this computer; set it up, or name its local.json with --config.",
    "panestria_home_must_be_absolute": "PANESTRIA_HOME is not an absolute path; write it from the beginning, like "
    "/home/you/panestria.",
    "home_folder_unknown": "This user has no home folder; set PANESTRIA_HOME, or name local.json with --config.",
    "server_not_running": "Panestria is not running; start it in another terminal with: panestria serve",
    "server_scope_mismatch": "The running Panestria belongs to another installation; restart it, or name the right "
    "local.json with --config.",
    "authentication_lost": "The running Panestria does not accept the token of this installation; restart it with: "
    "panestria serve",
    "memory_unanswered": "Panestria did not answer in time; try again.",
    "memory_answer_unusable": "Another program answers at the address of Panestria; stop it, or choose another "
    "bind_port in local.json.",
    "memory_change_unconfirmed": "Panestria did not confirm the change, so it may or may not be saved; look at it "
    "with: panestria memory list",
    "request_unavailable": "The running Panestria does not know this request; restart it with the installed version: "
    "panestria serve",
    "ask_not_configured": "The running Panestria has no Ask and so no memories; start it with: panestria serve",
    "database_unavailable": "The database of Panestria does not answer; start it, then try again.",
    "rate_limited": "Panestria got too many requests in one minute; wait a minute, then try again.",
    "memory_text_missing": "There is no text to save; write it after the command, for example: panestria memory add "
    '"I drink tea, not coffee."',
    "memory_text_twice": "The text is given twice; use either the argument or --file.",
    "memory_text_too_long": f"The text is longer than {TEXT_LIMIT} bytes; save one fact at a time.",
    "memory_text_invalid": "The text is not plain UTF-8 text; save it as UTF-8 and try again.",
    "memory_file_unreadable": "The file cannot be read; check its name and its permissions.",
    "memory_key_invalid": f"A key needs 1 to {_KEY_LIMIT} characters; choose a short word such as: drink",
    "memory_time_invalid": "This is not a day or a time; write it like 2027-01-31 or 2027-01-31T18:00.",
    "memory_time_order": "The end has to be later than now and later than the start; choose another --until or --from.",
    "memory_words_invalid": f"Search needs some words, at most {_WORDS_LIMIT} bytes; write words from the memory.",
    "memory_id_invalid": "This is not the id of a memory; write at least its first 4 characters, as shown by: "
    "panestria memory list",
    "memory_id_ambiguous": "More than one memory has an id that begins like this; write more characters of it, as "
    "shown by: panestria memory list --json",
    "memory_purged": "This memory is deleted for good; what is left of it shows: panestria memory show",
    "memory_purge_needs_yes": "Nobody can answer a question here; look at the memory first, then repeat the command "
    "with --yes.",
    "memory_purge_begun": "The deletion of this memory has begun, so it does not come back; finish it with: panestria "
    "memory purge",
    "memory_purge_declined": "Nothing is deleted; the memory is as it was.",
    "memory_purge_unconfirmed": "Panestria did not confirm that the memory is deleted; wait a minute, then run the "
    "same command again.",
    "memory_unknown": "No memory has this id; look at the ids with: panestria memory list",
    "invalid_memory_query": "Panestria cannot use this id or these words; look at the ids with: panestria memory list",
    "not_found": "This memory or page does not exist; look again with: panestria memory list",
    "version_conflict": "Somebody changed this memory at the same moment, so nothing was saved; look at it with "
    "panestria memory show, then try again.",
    "memory_suppressed": "This memory is forgotten; restore it first with: panestria memory restore",
    "memory_pin_budget_exceeded": "The pinned memories would not fit beside a question any more; shorten this one, or "
    "unpin another one.",
    "memory_pin_limit_exceeded": "Too many memories are pinned; unpin one first.",
    "memory_pin_needs_own_text": "This memory began as a note from a Build, so it cannot be pinned, also not after "
    "a correction; save what matters in your own words as a new memory, and pin that. If the note is pinned, unpin it "
    "before you correct it.",
    "memory_key_pinned": "Ask uses the newest memory with a key, so an older one cannot be pinned; correct or unpin "
    "the pinned one, or forget the newer one.",
    "pinned_memory_limit": "Too many memories are pinned to search; unpin some of them first.",
}
# It is done, but not all of it is as its owner expects.
_WARNINGS = {
    "memory_old_copies": "But the files of the database still have old copies of it, because another program reads "
    "the database; run the same command again later.",
    "memory_old_copies_slow": "But the files of the database still have old copies of it, because a table is too "
    "large to write it anew without stopping questions; when nobody asks anything for a minute, run the same command "
    "again with --rewrite.",
    "memory_old_copies_failed": "But the files of the database still have old copies of it, because it could not "
    "write them anew; look if its disk is full, then run the same command again.",
    "memory_too_long_for_ask": "But it is too long to fit beside a question, so answers will miss it; correct it to a "
    "shorter text.",
    "memory_no_room_beside_pins": "But it does not fit beside a question and the pinned memories, so answers will miss "
    "it; correct it to a shorter text, or unpin one.",
    "memory_without_words": 'But it has only words like "this" and "is", which a search ignores, so no question finds '
    "it; correct it to a text with other words, or pin it.",
}
# Why old copies are left, as Panestria says it.
_OLD_COPIES = {
    "in_use": "memory_old_copies",
    "too_slow": "memory_old_copies_slow",
    "failed": "memory_old_copies_failed",
}
# Nothing was changed, so the command can simply run again. Everything else is a refusal of the server, or a change
# that may be saved.
_NOT_ASKED = {
    "server_not_running",
    "memory_unanswered",
    "memory_answer_unusable",
    "memory_text_missing",
    "memory_text_twice",
    "memory_text_too_long",
    "memory_text_invalid",
    "memory_file_unreadable",
    "memory_key_invalid",
    "memory_time_invalid",
    "memory_time_order",
    "memory_words_invalid",
    "memory_id_invalid",
    "memory_purge_needs_yes",
}


class Kind(str, Enum):
    fact = "fact"
    preference = "preference"
    procedure = "procedure"


Id = Annotated[str, typer.Argument(help="The id of the memory, or its beginning if no other id begins like that.")]
Text = Annotated[str | None, typer.Argument(help="The text. Without it, it is read from --file or standard input.")]
File = Annotated[Path | None, typer.Option("--file", exists=True, dir_okay=False, help="Read the text from this file.")]
Config = Annotated[
    Path | None,
    typer.Option("--config", help="The settings of Ask (local.json). Defaults to this computer's installation."),
]
Json = Annotated[bool, typer.Option("--json", help="Print JSON for programs, with the exact text.")]


@contextmanager
def _server(config: Path | None, as_json: bool) -> Iterator[MemoryClient]:
    """The running app. Whatever is refused ends the command with one sentence."""
    try:
        yield MemoryClient(chosen_settings(config))
        return
    except LocalApplicationRejected as exc:
        code, status = exc.code, 2
        sentence = f"The settings of Panestria cannot be used ({code}); check local.json and the token next to it."
    except TerminalUnavailable as exc:
        code, status = exc.code, 2 if exc.code in _NOT_ASKED else 1
        sentence = f"Panestria refused this ({code}); look at the memory with: panestria memory list"
    except KeyboardInterrupt as stopped:
        if not stopped.args:
            raise
        code, status, sentence = stopped.args[0], 130, ""
    sentence = _SENTENCES.get(code, sentence)
    typer.echo(json.dumps({"code": code, "message": sentence}) if as_json else sentence, err=True)
    raise typer.Exit(status)


def _text(given: str | None, file: Path | None) -> str:
    if given is not None and file is not None:
        raise TerminalUnavailable("memory_text_twice")
    try:
        if file is not None:
            with file.open("rb") as stream:
                raw = stream.read(TEXT_LIMIT + 1)
        elif given is not None:
            raw = given.encode()
        elif sys.stdin is None:  # The shell closed it, with <&-
            raw = b""
        else:
            if sys.stdin.isatty():
                typer.echo("Write the text, then press Enter and Ctrl+D.", err=True)
            raw = sys.stdin.buffer.read(TEXT_LIMIT + 1)
        if len(raw) > TEXT_LIMIT:
            raise TerminalUnavailable("memory_text_too_long")
        text = raw.decode().strip()
    except UnicodeError:
        raise TerminalUnavailable("memory_text_invalid") from None
    except OSError:
        raise TerminalUnavailable("memory_file_unreadable") from None
    if not text:
        raise TerminalUnavailable("memory_text_missing")
    if "\0" in text:  # PostgreSQL cannot store it.
        raise TerminalUnavailable("memory_text_invalid")
    return text


def _moment(given: str | None, *, end: bool = False) -> datetime | None:
    """A time, or a whole day: it begins at midnight, and as an end it still counts. In the time of this computer."""
    if given is None:
        return None
    try:
        try:
            moment = datetime.combine(date.fromisoformat(given) + timedelta(days=end), time())
        except ValueError:
            moment = datetime.fromisoformat(given)
        moment = moment.astimezone()
    except (ValueError, OverflowError, OSError):
        raise TerminalUnavailable("memory_time_invalid") from None
    if not EARLIEST <= moment <= LATEST:
        raise TerminalUnavailable("memory_time_invalid")
    return moment


def _line(stored: str) -> str:
    """Stored text on one line, without anything that a terminal would obey."""
    return literal(" ".join(stored.split()))


def _when(moment: datetime) -> str:
    return moment.astimezone().strftime("%Y-%m-%d %H:%M")


def _state(memory: MemoryRecord) -> str:
    if memory.state == "SUPPRESSED":
        return "forgotten"
    if memory.validity != "CURRENT":
        return "ended" if memory.validity == "ENDED" else "later"
    return "not used" if memory.label == "RESTRICTED" and not memory.pinned else "active"


def _use(pinned: bool, label: str = _LABEL, begin: datetime | None = None) -> str:
    """What an active memory means for the next question."""
    if pinned:
        sentence = "It is part of every question."
    elif label == "RESTRICTED":
        sentence = "No question finds it, because it is RESTRICTED. Pin it to use it."
    else:
        sentence = "Ask uses it for questions that share a word with it."
    return f"It counts from {_when(begin)} on. {sentence}" if begin else sentence


def _use_of(memory: MemoryRecord) -> str:
    if memory.state == "SUPPRESSED":
        return "Answers do not use it, because it is forgotten."
    if memory.validity == "ENDED":
        return "Answers do not use it, because its time has ended."
    return _use(memory.pinned, memory.label, memory.valid_from if memory.validity == "LATER" else None)


def _warning(server: MemoryClient, item_id: str, text: str, *, counts_now: bool) -> str | None:
    """Why no question will use this saved text, if that is so. Whoever saves it wants to know it now."""
    from panestria.memory.context import ContextCompiler, reference_entry, size_with_memories

    def size(*texts: str) -> int:
        entries = [reference_entry("0" * 36, "0" * 36, "0" * 64, body, None) for body in texts]
        question = "?" * 200  # A short one. A longer one leaves less room.
        return len(ContextCompiler(include_charter=server.config.assistant_charter).render(question, entries).encode())

    if size(text) > size_with_memories(size()):
        return "memory_too_long_for_ask"
    try:
        # A question with the words of the text itself. Every search also returns all pins.
        hits = server.search(text.encode()[:_WORDS_LIMIT].decode(errors="ignore"))
    except (TerminalUnavailable, KeyboardInterrupt):
        return None  # The text is saved, so this must not look like a refusal.
    pins = [hit["body"] for hit in hits if hit["pinned"]]
    if size(*pins, text) > size_with_memories(size(*pins)):
        return "memory_no_room_beside_pins"
    found = len(hits) == 20 or any(hit["ref"]["item_id"] == item_id for hit in hits)
    return None if found or not counts_now else "memory_without_words"


def _print_rows(rows: list[tuple[str, str, bool, str]]) -> None:
    room = max(20, shutil.get_terminal_size().columns - 29) if sys.stdout and sys.stdout.isatty() else None
    typer.echo("ID        STATE      PINNED  TEXT")
    for item_id, state, pinned, body in rows:
        text = _line(body)
        if room is not None and len(wrapped(text, room)) > 1:
            text = wrapped(text, room - 1)[0] + "…"
        typer.echo(f"{item_id[:8]}  {state:<9}  {'yes' if pinned else 'no':<6}  {text}")


def _print_text(stored: str) -> None:
    # Indented, so that a line of the text never looks like a line of this command.
    for line in stored.splitlines():
        typer.echo("    " + literal(line.expandtabs()))


def _saved(result: dict[str, Any], sentence: str, as_json: bool, warning: str | None = None) -> None:
    if warning is not None:
        result = {**result, "warning": {"code": warning, "message": _WARNINGS[warning]}}
        sentence += " " + _WARNINGS[warning]
    typer.echo(json.dumps(result) if as_json else sentence)


def _changed(server: MemoryClient, done: str, result: dict[str, Any], memory: MemoryRecord, as_json: bool) -> None:
    """Say what the change means for the next question. ``memory`` is what it is now."""
    warning = None
    if _state(memory) in {"active", "later"} and not memory.pinned and memory.label != "RESTRICTED":
        warning = _warning(server, memory.item_id, memory.body, counts_now=memory.validity == "CURRENT")
    _saved(result, f"{done} {memory.item_id[:8]}. {_use_of(memory)}", as_json, warning)


@memory_app.command()
def add(
    text: Text = None,
    file: File = None,
    kind: Annotated[Kind, typer.Option("--kind", help="What the text is.")] = Kind.fact,
    pin: Annotated[bool, typer.Option("--pin", help="Send it with every question.")] = False,
    key: Annotated[
        str | None, typer.Option("--key", help="Of the facts with the same key, an answer uses only the newest.")
    ] = None,
    begin: Annotated[str | None, typer.Option("--from", help="The day or time from which it counts.")] = None,
    end: Annotated[str | None, typer.Option("--until", help="The last day on which it counts, or a time.")] = None,
    config: Config = None,
    as_json: Json = False,
) -> None:
    """Save one fact, for example: panestria memory add "I drink tea, not coffee." """
    with _server(config, as_json) as server:
        body = _text(text, file)
        key = key if key is None else key.strip()
        if key is not None and not (0 < len(key) <= _KEY_LIMIT and key.isprintable()):
            raise TerminalUnavailable("memory_key_invalid")
        valid_from, valid_until, now = _moment(begin), _moment(end, end=True), datetime.now().astimezone()
        if valid_until is not None and valid_until <= max(now, valid_from or now):
            raise TerminalUnavailable("memory_time_order")
        document = MemorySubmissionV2(
            schema_version=2,
            body=body,
            label=_LABEL,
            kind=kind.value,
            pinned=pin,
            conflict_key=key,
            valid_from=valid_from,
            valid_until=valid_until,
        )
        result = server.add(document)
        later = valid_from if valid_from and valid_from > now else None
        warning = None if pin else _warning(server, result["item_id"], body, counts_now=later is None)
        _saved(result, f"Saved as {result['item_id'][:8]}. {_use(pin, begin=later)}", as_json, warning)


@memory_app.command("list")
def list_command(
    limit: Annotated[int, typer.Option("--limit", min=1, max=20, help="How many to show.")] = 20,
    before: Annotated[str | None, typer.Option("--before", help="Go on after the page that named this id.")] = None,
    config: Config = None,
    as_json: Json = False,
) -> None:
    """Show the memories, the newest text first, forgotten ones too."""
    with _server(config, as_json) as server:
        page = server.page(before=before, limit=limit)
        if as_json:
            typer.echo(json.dumps(page.model_dump(mode="json")))  # Escapes everything that is not ASCII.
            return
        if not page.memories:
            typer.echo('Nothing is saved here. Save a fact with: panestria memory add "I drink tea, not coffee."')
            return
        _print_rows([(memory.item_id, _state(memory), memory.pinned, memory.body) for memory in page.memories])
        if page.next_cursor:
            typer.echo(f"There are more: panestria memory list --limit {limit} --before {page.next_cursor}")


@memory_app.command()
def search(
    words: Annotated[str, typer.Argument(help="Some words. One of them is enough to find a memory.")],
    config: Config = None,
    as_json: Json = False,
) -> None:
    """Show what Ask would find for these words."""
    with _server(config, as_json) as server:
        try:
            size = len(words.encode())
        except UnicodeError:  # An argument can be bytes that are no text.
            raise TerminalUnavailable("memory_words_invalid") from None
        if not words.strip() or "\0" in words or size > _WORDS_LIMIT:
            raise TerminalUnavailable("memory_words_invalid")
        hits = server.search(words)
        if as_json:
            typer.echo(json.dumps({"hits": hits}))
            return
        rows = [(hit["ref"]["item_id"], "active", hit["pinned"], hit["body"], hit["rank"] > 0) for hit in hits]
        found, others = [row[:4] for row in rows if row[4]], [row[:4] for row in rows if not row[4]]
        if found:
            _print_rows(found)
        else:
            typer.echo("No memory that is in use shares a word with this.")
        if others:
            typer.echo("Pinned, so also part of the question:")
            _print_rows(others)


@memory_app.command()
def show(memory_id: Id, config: Config = None, as_json: Json = False) -> None:
    """Show one memory with every text it ever had."""
    with _server(config, as_json) as server:
        memory = server.find_any(memory_id)
        if isinstance(memory, PurgedMemory):
            if as_json:
                typer.echo(json.dumps(memory.model_dump(mode="json")))
                return
            typer.echo(f"Memory {memory.item_id}: deleted for good, {_when(memory.purged_at)}")
            typer.echo("With it went: " + "; ".join(_parts(memory.model_dump())))
            return
        revisions = server.revisions(memory)
        if as_json:
            typer.echo(json.dumps({**memory.model_dump(mode="json"), "revisions": revisions}))
            return
        typer.echo(f"Memory {memory.item_id}: {_state(memory)}{', pinned' if memory.pinned else ''}")
        typer.echo(_use_of(memory))
        details = [f"kind {memory.kind}", f"label {memory.label}"]
        if memory.conflict_key is not None:
            details.append(f"key {_line(memory.conflict_key)}")
        details.append(f"counts from {_when(memory.valid_from)}")
        ends = [moment for moment in (memory.valid_until, memory.retain_until) if moment is not None]
        if ends:
            details.append(f"until {_when(min(ends))}")
        typer.echo("Details: " + ", ".join(details))
        for revision in revisions:
            # The date of a text from before the labels is the date of their introduction, not its own.
            written = revision["classification"]
            when = ""
            if written["origin"] == "SOURCE_WRITE":
                when = f", {_when(datetime.fromisoformat(written['created_at']))}"
            current = " (current)" if revision["revision"] == memory.revision else ""
            typer.echo(f"Text {revision['revision']}{when}{current}:")
            _print_text(revision["body"])


@memory_app.command()
def correct(memory_id: Id, text: Text = None, file: File = None, config: Config = None, as_json: Json = False) -> None:
    """Replace the text of a memory. The old text stays in its history."""
    with _server(config, as_json) as server:
        body = _text(text, file)
        memory = server.find(memory_id)
        result = server.correct(memory, body=body)
        _changed(server, "Corrected", result, memory.model_copy(update={"body": body}), as_json)


@memory_app.command()
def forget(memory_id: Id, config: Config = None, as_json: Json = False) -> None:
    """Stop using a memory for answers. This does not delete its text."""
    with _server(config, as_json) as server:
        memory = server.find(memory_id)
        short = memory.item_id[:8]
        _saved(
            server.use(memory, wanted=False),
            f"Forgotten: answers no longer use {short}. Its text is not deleted; only panestria memory purge does "
            f"that. Undo this with: panestria memory restore {short}",
            as_json,
        )


@memory_app.command()
def restore(memory_id: Id, config: Config = None, as_json: Json = False) -> None:
    """Use a forgotten memory again."""
    with _server(config, as_json) as server:
        memory = server.find(memory_id)
        result = server.use(memory, wanted=True)
        _changed(server, "Restored", result, memory.model_copy(update={"state": "ACTIVE"}), as_json)


def _many(number: int, thing: str) -> str:
    return f"{number} {thing}" + ("" if number == 1 else "s")


def _parts(counts: dict[str, Any]) -> list[str]:
    """What a purge deletes, from the numbers that Panestria gives before and after it."""
    parts = [
        ("texts", "text", "{} of this memory"),
        ("answers", "answer", "the digests of {} that used it"),
        ("corrections", "correction", "{} that you wrote to such an answer, or with the same words"),
        ("examples", "reviewed example", "{} with the same words"),
    ]
    return [sentence.format(_many(counts[name], thing)) for name, thing, sentence in parts if counts[name]]


def _confirm_purge(memory: MemoryRecord, counts: dict[str, Any]) -> None:
    lines = [f"Memory {memory.item_id[:8]}: {_line(memory.body)}", "This deletes for good:"]
    lines += ["- " + part for part in _parts(counts)]
    others = [item_id[:8] for item_id in counts["other_memories"]]
    if others:
        more = f" and {len(others) - 5} more" if len(others) > 5 else ""
        lines.append(f"Other memories with the same words stay: {', '.join(others[:5])}{more}")
    if counts["similar_count"]:
        named = [f"{each['kind']} {each['id'][:8]}" for each in counts["similar"][:5]]
        more = f" and {counts['similar_count'] - 5} more" if counts["similar_count"] > 5 else ""
        lines.append(f"These have it only as a part of longer words, and stay: {', '.join(named)}{more}")
    if counts["single_word"] and (counts["corrections"] or counts["examples"]):
        lines.append("A text of this memory is a single word. So every correction and example with that word goes.")
    # Not typer.confirm: a part of its question goes to standard output, where only the result belongs.
    typer.echo("\n".join([*lines, "It cannot be undone.", "Delete this memory for good? [y/N]: "]), nl=False, err=True)
    if sys.stdin.buffer.readline().strip().lower() not in {b"y", b"yes"}:
        raise TerminalUnavailable("memory_purge_declined")


@memory_app.command()
def purge(
    memory_id: Id,
    yes: Annotated[bool, typer.Option("--yes", help="Delete it without a question, as a script needs it.")] = False,
    rewrite: Annotated[
        bool, typer.Option("--rewrite", help="Remove old copies from large tables too. Questions can fail meanwhile.")
    ] = False,
    config: Config = None,
    as_json: Json = False,
) -> None:
    """Delete a memory for good, with every text it ever had. This cannot be undone."""
    with _server(config, as_json) as server:
        memory = server.find_any(memory_id)
        if isinstance(memory, MemoryRecord) and not yes:
            if sys.stdin is None or not sys.stdin.isatty():
                raise TerminalUnavailable("memory_purge_needs_yes")
            _confirm_purge(memory, server.purge_preview(memory))
        result = server.purge(memory, rewrite=rewrite)
        while result.get("state") == "PURGING":  # Each request does a part, if very many answers used the memory.
            if not as_json:
                typer.echo(f"Still deleting: {_many(result['answers'], 'answer')} done.", err=True)
            result = server.purge(memory, rewrite=rewrite)
        reason = result.get("old_copies_reason")
        _saved(
            result,
            f"Deleted for good: {memory.item_id[:8]}. Copies outside of the database stay, for example in backups.",
            as_json,
            None if result.get("old_copies_removed") is True else _OLD_COPIES.get(str(reason), "memory_old_copies"),
        )


def _pin(memory_id: str, pinned: bool, config: Path | None, as_json: bool) -> None:
    with _server(config, as_json) as server:
        memory = server.find(memory_id)
        if memory.pinned == pinned:  # Without this, every repetition would add the same text to the history.
            ref = {"item_id", "revision_id", "revision", "row_version", "source_id", "sha256"}
            result = {"schema_version": 2, **memory.model_dump(include=ref)}
        else:
            # The fact is as old as before. With a new time it would win over a newer fact with its key.
            result = server.correct(memory, pinned=pinned, valid_from=memory.valid_from.isoformat())
        done, memory = "Pinned" if pinned else "Unpinned", memory.model_copy(update={"pinned": pinned})
        _changed(server, done, result, memory, as_json)


@memory_app.command()
def pin(memory_id: Id, config: Config = None, as_json: Json = False) -> None:
    """Send a memory with every question, not only with matching ones."""
    _pin(memory_id, True, config, as_json)


@memory_app.command()
def unpin(memory_id: Id, config: Config = None, as_json: Json = False) -> None:
    """Send a memory only with questions that share a word with it."""
    _pin(memory_id, False, config, as_json)
