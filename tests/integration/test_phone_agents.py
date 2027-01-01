"""The owner's phone sees the agents' work and changes nothing. The server refuses it, whatever the page does."""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_agent_threads import FOLDER, ME, Threads, another_project, fleet  # noqa: F401
from test_agents_api import TOKEN, Home, _doors, _everything, home  # noqa: F401
from test_mission_control_browser import ASSETS
from test_private_phone import configuration
from typer.testing import CliRunner

from migration_harness import (
    MigrationDatabase,
    disposable_database,
    seed_representative_rows,
    upgrade_from_previous_head,
)
from panestria.api import phone as phone_server
from panestria.api.phone import PhoneBoundary, _phone_service, build_phone_app, phone_service, serve_phone
from panestria.api.routes import agents
from panestria.cli.main import app as commands
from panestria.config import Settings
from panestria.config_phone import PhoneSettings
from panestria.kernel.errors import KernelDenied
from panestria.kernel.phone import PhoneSessionService
from panestria.kernel.sessions import SessionService
from panestria.kernel.uow import UnitOfWork

BEFORE, ROLES = "0047_agent_thread_folder", "0048_phone_reads_agents"


def _doors_for_looking(home: Home) -> list[str]:  # noqa: F811
    """What a phone can see. The changes of an agent are read from its files, which only the laptop's server can do."""
    laptop = ("/changes", "/handovers/")  # It does not see what the Claude app proposes either.
    seen = [path for method, path, _ in _doors(home) if method == "GET" and not any(part in path for part in laptop)]
    assert len(seen) == len(agents.reads.routes)
    return seen


class Phone:
    def __init__(self, stored: Threads, config: PhoneSettings, token: str) -> None:
        self.stored, self.config, self.token = stored, config, token
        settings = Settings(database_url=stored.db.dsn).validate_profile()
        self.app: FastAPI = build_phone_app(config, settings, token, ASSETS)
        self.client = TestClient(self.app, base_url=config.origin, client=("127.0.0.1", 1000))
        self.headers: dict[str, str] = {}

    def pair(self) -> None:
        with self.stored.db.connect() as c:
            code = phone_service(self.config, self.token).issue_pairing_code(UnitOfWork(c), ME)
        done = self.client.post("/v1/session/pair", json={"code": code}, headers={"Origin": self.config.origin})
        assert done.status_code == 200, done.text
        self.headers = {"Origin": self.config.origin, "X-Panestria-CSRF": done.json()["csrf_token"]}


@pytest.fixture
def phones(fleet: Threads, tmp_path: Path) -> Iterator[Any]:  # noqa: F811
    _, config, own = configuration({"owner": ME.owner_id, "project": ME.project_id}, tmp_path)

    @contextmanager
    def paired(token: str = own, **changes: Any) -> Iterator[Phone]:
        phone = Phone(fleet, config.model_copy(update=changes), token)
        try:
            with phone.client:
                phone.pair()
                yield phone
        finally:
            phone.app.state.health.shutdown()

    yield paired


def test_the_phone_sees_what_the_laptop_sees(home: Home, phones: Any) -> None:  # noqa: F811
    seen = _doors_for_looking(home)
    with phones(agents=True) as phone:
        for path in seen:
            laptop, shown = home.get(path.removeprefix("/v1/agents")), phone.client.get(path)
            assert shown.status_code == 200 and shown.headers["cache-control"] == "no-store"
            found = shown.json()
            if path == "/v1/agents":  # No program runs in the phone's server, so it does not know these.
                assert found["agents"] == found["said"] == found["handed_over"] == []
                assert laptop["handed_over"]
                for view in (laptop, found):
                    del view["agents"], view["said"], view["handed_over"], view["observed_at"]
                assert found["waiting"] and found["threads"] and found["running_limit"] == 6
            assert found == laptop
        capabilities = phone.client.get("/v1/mission/capabilities").json()
        assert capabilities["agents_watched"] is capabilities["private_phone_enabled"] is True
        assert "session_scopes" not in capabilities and capabilities["dispatch_authority"] == "NONE"
        page = phone.client.get("/").text
        assert '<div id="root" data-phone-observer="true" data-agents-watched="true"></div>' in page
        assert not hasattr(phone.app.state, "fleet")  # So nothing here could reach a program.


