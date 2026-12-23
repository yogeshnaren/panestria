"""The readiness of the database and its schema, without a server."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import typer

from panestria.api.health import (
    HealthService,
    SecretBearingOutputRejected,
    default_readiness_probe,
    secret_rejection_body,
)
from panestria.config import ProfileRejected, load_settings


def health_command() -> None:
    """Print bounded readiness of the database and its schema revision. Exit 0 when ready, 1 when not."""
    service: HealthService | None = None
    try:
        try:
            settings = load_settings()
        except ProfileRejected as exc:
            typer.echo(
                json.dumps({"code": exc.code, "message": exc.message, "retryable": False}),
                err=True,
            )
            raise typer.Exit(code=2) from None
        service = HealthService(settings, default_readiness_probe)
        deadline = datetime.now(timezone.utc) + timedelta(milliseconds=settings.readiness_budget_ms)
        try:
            body = service.readiness(deadline)
        except SecretBearingOutputRejected:
            typer.echo(secret_rejection_body(str(uuid4())).model_dump_json(), err=True)
            raise typer.Exit(code=1) from None
        typer.echo(body.model_dump_json())
        if body.status != "ready":
            raise typer.Exit(code=1)
    finally:
        if service is not None:
            service.shutdown()
