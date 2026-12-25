"""AOS-001-TC01. Several unit tests map to this one scenario group.

Permanent checks cover installation, profile rejection, safe health output,
and the readiness deadline. They do not forbid later packages or routes.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import get_type_hints

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from typer.testing import CliRunner

from panestria import package_version
from panestria.api.health import (
    PROBE_SHUTDOWN_BUDGET_SECONDS,
    DependencyCheck,
    HealthService,
    Liveness,
    ProbeCheck,
    ProbeObservation,
    Readiness,
)
from panestria.api.main import create_app
from panestria.cli.main import app as cli_app
from panestria.config import PUBLIC_HEALTH_REASONS, ProfileRejected, Settings, ValidatedSettings, load_settings
from stack_support import free_port

ROOT = Path(__file__).resolve().parents[2]
FIXTURE_PATH = ROOT / "tests" / "fixtures" / "aos001_synthetic_dev.json"
FIXTURE = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
BASELINE = "4a7f6468fb4fa035e0ce70f2e3a4dec5ac88b917"
ENV_NAMES = (
    "PANESTRIA_SCHEMA_VERSION",
    "PANESTRIA_PROFILE",
    "PANESTRIA_BIND_HOST",
    "PANESTRIA_BIND_PORT",
    "PANESTRIA_READINESS_BUDGET_MS",
    "PANESTRIA_DATABASE_URL",
)
PROVIDER_KEYS = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "AZURE_OPENAI_API_KEY",
    "GEMINI_API_KEY",
)
HYPHEN_SENTINEL = "synthetic-dev-sentinel"
VALID_URLS = (
    "postgresql://panestria_synthetic:syntheticdevsentinel@127.0.0.1:5432/panestria_synthetic",
    "postgresql://panestria_synthetic:syntheticdevsentinel@127.0.0.1/panestria_synthetic",
    "postgresql://panestria_synthetic:syntheticdevsentinel@[::1]:5432/panestria_synthetic",
    "postgresql://panestria_synthetic:syntheticdevsentinel@[::1]/panestria_synthetic",
    "postgresql+psycopg://panestria_synthetic:syntheticdevsentinel@db/panestria_synthetic",
    "postgresql://panestria_synthetic:placeholder-not-a-secret@127.0.0.1:5432/panestria_synthetic",
)
INVALID_URLS = (
    "postgresql://user:syntheticsecret@[broken/db",
    "postgresql://user:syntheticsecret@127.0.0.1:banana/db",
    "postgresql://user:syntheticsecret@127.0.0.1:99999/db",
    "postgresql://user:syntheticsecret@127.0.0.1:0/db",
    "sqlite:///panestria.db",
    "postgresql://panestria_synthetic@127.0.0.1:5432/panestria_synthetic",
    "postgresql://panestria_synthetic:shortpw@127.0.0.1:5432/panestria_synthetic",
    "postgresql://panestria_synthetic:not_probed@127.0.0.1:5432/panestria_synthetic",
    "postgresql://panestria_synthetic:syntheticdevsentinel@127.0.0.1:5432/panestria_synthetic?sslmode=disable",
    "postgresql://panestria_synthetic:syntheticdevsentinel @127.0.0.1:5432/panestria_synthetic",
)


def _database_url(password: str) -> str:
    return f"postgresql://{FIXTURE['database_user']}:{password}@127.0.0.1:5432/{FIXTURE['database_name']}"


def _settings(**overrides: object) -> Settings:
    payload: dict[str, object] = {
        "schema_version": FIXTURE["schema_version"],
        "profile": FIXTURE["profile"],
        "bind_host": FIXTURE["bind_host"],
        "bind_port": FIXTURE["bind_port"],
        "readiness_budget_ms": FIXTURE["readiness_budget_ms"],
        "database_url": _database_url(str(FIXTURE["secret_sentinel"])),
    }
    payload.update(overrides)
    return Settings.model_validate(payload)


def _validated(**overrides: object) -> ValidatedSettings:
    return _settings(**overrides).validate_profile()


def _unavailable(reason: str) -> Callable[[datetime], ProbeObservation]:
    def probe(deadline: datetime) -> ProbeObservation:
        del deadline
        return ProbeObservation(checks=[ProbeCheck(name="database", status="unavailable", reason=reason)])

    return probe


_READY = ("ready", "ready")
_NOT_ENABLED = {"status": "not_configured", "reason": "not_enabled"}
_EXECUTOR = {"name": "executor", "status": "not_configured", "reason": "not_implemented"}


def _observed(**states: tuple[str, str]) -> Callable[[datetime], ProbeObservation]:
    """A probe that reports one (status, reason) per named dependency, in the given order."""

    def probe(deadline: datetime) -> ProbeObservation:
        del deadline
        checks = [{"name": name, "status": status, "reason": reason} for name, (status, reason) in states.items()]
        return ProbeObservation.model_validate({"checks": checks})

    return probe


def _checks(body: Readiness) -> dict[str, tuple[str, str]]:
    return {check.name: (check.status, check.reason) for check in body.checks}


def _future(seconds: float = 1.0) -> datetime:
    return datetime.now(timezone.utc) + timedelta(seconds=seconds)


def _child_pids() -> list[int]:
    proc = subprocess.Popen(
        ["ps", "-o", "pid=", "--ppid", str(os.getpid())],
        stdout=subprocess.PIPE,
        text=True,
    )
    output, _error = proc.communicate()
    return [int(part) for part in output.split() if part.strip() and int(part) != proc.pid]


@contextmanager
def _service(probe: Callable[[datetime], ProbeObservation], **overrides: object) -> Iterator[HealthService]:
    service = HealthService(_validated(**overrides), probe)
    try:
        yield service
    finally:
        service.shutdown()


@pytest.fixture(autouse=True)
def _case_metadata(
    request: pytest.FixtureRequest,
    record_property: Callable[[str, object], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if request.node.name == "test_fresh_host_loopback":
        return
    for key in list(os.environ):
        if (key.startswith("PANESTRIA_") and key != "PANESTRIA_HOME") or key in PROVIDER_KEYS:
            monkeypatch.delenv(key, raising=False)
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    dirty = subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT, text=True).strip()
    record_property("gate_case_id", "AOS-001-TC01")
    record_property("candidate_commit", commit)
    record_property("fixture_digest", hashlib.sha256(FIXTURE_PATH.read_bytes()).hexdigest())
    record_property("lane", "unit")
    record_property("execution_mode", "HERMETIC")
    record_property("worktree_state", "dirty" if dirty else "clean")


@pytest.mark.unit
def test_package_install_and_preserved_license() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["name"] == "panestria"
    assert project["license"] == "MIT"
    assert project["requires-python"] == ">=3.12"
    assert project["scripts"]["panestria"] == "panestria.cli.main:app"
    import panestria

    assert Path(panestria.__file__).resolve() == (ROOT / "src" / "panestria" / "__init__.py").resolve()
    assert package_version() == importlib.metadata.version("panestria")
    license_now = (ROOT / "LICENSE").read_bytes()
    license_baseline = subprocess.check_output(["git", "show", f"{BASELINE}:LICENSE"], cwd=ROOT)
    assert license_now == license_baseline
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    for name in ENV_NAMES:
        assert name in example
    assert "sk-" not in example
    assert "127.0.0.1:55432" in example


@pytest.mark.unit
def test_local_environment_files_are_ignored() -> None:
    def ignored(path: str) -> bool:
        completed = subprocess.run(["git", "check-ignore", "-q", path], cwd=ROOT, check=False)
        return completed.returncode == 0

    assert ignored(".env")
    assert ignored(".env.local")
    assert ignored("dist/panestria.whl")
    assert ignored("build/lib/panestria.py")
    assert not ignored(".env.example")
    assert not ignored("uv.lock")
    assert not ignored("tests/fixtures/aos001_synthetic_dev.json")
    assert not ignored("evidence/AOS-001.xml")


@pytest.mark.unit
@pytest.mark.parametrize("host", FIXTURE["loopback_hosts"])
def test_loopback_bind_accepted(host: str) -> None:
    assert _validated(bind_host=host).bind_host == host


@pytest.mark.unit
@pytest.mark.parametrize("host", FIXTURE["invalid_bind_hosts"])
def test_invalid_bind_rejected(host: str) -> None:
    sentinel = str(FIXTURE["secret_sentinel"])
    with pytest.raises(ProfileRejected) as rejected:
        _validated(bind_host=host)
    assert rejected.value.code == "invalid_bind"
    assert sentinel not in rejected.value.message
    if host:
        assert str(host) not in rejected.value.message


@pytest.mark.unit
def test_direct_non_loopback_settings_are_unrepresentable() -> None:
    sentinel = str(FIXTURE["secret_sentinel"])
    with pytest.raises(ValidationError) as rejected:
        ValidatedSettings(
            schema_version=1,
            profile="SYNTHETIC_DEV",
            bind_host="0.0.0.0",
            bind_port=8765,
            readiness_budget_ms=500,
            database_url=SecretStr(_database_url(sentinel)),
        )
    assert sentinel not in str(rejected.value)


@pytest.mark.unit
@pytest.mark.parametrize("profile", FIXTURE["rejected_profiles"])
def test_disabled_profiles_rejected(profile: str) -> None:
    with pytest.raises(ProfileRejected) as rejected:
        _validated(profile=profile)
    assert rejected.value.code == "invalid_profile"


@pytest.mark.unit
@pytest.mark.parametrize("port", FIXTURE["invalid_ports"])
def test_invalid_bind_port_rejected(port: int) -> None:
    with pytest.raises(ProfileRejected) as rejected:
        _validated(bind_port=port)
    assert rejected.value.code == "invalid_bind"


@pytest.mark.unit
def test_schema_bool_and_budget_rejected() -> None:
    with pytest.raises(ProfileRejected) as bad_version:
        _validated(schema_version=2)
    assert bad_version.value.code == "invalid_schema_version"
    with pytest.raises(ValidationError):
        _settings(schema_version=True)
    with pytest.raises(ValidationError):
        _settings(bind_port=True)
    with pytest.raises(ValidationError):
        _settings(readiness_budget_ms=1.5)
    with pytest.raises(ProfileRejected) as short_budget:
        _validated(readiness_budget_ms=10)
    assert short_budget.value.code == "invalid_settings"


@pytest.mark.unit
@pytest.mark.parametrize("url", VALID_URLS)
def test_documented_database_urls_accepted(url: str) -> None:
    validated = _validated(database_url=url)
    assert validated.database_url.get_secret_value() == url
    assert url not in validated.model_dump_json()


@pytest.mark.unit
@pytest.mark.parametrize("url", INVALID_URLS)
def test_malformed_database_urls_rejected(url: str) -> None:
    with pytest.raises(ProfileRejected) as rejected:
        _validated(database_url=url)
    assert rejected.value.code == "invalid_database_url"
    assert url not in rejected.value.message
    assert "syntheticsecret" not in rejected.value.message
    assert "syntheticdevsentinel" not in rejected.value.message
    assert "Traceback" not in rejected.value.message


@pytest.mark.unit
def test_unknown_environment_names_are_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    sentinel = str(FIXTURE["secret_sentinel"])
    monkeypatch.setenv("PANESTRIA_SCHEMA_VERSION", "1")
    monkeypatch.setenv("PANESTRIA_PROFILE", "SYNTHETIC_DEV")
    monkeypatch.setenv("PANESTRIA_BIND_HOST", "127.0.0.1")
    monkeypatch.setenv("PANESTRIA_BIND_PORT", "8765")
    monkeypatch.setenv("PANESTRIA_READINESS_BUDGET_MS", "500")
    monkeypatch.setenv("PANESTRIA_DATABASE_URL", _database_url(sentinel))
    monkeypatch.setenv("PANESTRIA_API_TOKEN", sentinel)
    with pytest.raises(ProfileRejected) as extra:
        load_settings()
    assert extra.value.code == "invalid_settings"
    assert sentinel not in extra.value.message


@pytest.mark.unit
def test_healthz_does_not_probe(tmp_path: Path) -> None:
    marker = tmp_path / "probed"
    version = package_version()

    def explode(deadline: datetime) -> ProbeObservation:
        marker.write_text("called")
        raise AssertionError(f"liveness must not probe {deadline}")

    application = create_app(_validated(), explode)
    with TestClient(application) as client:
        live = client.get("/healthz")
        assert client.get("/openapi.json").status_code == 404  # Published offline, never served.
    assert not marker.exists()
    assert live.status_code == 200
    assert live.json() == {
        "schema_version": 1,
        "status": "live",
        "version": version,
        "profile": "SYNTHETIC_DEV",
    }
    assert live.json()["version"] == version
    assert "access-control-allow-origin" not in {key.lower() for key in live.headers}
    document = application.openapi()
    assert "/healthz" in document["paths"]
    assert "/readyz" in document["paths"]
    encoded = json.dumps(document)
    assert "Liveness" in encoded or "live" in encoded
    assert str(FIXTURE["secret_sentinel"]) not in encoded
    assert "database_url" not in encoded
    hints = get_type_hints(Liveness)
    assert set(hints) >= {"schema_version", "status", "version", "profile"}
    readiness_fields = set(get_type_hints(Readiness))
    assert readiness_fields >= {"schema_version", "status", "checks"}
    assert set(get_type_hints(DependencyCheck)) >= {"name", "status", "reason"}


@pytest.mark.unit
def test_unavailable_database_is_not_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    sentinel = str(FIXTURE["secret_sentinel"])
    provider = str(FIXTURE["provider_sentinel"])
    monkeypatch.setenv("OPENAI_API_KEY", provider)
    monkeypatch.setenv("ANTHROPIC_API_KEY", provider)
    validated = _validated()
    with TestClient(create_app(validated, _unavailable("database_unavailable"))) as client:
        ready = client.get("/readyz")
    assert ready.status_code == 503
    assert ready.json() == {
        "schema_version": 1,
        "status": "not_ready",
        "checks": [
            {"name": "database", "status": "unavailable", "reason": "database_unavailable"},
            # A probe that cannot read the database has not read its schema revision.
            {"name": "schema", "status": "unavailable", "reason": "not_probed"},
            {"name": "model", **_NOT_ENABLED},
            {"name": "docker", **_NOT_ENABLED},
            _EXECUTOR,
        ],
    }
    assert sentinel not in ready.text
    assert provider not in ready.text
    assert "postgresql://" not in ready.text


@pytest.mark.unit
def test_healthy_dependencies_are_ready_with_200() -> None:
    with TestClient(create_app(_validated(), _observed(database=_READY, schema=_READY))) as client:
        ready = client.get("/readyz")
    assert ready.status_code == 200
    assert ready.json() == {
        "schema_version": 1,
        "status": "ready",
        "checks": [
            {"name": "database", "status": "ready", "reason": "ready"},
            {"name": "schema", "status": "ready", "reason": "ready"},
            # This server mounts neither Ask nor Build, so neither blocks readiness.
            {"name": "model", **_NOT_ENABLED},
            {"name": "docker", **_NOT_ENABLED},
            # The worker heartbeat arrives with plan 2.3; until then it never blocks readiness.
            _EXECUTOR,
        ],
    }
    assert str(FIXTURE["secret_sentinel"]) not in ready.text


@pytest.mark.unit
@pytest.mark.parametrize(
    "reason", ["database_schema_behind_package", "database_schema_newer_than_package", "not_probed"]
)
def test_a_schema_not_at_the_packaged_head_is_not_ready(reason: str) -> None:
    probe = _observed(database=_READY, schema=("unavailable", reason))
    with TestClient(create_app(_validated(), probe)) as client:
        ready = client.get("/readyz")
    assert ready.status_code == 503
    body = Readiness.model_validate(ready.json())
    assert body.status == "not_ready"
    assert _checks(body)["database"] == ("ready", "ready")
    assert _checks(body)["schema"] == ("unavailable", reason)


@pytest.mark.unit
def test_a_missing_schema_observation_is_never_ready() -> None:
    with _service(_observed(database=_READY)) as service:
        body = service.readiness(_future())
    assert body.status == "not_ready"
    assert _checks(body)["schema"] == ("unavailable", "not_probed")


@pytest.mark.unit
def test_an_unused_dependency_does_not_block_readiness() -> None:
    # The probe claims Ask's model and Build's Docker are down, but this server
    # uses neither: they are reported as not enabled and ignored.
    probe = _observed(
        database=_READY,
        schema=_READY,
        model=("unavailable", "model_unavailable"),
        docker=("unavailable", "docker_unavailable"),
    )
    with _service(probe) as service:
        body = service.readiness(_future())
        assert service.configured_dependencies == ("database", "schema")
    assert body.status == "ready"
    assert _checks(body)["model"] == ("not_configured", "not_enabled")
    assert _checks(body)["docker"] == ("not_configured", "not_enabled")


@pytest.mark.unit
@pytest.mark.parametrize(
    ("model", "docker", "status"),
    [
        (_READY, _READY, "ready"),
        (("unavailable", "model_unavailable"), _READY, "not_ready"),
        (_READY, ("unavailable", "docker_unavailable"), "not_ready"),
        (_READY, ("unavailable", "deadline_exceeded"), "not_ready"),
        (_READY, ("degraded", "capacity_unknown"), "degraded"),
    ],
)
def test_a_dependency_the_server_uses_must_be_ready(
    model: tuple[str, str], docker: tuple[str, str], status: str
) -> None:
    probe = _observed(database=_READY, schema=_READY, model=model, docker=docker)
    with _service(probe) as service:
        service.require(model_socket=Path("/nonexistent/panestria-health/model.sock"))
        service.require(docker=True)
        assert service.configured_dependencies == ("database", "schema", "model", "docker")
        body = service.readiness(_future())
    assert body.status == status
    assert _checks(body)["model"] == model
    assert _checks(body)["docker"] == docker
    assert "/nonexistent" not in body.model_dump_json()


@pytest.mark.unit
def test_a_used_dependency_the_probe_did_not_report_is_not_ready() -> None:
    claims_unused = _observed(database=_READY, schema=_READY, docker=("not_configured", "not_enabled"))
    with _service(claims_unused) as service:
        service.require(model_socket=Path("/nonexistent/panestria-health/model.sock"), docker=True)
        body = service.readiness(_future())
    assert body.status == "not_ready"
    assert _checks(body)["model"] == ("unavailable", "not_probed")
    assert _checks(body)["docker"] == ("unavailable", "probe_failed")


@pytest.mark.unit
def test_one_model_socket_per_server() -> None:
    with _service(_observed(database=_READY, schema=_READY)) as service:
        service.require(model_socket=Path("/nonexistent/a/model.sock"))
        service.require(model_socket=Path("/nonexistent/a/model.sock"))
        with pytest.raises(ValueError, match="readiness_model_socket_conflict"):
            service.require(model_socket=Path("/nonexistent/b/model.sock"))
        assert service.configured_dependencies == ("database", "schema", "model")


@pytest.mark.unit
def test_degraded_database_stays_unready_executor() -> None:
    with _service(_observed(database=("degraded", "capacity_unknown"), schema=_READY)) as service:
        body = service.readiness(_future())
    assert body.status == "degraded"
    assert body.checks[0].status == "degraded"
    assert body.checks[-1].name == "executor"
    assert body.checks[-1].status == "not_configured"
    assert body.checks[-1].reason == "not_implemented"


@pytest.mark.unit
@pytest.mark.parametrize("executor", [_READY, ("unavailable", "probe_failed")])
def test_executor_claim_is_ignored(executor: tuple[str, str]) -> None:
    # Neither a ready nor an unavailable executor claim counts before the worker exists.
    with _service(_observed(database=_READY, schema=_READY, executor=executor)) as service:
        body = service.readiness(_future())
    assert body.status == "ready"
    assert body.checks[0].status == "ready"
    assert _checks(body)["executor"] == ("not_configured", "not_implemented")


@pytest.mark.unit
def test_duplicate_database_check_is_probe_failed() -> None:
    def duplicate(deadline: datetime) -> ProbeObservation:
        del deadline
        return ProbeObservation(
            checks=[
                ProbeCheck(name="database", status="ready", reason="ready"),
                ProbeCheck(name="database", status="unavailable", reason="database_unavailable"),
            ]
        )

    with _service(duplicate) as service:
        body = service.readiness(_future())
    assert body.checks[0].reason == "probe_failed"

    def duplicate_schema(deadline: datetime) -> ProbeObservation:
        ready = _observed(database=_READY, schema=_READY)(deadline).checks
        second = ProbeCheck.model_validate({**ready[1].model_dump(), "status": "unavailable"})
        return ProbeObservation(checks=[*ready, second])

    with _service(duplicate_schema) as service:
        body = service.readiness(_future())
    assert body.status == "not_ready"
    assert body.checks[0].reason == "probe_failed"


@pytest.mark.unit
def test_expired_deadline_does_not_invoke_probe(tmp_path: Path) -> None:
    marker = tmp_path / "called"

    def probe(deadline: datetime) -> ProbeObservation:
        marker.write_text(deadline.isoformat())
        return _unavailable("database_unavailable")(deadline)

    with _service(probe) as service:
        body = service.readiness(datetime.now(timezone.utc) - timedelta(seconds=5))
        with pytest.raises(ProfileRejected) as naive:
            service.readiness(datetime.now())
        service.require(docker=True)
        used = service.readiness(datetime.now(timezone.utc) - timedelta(seconds=5))
    assert not marker.exists()
    assert body.checks[0].reason == "deadline_exceeded"
    assert naive.value.code == "invalid_deadline"
    # Every dependency the server uses reports the bound; unused ones stay not enabled.
    assert used.status == "not_ready"
    assert _checks(used) == {
        "database": ("unavailable", "deadline_exceeded"),
        "schema": ("unavailable", "deadline_exceeded"),
        "model": ("not_configured", "not_enabled"),
        "docker": ("unavailable", "deadline_exceeded"),
        "executor": ("not_configured", "not_implemented"),
    }


@pytest.mark.unit
def test_repeated_timeouts_keep_workers_bounded(tmp_path: Path) -> None:
    finished = tmp_path / "finished"

    def block(deadline: datetime) -> ProbeObservation:
        del deadline
        time.sleep(30)
        finished.write_text("late")
        return _unavailable("database_unavailable")(datetime.now(timezone.utc))

    threads_before = threading.active_count()
    with _service(block, readiness_budget_ms=50) as service:
        for _ in range(12):
            started = time.monotonic()
            body = service.readiness(datetime.now(timezone.utc) + timedelta(milliseconds=10))
            elapsed = time.monotonic() - started
            assert body.checks[0].reason == "deadline_exceeded"
            assert elapsed < 0.05 + PROBE_SHUTDOWN_BUDGET_SECONDS
            assert _child_pids() == []
        assert threading.active_count() == threads_before
        started = time.monotonic()
        service.shutdown()
        assert time.monotonic() - started <= PROBE_SHUTDOWN_BUDGET_SECONDS
    assert not finished.exists()
    assert threading.active_count() == threads_before


def _alive(pid: int) -> bool:
    """False once the process is gone, a zombie awaiting its reaper (Z) or just being removed after that (X)."""
    try:
        return Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0] not in {"Z", "X"}
    except (FileNotFoundError, ProcessLookupError):
        return False


def _gone(pid: int, within: float = 5.0) -> bool:
    deadline = time.monotonic() + within
    while _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.02)
    return not _alive(pid)


@pytest.mark.unit
def test_a_killed_probe_takes_the_commands_it_started_with_it(tmp_path: Path) -> None:
    # The Docker check runs a command. A probe killed at its deadline while that
    # command hangs must not leave it running, or every poll would leave one more.
    started = tmp_path / "command.pid"

    def hang(deadline: datetime) -> ProbeObservation:
        del deadline
        command = subprocess.Popen(["sleep", "60"])
        started.write_text(str(command.pid))
        time.sleep(30)
        return _unavailable("database_unavailable")(datetime.now(timezone.utc))

    with _service(hang) as service:
        body = service.readiness(_future(1.0))
        assert body.checks[0].reason == "deadline_exceeded"
        command = int(started.read_text())
        try:
            assert _gone(command)
        finally:
            if _alive(command):
                os.kill(command, 9)


@pytest.mark.unit
def test_a_hung_docker_command_does_not_outlive_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    from panestria.api.health import default_readiness_probe

    monkeypatch.delenv("PANESTRIA_DATABASE_URL", raising=False)
    with tempfile.TemporaryDirectory() as raw:
        directory = Path(raw)
        script = directory / "docker"
        # A daemon that accepts the request and never answers.
        script.write_text(f'#!/bin/sh\necho $$ > "{directory}/pid"\nexec sleep 60\n', encoding="utf-8")
        script.chmod(0o700)
        monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")
        with _service(default_readiness_probe) as service:
            service.require(docker=True)
            body = service.readiness(_future(1.0))
            command = int((directory / "pid").read_text())
            try:
                assert _gone(command)
            finally:
                if _alive(command):
                    os.kill(command, 9)
    assert body.status == "not_ready"
    assert _checks(body)["docker"] == ("unavailable", "deadline_exceeded")


@pytest.mark.unit
def test_second_poll_does_not_queue_another_probe(tmp_path: Path) -> None:
    marker = tmp_path / "entered"

    def block(deadline: datetime) -> ProbeObservation:
        del deadline
        marker.write_text("entered")
        time.sleep(30)
        return _unavailable("database_unavailable")(datetime.now(timezone.utc))

    first: dict[str, object] = {}

    def run(service: HealthService) -> None:
        first["body"] = service.readiness(_future(5))

    with _service(block) as service:
        worker = threading.Thread(target=run, args=(service,))
        worker.start()
        for _ in range(50):
            if marker.exists():
                break
            time.sleep(0.02)
        assert marker.exists()
        started = time.monotonic()
        busy = service.readiness(_future(1))
        assert time.monotonic() - started < 0.5
        assert busy.checks[0].reason == "probe_busy"
        assert len(_child_pids()) == 1
        shutdown_started = time.monotonic()
        service.shutdown()
        assert time.monotonic() - shutdown_started <= PROBE_SHUTDOWN_BUDGET_SECONDS
        worker.join(PROBE_SHUTDOWN_BUDGET_SECONDS + 0.5)
        assert not worker.is_alive()
    assert isinstance(first["body"], Readiness)


@pytest.mark.unit
def test_interpreter_exits_after_stuck_probe() -> None:
    script = """
