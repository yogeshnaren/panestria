"""What `panestria doctor` says about a real database and about the real server."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_local_server import configuration

from migration_harness import disposable_database, previous_head
from panestria import installation
from panestria.api.health import default_readiness_probe
from panestria.api.main import create_app
from panestria.config import Settings
from panestria.config_local import LocalApplicationSettings, load_local_settings
from panestria.kernel.local_setup import LocalSetupIntent, LocalSetupService
from panestria.kernel.uow import UnitOfWork
from panestria.ops import doctor
from panestria.ops.doctor import Check
from serving_support import served


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LocalApplicationSettings:
    home = tmp_path / "home"
    (home / "local").mkdir(parents=True, mode=0o700)
    path, _ = configuration(home / "local")
    monkeypatch.setenv("PANESTRIA_HOME", str(home))
    return load_local_settings(path)[0]


def about(address: str, monkeypatch: pytest.MonkeyPatch) -> Check:
    """As if this were the database that belongs to the installation."""
    monkeypatch.setenv(installation.DATABASE_URL, address)
    installation.database_file().write_text(address)
    installation.database_file().chmod(0o600)
    (check,) = doctor.examine([entry for entry in doctor.EVERYTHING if entry[0] == "database"])
    assert address not in repr(check) and "placeholder-not-a-secret" not in repr(check)
    return check


def test_the_states_of_a_database(
    r1_database: str, settings: LocalApplicationSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    with disposable_database(r1_database, None, label="doctor_empty") as db:
        assert "empty" in about(db.dsn, monkeypatch).found
    with disposable_database(r1_database, previous_head(), label="doctor_old") as db:
        old = about(db.dsn, monkeypatch)
        assert "older version" in old.found and "backup" in old.advice and "panestria db upgrade" in old.advice
    with disposable_database(r1_database, "head", label="doctor") as db:
        assert "owner" in about(db.dsn, monkeypatch).found
        with db.connect() as c:
            intent = LocalSetupIntent(owner_id=settings.owner_id, project_id=settings.project_id, intent="OFFLINE_ASK")
            LocalSetupService().initialize(UnitOfWork(c), intent)
        assert about(db.dsn, monkeypatch).status == "OK"
        with db.connect() as c:
            c.execute("UPDATE public.alembic_version SET version_num = '9999_from_a_newer_release'")
        assert "newer version" in about(db.dsn, monkeypatch).found


def test_a_database_that_somebody_else_named(r1_database: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """`panestria setup` cannot start that one."""
    monkeypatch.setenv(installation.DATABASE_URL, "postgresql://someone:synthetic-password@127.0.0.1:1/nothing")
    (check,) = doctor.examine([entry for entry in doctor.EVERYTHING if entry[0] == "database"])
    assert check.status == "PROBLEM" and "unset PANESTRIA_DATABASE_URL" in check.advice


def test_the_port_of_a_running_server(r1_database: str, settings: LocalApplicationSettings) -> None:
    app = create_app(Settings(database_url=r1_database).validate_profile(), default_readiness_probe)
    try:
        with served(app) as port:
            check = doctor.port_check(settings.model_copy(update={"bind_port": port}))
            assert check == Check("port", "OK", f"Panestria is running on port {port}")
    finally:
        app.state.health.shutdown()
