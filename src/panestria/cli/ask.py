"""Explicit local Ask client; token files keep credentials out of command arguments."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import httpx2 as httpx
import typer
from pydantic import ValidationError

from panestria.cli.live_answer import CUT, MEDIA_TYPE, AnswerEvents, literal, was_cut
from panestria.config_local import LocalApplicationRejected, chosen_settings, load_local_settings
from panestria.contracts.ask import AskSubmission

_TOKEN_FILE = typer.Option(None, "--token-file", exists=True, dir_okay=False)
_QUESTION_FILE = typer.Option(None, "--question-file", exists=True, dir_okay=False)


class _LiveText:
    """An answer on the owner's terminal, which gets the model's text while it is written."""

    def __init__(self) -> None:
        self.unconfirmed = ""

    def add(self, text: str) -> None:
        self.unconfirmed += text
        typer.echo(literal(text), nl=False)

    def finish(self, answer: str) -> None:
        """The complete answer is confirmed. Only what is not on the screen yet is written."""
        if not answer.startswith(self.unconfirmed):
            self.close()
            self.unconfirmed = ""
        typer.echo(literal(answer[len(self.unconfirmed) :]))
        self.unconfirmed = ""

    def close(self) -> None:
        if self.unconfirmed:
            typer.echo("\n[The text above is incomplete or unconfirmed. Do not rely on it.]")


def _send(url: str, token: str, submission: AskSubmission, live: _LiveText | None) -> tuple[bool, dict[str, Any]]:
    """Whether the question was answered, and the reply."""
    headers = {"Authorization": f"Bearer {token}", **({"Accept": MEDIA_TYPE} if live else {})}
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=65) as client:
        with client.stream("POST", url, json=submission.model_dump(), headers=headers) as response:
            streamed = response.headers.get("content-type", "").startswith(MEDIA_TYPE)
            events, chunks, total = AnswerEvents(), [], 0
            for chunk in response.iter_bytes():
                total += len(chunk)
                if total > 1024 * 1024:
                    raise ValueError("api_response_limit")
                if not streamed:
                    chunks.append(chunk)
                elif (text := events.feed(chunk)) and live:
                    live.add(text)
            return events.end() if streamed else (response.status_code == 200, json.loads(b"".join(chunks)))


def _source(number: int, source: dict[str, object], here: bool) -> str:
    """Name a text that the answer used. A memory gets the short name that `panestria memory list` shows, too.

    ``here``: the installation of this computer has answered, so `panestria memory` knows the memory.
    """
    item = source.get("item_id")
    if isinstance(item, str) and re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", item):
        return f"Memory {number}: {item[:8]}" + (f" | panestria memory show {item[:8]}" if here else "")
    return literal(f"Context source {number}: {source['source_id']} (revision {source['revision_id']})")


def ask_command(
    question: str | None = typer.Argument(None),
    project: str | None = typer.Option(None, "--project"),
    base_url: str | None = typer.Option(None, "--base-url"),
    token_file: Path | None = _TOKEN_FILE,
    question_file: Path | None = _QUESTION_FILE,
    privacy: str = typer.Option("PRIVATE", "--privacy"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Ask offline; provide a question argument, a file or bounded standard input.

    Without --project, --base-url and --token-file it asks the app of this computer's installation.
    """
    try:
        here = project is None and base_url is None and token_file is None
        if here:
            settings, _ = load_local_settings(chosen_settings(None))
            project, base_url, token_file = str(settings.project_id), settings.origin, settings.token_file
        elif project is None or token_file is None:
            raise LocalApplicationRejected("project_and_token_file_required")
        elif base_url is None:  # Not an empty one: that is a mistake, and the question must not go elsewhere.
            base_url = "http://127.0.0.1:8766"
        parts = urlsplit(base_url)
        if (
            parts.scheme != "http"
            or parts.hostname is None
            or parts.port is None
            or parts.path
            or parts.query
            or parts.fragment
            or parts.username
        ):
            raise ValueError("invalid_loopback_url")
        if parts.hostname != "localhost" and not ipaddress.ip_address(parts.hostname).is_loopback:
            raise ValueError("invalid_loopback_url")
        stat = token_file.stat()
        if (
            token_file.is_symlink()
            or stat.st_uid != os.getuid()
            or stat.st_mode & 0o077
            or not 16 <= stat.st_size <= 256
        ):
            raise ValueError("token_file_must_be_private")
        token = token_file.read_text().strip()
        if question is not None and question_file is not None:
            raise ValueError("choose_one_question_source")
        if question_file is not None:
            with question_file.open("rb") as stream:
                question = stream.read(4097).decode()
        elif question is None:
            question = sys.stdin.buffer.read(4097).decode()
        submission = AskSubmission.model_validate(
            {
                "request_id": str(uuid4()),
                "project_id": project,
                "question": question,
                "privacy_label": privacy,
            }
        )
        live = _LiveText() if sys.stdout and sys.stdout.isatty() and not json_output else None
        try:
            answered, body = _send(f"{base_url}/v1/ask", token, submission, live)
            if not isinstance(body, dict) or (answered and body.get("request_id") != submission.request_id):
                raise ValueError("invalid_api_answer")  # Before the text on the screen counts as confirmed.
            text = body.get("text", "Response not retained; receipt available.")
            if not isinstance(text, str):
                raise ValueError("invalid_api_answer")
            if answered and live:
                live.finish(text)
        finally:
            if live:
                live.close()
        if not answered:
            code = body.get("code", "ask_unavailable")
            if not isinstance(code, str) or re.fullmatch(r"[a-z0-9_]{1,80}", code) is None:
                code = "ask_unavailable"
            typer.echo(json.dumps({"code": code}), err=True)
            raise typer.Exit(1)
        if json_output:
            typer.echo(json.dumps(body))
        else:
            lines = [] if live else [text]
            lines.append(literal(f"Request: {body.get('request_id')} | {body.get('state')} | offline"))
            for number, source in enumerate(body.get("sources", []), 1):  # The answer cites these numbers.
                lines.append(_source(number, source, here))
            if live and was_cut(body):
                lines.append(CUT)
            typer.echo("\n".join(lines))  # At once: an error in a source leaves stdout empty.
    except LocalApplicationRejected as exc:
        typer.echo(json.dumps({"code": exc.code}), err=True)
        raise typer.Exit(2) from None
    except (ValueError, ValidationError, OSError, httpx.HTTPError, KeyError, TypeError, RecursionError):
        # The last three: another program answers on this port.
        typer.echo(json.dumps({"code": "ask_input_or_api_unavailable"}), err=True)
        raise typer.Exit(2) from None