def test_a_paired_phone_changes_nothing(home: Home, phones: Any) -> None:  # noqa: F811
    doors = _doors(home)
    before = _everything(home)
    with phones(agents=True) as phone:
        for method, path, body in doors:
            for tried in {"POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", method} - {"GET"}:
                refused = phone.client.request(tried, path, headers=phone.headers, json=body)
                assert refused.status_code == 403, (tried, path)
                assert tried == "HEAD" or refused.json()["code"] == "phone_read_only"
        below = [path + "/orders" for method, path, _ in doors if method == "GET"]
        other = ["/v1/agents/", "/v1/agents/threads", "/v1/agents/threads/x", "/v1/agents/../goals", "/v1/goals"]
        assert len(below) == len(agents.reads.routes) + 2  # The changes, and what the Claude app proposes.
        for path in (*below, *other, f"/v1/activity/goals/{uuid4()}/events/x"):
            assert phone.client.get(path).status_code == 403, path
    assert _everything(home) == before and home.stage.asked == []


def test_the_app_behind_the_phones_door_has_no_change_either(fleet: Threads, phones: Any) -> None:  # noqa: F811
    changes = {route.path for route in agents.changes.routes}
    with phones(agents=True) as phone:
        bare = phone.app.openapi()["paths"]
        assert "/v1/agents" in bare and not changes & (bare.keys() - {r.path for r in agents.reads.routes})
        assert all(set(bare[route.path]) == {"get"} for route in agents.reads.routes)


@pytest.mark.parametrize("left", ["boundary", "not mounted", "no fleet", "session", None])
def test_each_protection_refuses_every_change_without_the_others(
    home: Home,  # noqa: F811
    phones: Any,
    monkeypatch: pytest.MonkeyPatch,
    left: str | None,
) -> None:
    every = _doors(home)
    doors = [(path, body) for method, path, body in every if method == "POST"]
    (files,) = [path for method, path, _ in every if method == "GET" and path.endswith("/changes")]
    before = _everything(home)
    if left != "boundary":  # Every address, method and client goes through. HTTPS and the host are checked elsewhere.
        monkeypatch.setattr(PhoneBoundary, "__call__", lambda self, *request: self.app(*request))
    if left != "session":
        monkeypatch.setattr(PhoneSessionService, "authenticate", SessionService.authenticate)
    with phones(agents=True) as phone:
        if left != "not mounted":
            phone.app.include_router(agents.changes)
            phone.app.state.slow_files = agents.SlowFiles()
        if left != "no fleet":
            phone.app.state.fleet = home.app.state.fleet
        looked = phone.client.get(files, headers=phone.headers).status_code
        answers = {phone.client.post(path, headers=phone.headers, json=body).status_code for path, body in doors}
    # It changes nothing, so the session of a phone alone would not refuse it. The other three do.
    assert (looked == 200) if left in ("session", None) else (looked in (403, 404) and home.stage.looks == [])
    if left is None:  # So the test takes away what it says.
        assert answers == {200} and _everything(home) != before
    else:
        assert answers <= {403, 404} and _everything(home) == before


@pytest.mark.parametrize("agents_setting", [None, False])
def test_a_phone_sees_no_work_unless_the_owner_chose_it(
    home: Home,  # noqa: F811
    phones: Any,
    agents_setting: bool | None,
) -> None:
    doors = _doors(home)
    with phones(agents=agents_setting) as phone:
        for method, path, body in doors:
            refused = phone.client.request(method, path, headers=phone.headers, json=body)
            assert refused.status_code == 403 and refused.json()["code"] == "phone_read_only"
        assert phone.client.get("/v1/activity").status_code == 200
        assert "agents_watched" not in phone.client.get("/v1/mission/capabilities").json()
        assert "data-agents-watched" not in phone.client.get("/").text


def test_who_is_not_paired_sees_no_work(home: Home, phones: Any) -> None:  # noqa: F811
    reads = _doors_for_looking(home)
    with phones(agents=True) as phone:
        cookies = dict(phone.client.cookies)
        phone.client.cookies.clear()
        for headers in ({}, {"Authorization": f"Bearer {phone.token}"}, {"Cookie": home.session["Cookie"]}):
            for path in reads:
                refused = phone.client.get(path, headers=headers)
                assert refused.status_code == 401 and "make test" not in refused.text
        phone.client.cookies.update(cookies)
        for headers in ({"Origin": "https://evil.invalid"}, {"Host": "evil.invalid"}, {"X-Forwarded-For": "127.0.0.1"}):
            assert all(phone.client.get(path, headers=headers).status_code == 403 for path in reads)
        assert phone.client.get(reads[0]).status_code == 200
        assert phone.client.post("/v1/session/logout", json={}, headers=phone.headers).status_code == 200
        phone.client.cookies.update(cookies)  # The same cookie again, after the logout.
        assert all(phone.client.get(path).status_code == 401 for path in reads)