import time
from datetime import datetime, timedelta, timezone
from panestria.api.health import HealthService, ProbeCheck, ProbeObservation
from panestria.config import Settings

def block(deadline):
    time.sleep(300)
    return ProbeObservation(checks=[ProbeCheck(name="database", status="ready", reason="ready")])

settings = Settings(
    database_url="postgresql://panestria_synthetic:placeholder-not-a-secret@127.0.0.1:5432/panestria_synthetic"
).validate_profile()
service = HealthService(settings, block)
body = service.readiness(datetime.now(timezone.utc) + timedelta(milliseconds=30))
assert body.checks[0].reason == "deadline_exceeded"
"""
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        check=False,
        timeout=PROBE_SHUTDOWN_BUDGET_SECONDS + 2,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr


@pytest.mark.unit
def test_encoded_and_arbitrary_probe_text_are_not_emitted() -> None:
    encoded = "postgresql://user:%73yntheticsecret@127.0.0.1:5432/db"
    validated = _validated(database_url=encoded)
    assert "%73yntheticsecret" in validated.secret_material()
    assert "syntheticsecret" in validated.secret_material()

    def leak(deadline: datetime) -> ProbeObservation:
        del deadline
        return ProbeObservation(checks=[ProbeCheck(name="database", status="unavailable", reason="syntheticsecret")])

    with _service(leak, database_url=encoded) as service:
        body = service.readiness(_future())
    text = body.model_dump_json()
    assert "syntheticsecret" not in text
    assert "%73yntheticsecret" not in text
    assert body.checks[0].reason == "probe_failed"

    def hyphen(deadline: datetime) -> ProbeObservation:
        del deadline
        return ProbeObservation(checks=[ProbeCheck(name="database", status="unavailable", reason=HYPHEN_SENTINEL)])

    with _service(hyphen) as service:
        hidden = service.readiness(_future())
    assert HYPHEN_SENTINEL not in hidden.model_dump_json()
    assert hidden.checks[0].reason == "probe_failed"

    def blows(deadline: datetime) -> ProbeObservation:
        del deadline
        raise RuntimeError(f"postgresql://user:{HYPHEN_SENTINEL}@127.0.0.1/db")

    with _service(blows) as service:
        failed = service.readiness(_future())
    assert failed.checks[0].reason == "probe_failed"
    assert HYPHEN_SENTINEL not in failed.model_dump_json()
    assert "postgresql://" not in failed.model_dump_json()
    assert set(PUBLIC_HEALTH_REASONS) >= {check.reason for check in failed.checks}


@pytest.mark.unit
def test_cli_reports_safe_configuration_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    sentinel = str(FIXTURE["secret_sentinel"])
    version = package_version()
    runner = CliRunner()
    monkeypatch.setenv("PANESTRIA_SCHEMA_VERSION", "1")
    monkeypatch.setenv("PANESTRIA_PROFILE", "SYNTHETIC_DEV")
    monkeypatch.setenv("PANESTRIA_BIND_HOST", "127.0.0.1")
    monkeypatch.setenv("PANESTRIA_BIND_PORT", "8765")
    monkeypatch.setenv("PANESTRIA_READINESS_BUDGET_MS", "200")
    monkeypatch.setenv("PANESTRIA_DATABASE_URL", _database_url(sentinel))
    monkeypatch.setenv("OPENAI_API_KEY", str(FIXTURE["provider_sentinel"]))

    health = runner.invoke(cli_app, ["health"])
    combined = f"{health.stdout}{health.stderr}"
    assert health.exit_code == 1
    assert sentinel not in combined
    assert "placeholder-not-a-secret" not in combined
    assert "postgresql://" not in combined
    assert json.loads(health.stdout)["checks"][0]["reason"] == "database_unavailable"

    version_result = runner.invoke(cli_app, ["version"])
    assert version_result.exit_code == 0
    assert version_result.stdout.strip() == version
    flagged = runner.invoke(cli_app, ["--version"])
    assert flagged.exit_code == 0
    assert flagged.stdout.strip() == version
    help_result = runner.invoke(cli_app, ["--help"])
    assert help_result.exit_code == 0
    assert "health" in help_result.stdout
    assert "version" in help_result.stdout

    monkeypatch.setenv("PANESTRIA_BIND_HOST", "0.0.0.0")
    invalid_bind = runner.invoke(cli_app, ["health"])
    bind_text = f"{invalid_bind.stdout}{invalid_bind.stderr}"
    assert invalid_bind.exit_code == 2
    assert '"code": "invalid_bind"' in bind_text
    assert sentinel not in bind_text
    assert "Traceback" not in bind_text

    for url in (
        "postgresql://user:syntheticsecret@[broken/db",
        "postgresql://user:syntheticsecret@127.0.0.1:banana/db",
        "postgresql://user:syntheticsecret@127.0.0.1:99999/db",
    ):
        monkeypatch.setenv("PANESTRIA_BIND_HOST", "127.0.0.1")
        monkeypatch.setenv("PANESTRIA_DATABASE_URL", url)
        rejected = runner.invoke(cli_app, ["health"])
        text = f"{rejected.stdout}{rejected.stderr}"
        assert rejected.exit_code == 2
        assert '"code": "invalid_database_url"' in text
        assert "syntheticsecret" not in text
        assert "Traceback" not in text
        assert "ValueError" not in text


def _fake_docker(directory: Path, exit_code: int) -> None:
    """A ``docker`` on PATH that records its arguments, prints host details and exits ``exit_code``."""
    script = directory / "docker"
    script.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$@" > "{directory}/argv"\n'
        f'echo "{directory}/private-host-detail"\n'
        f'echo "{directory}/private-host-error" >&2\n'
        f"exit {exit_code}\n",
        encoding="utf-8",
    )
    script.chmod(0o700)


@pytest.mark.unit
def test_default_probe_checks_only_what_the_server_uses(monkeypatch: pytest.MonkeyPatch) -> None:
    from panestria.api.health import DependencyProbe, ReadinessDependencies

    monkeypatch.delenv("PANESTRIA_DATABASE_URL", raising=False)
    with tempfile.TemporaryDirectory() as raw:
        directory = Path(raw)
        _fake_docker(directory, 0)
        monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")
        socket_path = directory / "model.sock"
        unused = DependencyProbe()(_future())
        # No database URL: nothing to open, and no schema revision to read.
        assert {check.name: (check.status, check.reason) for check in unused.checks} == {
            "database": ("unavailable", "not_probed"),
            "schema": ("unavailable", "not_probed"),
        }
        assert not (directory / "argv").exists()

        used = DependencyProbe(ReadinessDependencies(model_socket=socket_path, docker=True))
        absent = used(_future())
        assert {check.name: (check.status, check.reason) for check in absent.checks}["model"] == (
            "unavailable",
            "model_unavailable",
        )
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(socket_path))
            listener.listen(1)
            present = used(_future())
        observed = {check.name: (check.status, check.reason) for check in present.checks}
        assert observed["model"] == _READY
        assert observed["docker"] == _READY
        assert (directory / "argv").read_text(encoding="utf-8").split() == [
            "version",
            "--format",
            "{{.Server.Version}}",
        ]
        _fake_docker(directory, 1)
        refused = {check.name: (check.status, check.reason) for check in used(_future()).checks}
        assert refused["docker"] == ("unavailable", "docker_unavailable")
        monkeypatch.setenv("PATH", str(directory / "empty"))
        missing = {check.name: (check.status, check.reason) for check in used(_future()).checks}
        assert missing["docker"] == ("unavailable", "docker_unavailable")
        expired = used(datetime.now(timezone.utc) - timedelta(seconds=1))
        for text in (present, absent, expired):
            assert raw not in text.model_dump_json()
        assert {check.reason for check in expired.checks} <= {"deadline_exceeded", "not_probed"}
        assert {check.name for check in expired.checks} == {"database", "schema", "model", "docker"}


@pytest.mark.unit
def test_a_feature_names_its_dependency_and_the_default_probe_follows(monkeypatch: pytest.MonkeyPatch) -> None:
    from panestria.api.health import default_readiness_probe

    monkeypatch.delenv("PANESTRIA_DATABASE_URL", raising=False)
    with tempfile.TemporaryDirectory() as raw:
        directory = Path(raw)
        _fake_docker(directory, 0)
        monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")
        unrelated = set(_child_pids())
        with _service(default_readiness_probe) as service:
            first = set(_child_pids()) - unrelated
            before = service.readiness(_future(2))
            assert not (directory / "argv").exists()
            service.require(docker=True)
            # The old child is reaped and exactly one new one replaces it, before any poll.
            restarted = set(_child_pids()) - unrelated
            after = service.readiness(_future(2))
            assert set(_child_pids()) - unrelated == restarted
            service.require(docker=True)
            assert set(_child_pids()) - unrelated == restarted  # Nothing new to check: no restart.
        assert len(first) == len(restarted) == 1
        assert first != restarted
    assert _checks(before)["docker"] == ("not_configured", "not_enabled")
    # The restarted probe child now runs Docker's check; the database URL is still missing.
    assert _checks(after)["docker"] == _READY
    assert _checks(after)["database"] == ("unavailable", "not_probed")
    assert after.status == "not_ready"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("schema", "exit_code", "status"),
    [
        (_READY, 0, "ready"),
        (("unavailable", "database_schema_behind_package"), 1, "not_ready"),
        (("unavailable", "database_schema_newer_than_package"), 1, "not_ready"),
    ],
)
def test_cli_health_exits_zero_only_when_ready(
    monkeypatch: pytest.MonkeyPatch, schema: tuple[str, str], exit_code: int, status: str
) -> None:
    sentinel = str(FIXTURE["secret_sentinel"])
    monkeypatch.setenv("PANESTRIA_DATABASE_URL", _database_url(sentinel))
    monkeypatch.setattr("panestria.cli.health.default_readiness_probe", _observed(database=_READY, schema=schema))
    health = CliRunner().invoke(cli_app, ["health"])
    assert health.exit_code == exit_code, health.stdout
    body = Readiness.model_validate_json(health.stdout)
    assert body.status == status
    assert _checks(body)["schema"] == schema
    assert sentinel not in f"{health.stdout}{health.stderr}"


_PROVIDER_KEYS = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY")
_SMOKE_PORT = free_port()


def _tcp_address(raw: str) -> tuple[str, int]:
    address, port_hex = raw.split(":")
    octets = bytes.fromhex(address)
    return ".".join(str(octet) for octet in octets[::-1]), int(port_hex, 16)


def owned_sockets(table: str, fd_targets: list[str]) -> tuple[list[tuple[str, int]], list[str]]:
    """Listen endpoints and non-loopback peers for sockets this process holds."""
    inodes = {
        target.removeprefix("socket:[").removesuffix("]")
        for target in fd_targets
        if target.startswith("socket:[") and target.endswith("]")
    }
    listens: list[tuple[str, int]] = []
    egress: list[str] = []
    for line in table.splitlines()[1:]:
        fields = line.split()
        if len(fields) < 10 or fields[9] not in inodes:
            continue
        local_host, local_port = _tcp_address(fields[1])
        remote_host, _remote_port = _tcp_address(fields[2])
        if fields[3] == "0A":
            listens.append((local_host, local_port))
        elif fields[3] == "01" and remote_host != "127.0.0.1":
            egress.append(remote_host)
    return listens, egress


def fresh_host_attested(report: object, boot_id: str) -> bool:
    """Identity only. Listener, startup, and RSS fields in the file are ignored."""
    if not isinstance(report, dict):
        return False
    return report.get("boot_id") == boot_id and report.get("venv_created_this_boot") is True


def smoke_denial(
    listens: list[tuple[str, int]],
    egress: list[str],
    rss_kb: str,
    startup_seconds: float,
) -> str | None:
    if listens == [] or any(host != "127.0.0.1" for host, _port in listens):
        return "fresh_host_listener_not_loopback"
    if egress:
        return "fresh_host_egress"
    if not rss_kb.isdigit() or int(rss_kb) <= 0:
        return "fresh_host_rss_missing"
    if startup_seconds <= 0:
        return "fresh_host_startup_missing"
    return None


def test_owned_listen_ignores_other_processes_and_rejects_egress() -> None:
    table = (
        "  sl local_address rem_address st tx_queue:rx_queue tr:tm retrnsmt uid timeout inode\n"
        "   0: 0100007F:2235 00000000:0000 0A 00000000:00000000 00:00000000 00000000 0 0 111\n"
        "   1: 00000000:0016 00000000:0000 0A 00000000:00000000 00:00000000 00000000 0 0 222\n"
        "   2: 0100007F:2236 04030201:01BB 01 00000000:00000000 00:00000000 00000000 0 0 333\n"
    )
    listens, egress = owned_sockets(table, ["socket:[111]", "socket:[333]", "pipe:[9]"])
    assert listens == [("127.0.0.1", 8757)]
    assert egress == ["1.2.3.4"]
    assert smoke_denial(listens, egress, "100", 0.2) == "fresh_host_egress"
    assert smoke_denial([("0.0.0.0", 22)], [], "100", 0.2) == "fresh_host_listener_not_loopback"
    assert smoke_denial(listens, [], "", 0.2) == "fresh_host_rss_missing"
    assert smoke_denial(listens, [], "100", 0) == "fresh_host_startup_missing"
    assert smoke_denial(listens, [], "100", 0.2) is None
    assert fresh_host_attested({"boot_id": "abc", "listen": ["0.0.0.0:22"], "startup_seconds": 1}, "abc") is False
    assert fresh_host_attested({"boot_id": "abc", "venv_created_this_boot": True, "rss_kb": "1"}, "abc") is True


def test_this_process_listen_socket_is_attributed() -> None:
    held = socket.socket()
    held.bind(("127.0.0.1", 0))
    held.listen(1)
    try:
        port = held.getsockname()[1]
        listens, _egress = owned_sockets(Path("/proc/net/tcp").read_text(encoding="utf-8"), _fd_targets(os.getpid()))
    finally:
        held.close()
    assert ("127.0.0.1", port) in listens


def _fd_targets(pid: int) -> list[str]:
    found: list[str] = []
    for entry in Path(f"/proc/{pid}/fd").iterdir():
        try:
            found.append(os.readlink(entry))
        except OSError:
            continue
    return found


def _fail_closed(log_path: Path) -> None:
    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    code = lines[-1].strip() if lines else ""
    known = {
        "database_unavailable",
        "invalid_bind",
        "invalid_database_url",
        "invalid_settings",
        "missing_token",
    }
    pytest.fail(code if code in known else "fresh_host_server_exited")


def _measure_loopback_smoke() -> tuple[list[tuple[str, int]], list[str], str, float]:
    database_url = os.environ.get("PANESTRIA_DATABASE_URL", "")
    if database_url == "":
        pytest.fail("fresh_host_database_unavailable")
    env = {key: value for key, value in os.environ.items() if not key.startswith("PANESTRIA_")}
    for key in _PROVIDER_KEYS:
        env.pop(key, None)
    env.update(
        {
            "PANESTRIA_DATABASE_URL": database_url,
            "PANESTRIA_TOKEN": "synthetic-loopback-token",
            "PANESTRIA_SCHEMA_VERSION": "1",
            "PANESTRIA_PROFILE": "SYNTHETIC_DEV",
            "PANESTRIA_BIND_HOST": "127.0.0.1",
            "PANESTRIA_BIND_PORT": str(_SMOKE_PORT),
            "PANESTRIA_READINESS_BUDGET_MS": "1000",
        }
    )
    started = time.perf_counter()
    with tempfile.TemporaryDirectory() as directory:
        log_path = Path(directory) / "server.log"
        log = log_path.open("a", encoding="utf-8")
        process = subprocess.Popen(
            [sys.executable, "-m", "panestria.api.serve"],
            cwd=ROOT,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    log.flush()
                    _fail_closed(log_path)
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{_SMOKE_PORT}/healthz", timeout=1) as response:
                        if response.status == 200:
                            break
                except OSError:
                    time.sleep(0.1)
            else:
                pytest.fail("fresh_host_startup_missing")
            startup = time.perf_counter() - started
            status = Path(f"/proc/{process.pid}/status").read_text(encoding="utf-8").splitlines()
            rss = next((line.split()[1] for line in status if line.startswith("VmRSS:")), "")
            table = Path("/proc/net/tcp").read_text(encoding="utf-8")
            listens, egress = owned_sockets(table, _fd_targets(process.pid))
            if ("127.0.0.1", _SMOKE_PORT) not in listens:
                pytest.fail("fresh_host_listener_not_loopback")
            return listens, egress, rss, startup
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            log.close()


@pytest.mark.live
def test_fresh_host_loopback(record_property: pytest.RecordProperty) -> None:
    """AOS-001-TC04. A report cannot supply sockets, startup, or RSS."""
    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, capture_output=True, check=False)
    record_property("gate_case_id", "AOS-001-TC04")
    record_property("candidate_commit", commit.stdout.strip())
    record_property("lane", "live")
    record_property("execution_mode", "LIVE")
    record_property("aos_001_tc04", "NOT_RUN")
    os_release = Path("/etc/os-release").read_text(encoding="utf-8")
    identity = dict(part.split("=", 1) for part in os_release.splitlines() if "=" in part)
    if identity.get("ID", "").strip('"') != "ubuntu":
        pytest.fail("fresh_host_not_ubuntu")
    for key in _PROVIDER_KEYS:
        if os.environ.get(key, "") != "":
            pytest.fail("provider_credential_present")
    report_path = os.environ.get("PANESTRIA_FRESH_HOST_REPORT", "")
    report: object = None
    if report_path != "":
        report_file = Path(report_path)
        if report_file.is_file():
            report = json.loads(report_file.read_text(encoding="utf-8"))
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    if not fresh_host_attested(report, boot_id):
        pytest.fail("fresh_host_not_attested")
    listens, egress, rss, startup = _measure_loopback_smoke()
    denial = smoke_denial(listens, egress, rss, startup)
    if denial is not None:
        pytest.fail(denial)
    record_property("rss_kb", rss)
    record_property("startup_seconds", f"{startup:.3f}")
    record_property("loopback_listen_count", str(len(listens)))
    record_property("aos_001_tc04", "OBSERVED")
