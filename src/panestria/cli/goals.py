"""Goal CLI. Requests go to a loopback API and do not approve anything."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from http.client import HTTPException
from pathlib import Path
from typing import NoReturn
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4

import typer
from pydantic import BaseModel, ValidationError

from panestria.api.limits import MAX_BODY_BYTES
from panestria.api.views import ArtifactBody, CancelResult, EventPage, GoalStatus, GoalSubmission
from panestria.config_local import read_private
from panestria.explanations import explain

goal_app = typer.Typer(no_args_is_help=True)
artifact_app = typer.Typer(no_args_is_help=True)
_LOOPBACK = frozenset({"127.0.0.1", "localhost"})
_MAX_ANSWER_BYTES = 16 * 1024 * 1024
# The fields of a refusal, as JSON. Another program on this port may send anything, also the token it was given.
_REFUSAL = {
    "code": r'"[a-z0-9_]{1,80}"',
    "correlation_id": r'"[0-9a-f-]{36}"',
    "message": r'"[a-z0-9_]{1,80}"',
    "retryable": r"true|false",
}
TOKEN = typer.Option(
    None,
    "--token",
    help="Discouraged: other programs on this computer can read it in the process list. "
    "Use --token-file or the environment variable PANESTRIA_TOKEN.",
)
TOKEN_FILE = typer.Option(None, "--token-file", help="A private file (mode 600) with the token of the API.")
_CONTRACT = typer.Option(..., "--contract", exists=True, dir_okay=False)
_KEY = typer.Option(..., "--idempotency-key")
_SUBMIT_BASE = typer.Option(..., "--base-url")
_STATUS_GOAL = typer.Argument(...)
_STATUS_BASE = typer.Option(..., "--base-url")
_EVENTS_GOAL = typer.Argument(...)
_AFTER = typer.Option("0", "--after")
_EVENTS_BASE = typer.Option(..., "--base-url")
_CANCEL_GOAL = typer.Argument(...)
_CANCEL_VERSION = typer.Option(..., "--expected-version")
_CANCEL_REASON = typer.Option(..., "--reason")
_CANCEL_BASE = typer.Option(..., "--base-url")
Send = Callable[[Request], tuple[int, bytes]]


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_: object) -> None:
        return None


# The token goes to the loopback server only: no proxy of the environment, no redirect to another address.
_OPENER = build_opener(ProxyHandler({}), _NoRedirect)


def _fail(code: str, exit_code: int = 1) -> NoReturn:
    typer.echo(json.dumps({"code": code}), err=True)
    raise typer.Exit(code=exit_code)


def loopback_base(base_url: str) -> str:
    try:
        parts = urlsplit(base_url)
        valid = parts.scheme == "http" and parts.hostname in _LOOPBACK and parts.username is None and parts.port != 0
    except ValueError:  # For example a port that is not a number.
        valid = False
    if not valid or re.fullmatch(r"[!-~]+", base_url) is None:
        _fail("invalid_loopback_url", 2)
    return base_url.rstrip("/")


def url_part(value: str) -> str:
    """``value`` as one part of an address, whatever it contains."""
    try:
        return quote(value, safe="")
    except UnicodeEncodeError:  # Bytes on the command line that are not UTF-8.
        _fail("invalid_request_value", 2)


def api_token(token: str | None, token_file: Path | None) -> str:
    """The token of the API from its private file, from the environment or, discouraged, from the command line."""
    if token is not None and token_file is not None:
        _fail("choose_one_token_source", 2)
    if token_file is not None:
        token = read_private(token_file, 256).decode("ascii", "replace").strip()
    elif token is None:
        token = os.environ.get("PANESTRIA_TOKEN")
    if not token:
        _fail("api_token_required", 2)
    if re.fullmatch(r"[!-~]+", token) is None:
        _fail("invalid_api_token", 2)
    return token


def _default_send(request: Request) -> tuple[int, bytes]:
    try:
        try:
            response = _OPENER.open(request, timeout=5)
        except HTTPError as refusal:
            response = refusal  # It is the response too.
        with response:
            return int(response.status), response.read(_MAX_ANSWER_BYTES)
    except (OSError, HTTPException):
        payload = {
            "code": "api_unavailable",
            "correlation_id": str(uuid4()),
            "message": "api_unavailable",
            "retryable": True,
        }
        return 503, json.dumps(payload, separators=(",", ":")).encode()
    except ValueError:  # An idempotency key that cannot be a header.
        _fail("invalid_request_value", 2)


def submit_contract(
    *,
    base_url: str,
    token: str,
    contract_path: Path,
    idempotency_key: str,
    send: Send = _default_send,
) -> tuple[int, dict[str, object]]:
    base = loopback_base(base_url)
    body = contract_path.read_bytes()
    if len(body) > MAX_BODY_BYTES:
        _fail("contract_too_large")
    request = Request(
        f"{base}/v1/goals",
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Idempotency-Key": idempotency_key,
        },
        method="POST",
    )
    status, payload = send(request)
    return _finish(status, payload, GoalSubmission)


def read_status(
    *,
    base_url: str,
    token: str,
    goal_id: str,
    send: Send = _default_send,
) -> tuple[int, dict[str, object]]:
    base = loopback_base(base_url)
    request = Request(
        f"{base}/v1/goals/{url_part(goal_id)}",
        headers={"Authorization": f"Bearer {token}"},
        method="GET",
    )
    status, payload = send(request)
    return _finish(status, payload, GoalStatus)


def read_events(
    *,
    base_url: str,
    token: str,
    goal_id: str,
    after: str,
    send: Send = _default_send,
) -> tuple[int, dict[str, object]]:
    base = loopback_base(base_url)
    request = Request(
        f"{base}/v1/goals/{url_part(goal_id)}/events?after={url_part(after)}",
        headers={"Authorization": f"Bearer {token}"},
        method="GET",
    )
    status, payload = send(request)
    return _finish(status, payload, EventPage)


def cancel_goal(
    *,
    base_url: str,
    token: str,
    goal_id: str,
    expected_version: int,
    reason: str,
    send: Send = _default_send,
) -> tuple[int, dict[str, object]]:
    base = loopback_base(base_url)
    body = json.dumps({"expected_version": expected_version, "reason": reason}, separators=(",", ":")).encode()
    request = Request(
        f"{base}/v1/goals/{url_part(goal_id)}/cancel",
        data=body,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    status, payload = send(request)
    return _finish(status, payload, CancelResult)


def show_artifact(
    *,
    base_url: str,
    token: str,
    artifact_id: str,
    send: Send = _default_send,
) -> tuple[int, dict[str, object]]:
    base = loopback_base(base_url)
    request = Request(
        f"{base}/v1/artifacts/{url_part(artifact_id)}",
        headers={"Authorization": f"Bearer {token}"},
        method="GET",
    )
    status, payload = send(request)
    return _finish(status, payload, ArtifactBody)


def _finish(status: int, payload: bytes, model: type[BaseModel]) -> tuple[int, dict[str, object]]:
    try:
        loaded = json.loads(payload)
    except (ValueError, RecursionError):
        loaded = None
    if not isinstance(loaded, dict):  # Another program answers on this port.
        _fail("invalid_api_answer")
    if status >= 400:
        refusal = {
            name: loaded[name] for name, form in _REFUSAL.items() if re.fullmatch(form, json.dumps(loaded.get(name)))
        }
        if "code" not in refusal:
            _fail("invalid_api_answer")
        # The sentence for people follows on a terminal. Any other text is not repeated: it may contain the token.
        if loaded.get("message", 0) == explain(loaded["code"]):
            refusal["message"] = loaded["code"]
        typer.echo(json.dumps(refusal), err=True)
        raise typer.Exit(code=1)
    try:
        return status, model.model_validate(loaded).model_dump()
    except ValidationError:
        _fail("invalid_api_answer")


@goal_app.command("submit")
def submit_command(
    contract: Path = _CONTRACT,
    idempotency_key: str = _KEY,
    base_url: str = _SUBMIT_BASE,
    token: str | None = TOKEN,
    token_file: Path | None = TOKEN_FILE,
) -> None:
    """Submit a contract file. The response includes whether the call replayed."""
    _status, body = submit_contract(
        base_url=base_url,
        token=api_token(token, token_file),
        contract_path=contract,
        idempotency_key=idempotency_key,
    )
    typer.echo(json.dumps(body))


@goal_app.command("status")
def status_command(
    goal_id: str = _STATUS_GOAL,
    base_url: str = _STATUS_BASE,
    token: str | None = TOKEN,
    token_file: Path | None = TOKEN_FILE,
) -> None:
    """Print the scoped goal status."""
    _status, body = read_status(base_url=base_url, token=api_token(token, token_file), goal_id=goal_id)
    typer.echo(json.dumps(body))


@goal_app.command("events")
def events_command(
    goal_id: str = _EVENTS_GOAL,
    after: str = _AFTER,
    base_url: str = _EVENTS_BASE,
    token: str | None = TOKEN,
    token_file: Path | None = TOKEN_FILE,
) -> None:
    """Print events after a decimal sequence cursor."""
    _status, body = read_events(base_url=base_url, token=api_token(token, token_file), goal_id=goal_id, after=after)
    typer.echo(json.dumps(body))


@goal_app.command("cancel")
def cancel_command(
    goal_id: str = _CANCEL_GOAL,
    expected_version: int = _CANCEL_VERSION,
    reason: str = _CANCEL_REASON,
    base_url: str = _CANCEL_BASE,
    token: str | None = TOKEN,
    token_file: Path | None = TOKEN_FILE,
) -> None:
    """Cancel one scoped goal. A prepared effect stays unreconciled."""
    _status, body = cancel_goal(
        base_url=base_url,
        token=api_token(token, token_file),
        goal_id=goal_id,
        expected_version=expected_version,
        reason=reason,
    )
    typer.echo(json.dumps(body))


@artifact_app.command("show")
def artifact_show(
    artifact_id: str = typer.Argument(...),
    base_url: str = typer.Option(..., "--base-url"),
    token: str | None = TOKEN,
    token_file: Path | None = TOKEN_FILE,
) -> None:
    """Print one artifact hash and its check verdicts."""
    _status, body = show_artifact(base_url=base_url, token=api_token(token, token_file), artifact_id=artifact_id)
    typer.echo(json.dumps(body))