def test_a_phone_is_nobody_at_the_laptops_server(home: Home, phones: Any) -> None:  # noqa: F811
    with phones(token=TOKEN, agents=True) as phone:  # Both servers have the same secret, and still not the same keys.
        ((_, token),) = phone.client.cookies.items()
    name = home.session["Cookie"].split("=")[0]
    for method, path, body in _doors(home):
        headers = home.session | {"Cookie": f"{name}={token}", "X-Panestria-CSRF": phone.headers["X-Panestria-CSRF"]}
        assert home.client.request(method, path, headers=headers, json=body).status_code == 401


def test_the_phone_sees_only_its_own_project(fleet: Threads, phones: Any) -> None:  # noqa: F811
    other = another_project(fleet)
    foreign = fleet.create(agent="codex", title="Of another project", actor=other)
    mine = fleet.create(agent="codex", title="Mine")
    with phones(agents=True) as phone:
        assert [thread["id"] for thread in phone.client.get("/v1/agents").json()["threads"]] == [mine]
        assert phone.client.get(f"/v1/agents/threads/{foreign}").status_code == 404
        assert phone.client.get(f"/v1/agents/threads/{uuid4()}").status_code == 404


def test_a_phone_paired_for_less_never_gets_more(fleet: Threads, phones: Any) -> None:  # noqa: F811
    with phones() as less, phones(agents=True) as more:
        assert less.app.state.browser_access.cookie_name == more.app.state.browser_access.cookie_name
        more.client.cookies.clear()
        more.client.cookies.update(dict(less.client.cookies))
        assert more.client.get("/v1/agents").status_code == more.client.get("/v1/activity").status_code == 401
        # The role alone refuses too: the same key and the same scope, but paired with the smaller role.
        service = phone_service(more.config, more.token)
        service.role = "READ_ONLY_METADATA"
        with fleet.db.connect() as c:
            paired = service.pair(UnitOfWork(c), ME, service.issue_pairing_code(UnitOfWork(c), ME))
        more.client.cookies.clear()
        more.client.cookies.set(more.app.state.browser_access.cookie_name, paired.token)
        assert more.client.get("/v1/agents").status_code == 401
        with fleet.db.connect() as c:
            listed = phone_service(more.config, more.token).devices(UnitOfWork(c), ME)
        assert [device["role"] for device in listed] == ["READ_ONLY_METADATA", "READ_ONLY_AGENTS", "READ_ONLY_METADATA"]


def test_the_setting_is_a_new_identity_and_leaves_the_old_one_alone(tmp_path: Path) -> None:
    owner, project = ME.owner_id, ME.project_id
    path, config, token = configuration({"owner": owner, "project": project}, tmp_path)
    assert "agents" not in config.model_dump(mode="json", exclude_none=True)  # So the phones of today stay paired.
    path.write_text(json.dumps(json.loads(path.read_text()) | {"agents": True}))
    chosen = PhoneSettings.model_validate_json(path.read_text())
    before, after = (_phone_service(each, token, "ab" * 32) for each in (config, chosen))
    assert before.challenge_scope != after.challenge_scope
    assert (before.role, after.role) == ("READ_ONLY_METADATA", "READ_ONLY_AGENTS")
    off = _phone_service(config.model_copy(update={"agents": False}), token, "ab" * 32)
    assert off.role == "READ_ONLY_METADATA" and off.challenge_scope not in {
        before.challenge_scope,
        after.challenge_scope,
    }
    for words in ("yes", "true", 1):
        with pytest.raises(ValueError, match="agents"):
            PhoneSettings.model_validate_json(json.dumps(json.loads(path.read_text()) | {"agents": words}))


