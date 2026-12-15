"""Readiness against a real disposable PostgreSQL (plan 1.14).

`/readyz` and `panestria health` use the default probe here: the database must
answer and its schema revision must be the head this package ships, the same
comparison `panestria db status` makes. Each case gets its own database on the
session container that `r1_database` starts.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from migration_harness import disposable_database, previous_head
from panestria.api.health import Readiness, default_readiness_probe
from panestria.api.main import create_app
from panestria.cli.main import app as cli_app
from panestria.config import Settings

# The widest budget settings allow, so a loaded CI host does not turn a slow connect into a false failure.
_BUDGET_MS = "2000"
_PASSWORD = "placeholder-not-a-secret"


@pytest.fixture(autouse=True)
def _environment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for key in list(os.environ):
        if key.startswith("PANESTRIA_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PANESTRIA_READINESS_BUDGET_MS", _BUDGET_MS)
    yield


def _readiness(monkeypatch: pytest.MonkeyPatch, dsn: str) -> tuple[int, Readiness, int, Readiness, str]:
    """`GET /readyz` on a health-only app, then `panestria health`, both against ``dsn``."""
    # The probe child reads the URL from the environment, as the servers and the CLI do.
    monkeypatch.setenv("PANESTRIA_DATABASE_URL", dsn)
    settings = Settings(database_url=dsn, readiness_budget_ms=int(_BUDGET_MS))
    with TestClient(create_app(settings, default_readiness_probe)) as client:
        response = client.get("/readyz")
    health = CliRunner().invoke(cli_app, ["health"])
    text = f"{response.text}{health.stdout}{health.stderr}"
    return (
        response.status_code,
        Readiness.model_validate_json(response.text),
        health.exit_code,
        Readiness.model_validate_json(health.stdout),
        text,
    )


def _checks(body: Readiness) -> dict[str, tuple[str, str]]:
    return {check.name: (check.status, check.reason) for check in body.checks}


def test_a_database_at_the_packaged_head_is_ready(r1_database: str, monkeypatch: pytest.MonkeyPatch) -> None:
    with disposable_database(r1_database, "head", label="ready_head") as db:
        status, body, exit_code, cli, text = _readiness(monkeypatch, db.dsn)
    assert (status, exit_code) == (200, 0)
    for observed in (body, cli):
        assert observed.status == "ready"
        assert _checks(observed) == {
            "database": ("ready", "ready"),
            "schema": ("ready", "ready"),
            "model": ("not_configured", "not_enabled"),
            "docker": ("not_configured", "not_enabled"),
            "executor": ("not_configured", "not_implemented"),
        }
    assert _PASSWORD not in text
    assert "postgresql://" not in text
    assert "panestria_ready_head" not in text


@pytest.mark.parametrize(
    ("revision", "reason"),
    [
        ("previous", "database_schema_behind_package"),
        (None, "database_schema_behind_package"),
        ("newer", "database_schema_newer_than_package"),
    ],
)
def test_a_database_not_at_the_packaged_head_is_not_ready(
    r1_database: str, monkeypatch: pytest.MonkeyPatch, revision: str | None, reason: str
) -> None:
    migrate_to = {"previous": previous_head(), "newer": "head", None: None}[revision]
    with disposable_database(r1_database, migrate_to, label="ready_behind") as db:
        if revision == "newer":
            with db.connect() as c:
                c.execute("UPDATE public.alembic_version SET version_num = '9999_from_a_newer_release'")
        status, body, exit_code, cli, text = _readiness(monkeypatch, db.dsn)
    assert (status, exit_code) == (503, 1)
    for observed in (body, cli):
        assert observed.status == "not_ready"
        assert _checks(observed)["database"] == ("ready", "ready")
        assert _checks(observed)["schema"] == ("unavailable", reason)
    assert _PASSWORD not in text
    assert "9999_from_a_newer_release" not in text
