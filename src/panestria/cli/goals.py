"""Goal CLI. Requests go to a loopback API and do not approve anything."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

import typer
from pydantic import BaseModel, ValidationError

from panestria.api.limits import MAX_BODY_BYTES
from panestria.api.views import ArtifactBody, CancelResult, EventPage, GoalStatus, GoalSubmission

goal_app = typer.Typer(no_args_is_help=True)
artifact_app = typer.Typer(no_args_is_help=True)
_LOOPBACK = frozenset({"127.0.0.1", "localhost"})
_CONTRACT = typer.Option(..., "--contract", exists=True, dir_okay=False)
_KEY = typer.Option(..., "--idempotency-key")
_SUBMIT_BASE = typer.Option(..., "--base-url")
_SUBMIT_TOKEN = typer.Option(..., "--token")
_STATUS_GOAL = typer.Argument(...)
_STATUS_BASE = typer.Option(..., "--base-url")
_STATUS_TOKEN = typer.Option(..., "--token")
_EVENTS_GOAL = typer.Argument(...)
_AFTER = typer.Option("0", "--after")
_EVENTS_BASE = typer.Option(..., "--base-url")
_EVENTS_TOKEN = typer.Option(..., "--token")
_CANCEL_GOAL = typer.Argument(...)
_CANCEL_VERSION = typer.Option(..., "--expected-version")
_CANCEL_REASON = typer.Option(..., "--reason")
_CANCEL_BASE = typer.Option(..., "--base-url")
_CANCEL_TOKEN = typer.Option(..., "--token")
Send = Callable[[Request], tuple[int, bytes]]


def loopback_base(base_url: str) -> str:
    parts = urlsplit(base_url)
    if parts.scheme != "http" or parts.hostname not in _LOOPBACK:
        raise typer.Exit(code=2)
    return base_url.rstrip("/")


def _default_send(request: Request) -> tuple[int, bytes]:
    try:
        with urlopen(request, timeout=5) as response:
            return int(response.status), response.read()
    except HTTPError as exc:
        return int(exc.code), exc.read()
    except (URLError, TimeoutError):
        payload = {
            "code": "api_unavailable",
            "correlation_id": str(uuid4()),
            "message": "api_unavailable",
            "retryable": True,
        }
        return 503, json.dumps(payload, separators=(",", ":")).encode()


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
        raise typer.Exit(code=1)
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
        f"{base}/v1/goals/{goal_id}",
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
        f"{base}/v1/goals/{goal_id}/events?after={after}",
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
        f"{base}/v1/goals/{goal_id}/cancel",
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
        f"{base}/v1/artifacts/{artifact_id}",
        headers={"Authorization": f"Bearer {token}"},
        method="GET",
    )
    status, payload = send(request)
    return _finish(status, payload, ArtifactBody)


def _finish(status: int, payload: bytes, model: type[BaseModel]) -> tuple[int, dict[str, object]]:
    loaded = json.loads(payload)
    if not isinstance(loaded, dict):
        raise typer.Exit(code=1)
    if status >= 400:
        typer.echo(json.dumps(loaded), err=True)
        raise typer.Exit(code=1)
    try:
        parsed = model.model_validate(loaded)
    except ValidationError:
        raise typer.Exit(code=1) from None
    dumped = parsed.model_dump()
    if not isinstance(dumped, dict):
        raise typer.Exit(code=1)
    return status, dumped


@goal_app.command("submit")
def submit_command(
    contract: Path = _CONTRACT,
    idempotency_key: str = _KEY,
    base_url: str = _SUBMIT_BASE,
    token: str = _SUBMIT_TOKEN,
) -> None:
    """Submit a contract file. The response includes whether the call replayed."""
    _status, body = submit_contract(
        base_url=base_url,
        token=token,
        contract_path=contract,
        idempotency_key=idempotency_key,
    )
    typer.echo(json.dumps(body))


@goal_app.command("status")
def status_command(
    goal_id: str = _STATUS_GOAL,
    base_url: str = _STATUS_BASE,
    token: str = _STATUS_TOKEN,
) -> None:
    """Print the scoped goal status."""
    _status, body = read_status(base_url=base_url, token=token, goal_id=goal_id)
    typer.echo(json.dumps(body))


@goal_app.command("events")
def events_command(
    goal_id: str = _EVENTS_GOAL,
    after: str = _AFTER,
    base_url: str = _EVENTS_BASE,
    token: str = _EVENTS_TOKEN,
) -> None:
    """Print events after a decimal sequence cursor."""
    _status, body = read_events(base_url=base_url, token=token, goal_id=goal_id, after=after)
    typer.echo(json.dumps(body))


@goal_app.command("cancel")
def cancel_command(
    goal_id: str = _CANCEL_GOAL,
    expected_version: int = _CANCEL_VERSION,
    reason: str = _CANCEL_REASON,
    base_url: str = _CANCEL_BASE,
    token: str = _CANCEL_TOKEN,
) -> None:
    """Cancel one scoped goal. A prepared effect stays unreconciled."""
    _status, body = cancel_goal(
        base_url=base_url,
        token=token,
        goal_id=goal_id,
        expected_version=expected_version,
        reason=reason,
    )
    typer.echo(json.dumps(body))


@artifact_app.command("show")
def artifact_show(
    artifact_id: str = typer.Argument(...),
    base_url: str = typer.Option(..., "--base-url"),
    token: str = typer.Option(..., "--token"),
) -> None:
    """Print one artifact hash and its check verdicts."""
    _status, body = show_artifact(base_url=base_url, token=token, artifact_id=artifact_id)
    typer.echo(json.dumps(body))