def test_the_server_says_what_a_phone_may_do_and_wants_the_current_schema(
    r1_database: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path, _, _ = configuration({"owner": ME.owner_id, "project": ME.project_id}, tmp_path)
    server = SimpleNamespace(started=True, run=lambda **_: None)
    monkeypatch.setattr(phone_server, "uvicorn", SimpleNamespace(Server=lambda _: server))
    monkeypatch.setattr(phone_server, "tls_server_config", lambda *_: None)
    monkeypatch.setattr(phone_server, "resource", SimpleNamespace(setrlimit=lambda *_: None, RLIMIT_CORE=0))
    with disposable_database(r1_database, BEFORE, label="phone_schema") as db:
        monkeypatch.setenv("PANESTRIA_DATABASE_URL", db.dsn)
        serve_phone(path, ASSETS)  # Without the setting, a phone needs nothing new.
        assert json.loads(capsys.readouterr().out)["authority"] == "READ_ONLY_METADATA"
        path.write_text(json.dumps(json.loads(path.read_text()) | {"agents": True}))
        with pytest.raises(KernelDenied, match="local_schema_migration_required"):
            serve_phone(path, ASSETS)
        db.migrate("upgrade", "head")
        serve_phone(path, ASSETS)
        assert json.loads(capsys.readouterr().out)["authority"] == "READ_ONLY_AGENTS"

        def refused() -> Any:
            ended = CliRunner().invoke(commands, ["phone", "serve", "--config", str(path), "--assets", str(ASSETS)])
            assert ended.exit_code == 2 and ended.stdout == ""
            return json.loads(ended.stderr)

        with db.connect() as c:  # As in an empty database.
            c.execute("DROP TABLE alembic_version")
        assert refused() == {"code": "local_schema_migration_required"}
        monkeypatch.setenv("PANESTRIA_DATABASE_URL", re.sub(r":\d+/", ":1/", db.dsn))
        assert refused() == {"code": "database_unavailable"}


def _insert(c: psycopg.Connection[Any], role: str) -> None:
    c.execute(
        "WITH s AS (INSERT INTO panestria.browser_session"
        "(id,token_hash,csrf_hash,owner_id,project_id,created_at,expires_at) VALUES (gen_random_uuid(),"
        "md5(%(r)s)||md5(%(r)s||'t'),md5(%(r)s||'c')||md5(%(r)s||'d'),%(o)s,%(p)s,clock_timestamp(),"
        "clock_timestamp()+interval '1 hour') RETURNING id) INSERT INTO panestria.phone_device"
        "(session_id,owner_id,project_id,scope_ref,role) SELECT id,%(o)s,%(p)s,repeat('a',64),%(r)s FROM s",
        {"r": role, "o": ME.owner_id, "p": ME.project_id},
    )


def _device(db: MigrationDatabase, role: str) -> None:
    with db.connect() as c:
        _insert(c, role)


def test_a_phone_keeps_its_role_and_a_downgrade_does_not_change_one(r1_database: str) -> None:
    def roles(db: MigrationDatabase) -> list[Any]:
        with db.connect() as c:
            return [row[0] for row in c.execute("SELECT role FROM panestria.phone_device ORDER BY role").fetchall()]

    with disposable_database(r1_database, BEFORE, label="phone_reads_agents") as db:
        seed_representative_rows(db, workflow=False)
        with pytest.raises(psycopg.errors.CheckViolation):
            _device(db, "READ_ONLY_AGENTS")
        _device(db, "READ_ONLY_METADATA")
        schema = db.schema_fingerprint()
        db.migrate("upgrade", ROLES)
        assert roles(db) == ["READ_ONLY_METADATA"]
        db.migrate("downgrade", BEFORE)  # Nothing is lost by that.
        assert db.schema_fingerprint() == schema and roles(db) == ["READ_ONLY_METADATA"]
        db.migrate("upgrade", ROLES)
        with pytest.raises(psycopg.errors.CheckViolation):
            _device(db, "ADMIN")
        _device(db, "READ_ONLY_AGENTS")
        with db.connect() as c, pytest.raises(psycopg.errors.RaiseException, match="immutable"):
            c.execute("UPDATE panestria.phone_device SET role='READ_ONLY_AGENTS'")
        refused = db.alembic("downgrade", BEFORE)
        assert refused.returncode != 0 and "phone audit prevents downgrade" in refused.stderr
        assert db.revision() == ROLES and roles(db) == ["READ_ONLY_AGENTS", "READ_ONLY_METADATA"]


def test_an_upgrade_keeps_the_phones_that_are_paired(r1_database: str) -> None:
    def check(db: MigrationDatabase) -> None:
        with db.connect() as c:
            assert c.execute("SELECT role FROM panestria.phone_device").fetchall() == [("READ_ONLY_METADATA",)]

    def seed(db: MigrationDatabase) -> None:
        _device(db, "READ_ONLY_METADATA")

    upgrade_from_previous_head(r1_database, seed=seed, check=check, start=BEFORE)


def test_a_downgrade_waits_for_a_phone_that_is_being_paired(r1_database: str) -> None:
    with disposable_database(r1_database, ROLES, label="phone_downgrade") as db:
        seed_representative_rows(db, workflow=False)
        refused: list[Any] = []
        downgrade = threading.Thread(target=lambda: refused.append(db.alembic("downgrade", BEFORE)))
        with db.connect() as c, db.connect() as watching:
            _insert(c, "READ_ONLY_AGENTS")  # Not committed yet, so nobody else can see it.
            downgrade.start()
            waits = "SELECT count(*) FROM pg_locks WHERE NOT granted AND relation='panestria.phone_device'::regclass"
            for _ in range(400):
                if watching.execute(waits).fetchone() != (0,):
                    break
                watching.rollback()
                threading.Event().wait(0.02)
        downgrade.join()
        assert refused[0].returncode != 0 and "phone audit prevents downgrade" in refused[0].stderr
        assert db.revision() == ROLES
