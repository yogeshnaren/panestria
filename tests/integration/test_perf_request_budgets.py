"""Counts that CI holds: database work per request, `docker` processes per sandbox command, dashboard size.

Counts do not vary with the speed of the machine, so they can fail a build; times cannot.
The limits and the rules for changing them: docs/testing/PERF_BUDGETS.md.
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from test_local_provider import transport, valid_frames
from test_local_server import ARCHIVE
from test_owner_sessions import Owner, _app, _session

from migration_harness import MigrationDatabase, migrated_copy
from panestria.api.db import open_database, reuse_connections
from panestria.api.health import default_readiness_probe
from panestria.api.routes import activity
from panestria.contracts.memory import MemorySubmission
from panestria.kernel.goals import Actor, GoalService
from panestria.kernel.uow import UnitOfWork
from panestria.memory.service import MemoryService
from panestria.resources.hardware import HardwareProbe
from panestria.sandbox.runner import DockerSandbox
from perf_budget_support import ROOT, check, database_work, started
from sandbox_launch_support import setup

DASHBOARD = ROOT / "apps/mission-control/dist"
CONTRACT = ROOT / "docs/fixtures/synthetic-goal-contract.json"


@dataclass(frozen=True)
class Served:
    """The owner app with two goals, two pending approvals and two memories, in a database of its own."""

    owner: Owner
    database: MigrationDatabase
    goal: str

    @property
    def bearer(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.owner.token}"}

    def get(self, path: str, headers: dict[str, str], rows: dict[str, int]) -> None:
        response = self.owner.client().get(path.format(goal=self.goal), headers=headers)
        assert response.status_code == 200, response.text
        for name, count in rows.items():  # A query for each row is only noticed when there are rows.
            assert len(response.json()[name]) == count

    def ask(self) -> None:
        body = {"request_id": str(uuid4()), "project_id": self.actor.project_id, "question": "Say READY"}
        response = self.owner.client().post("/v1/ask", json=body, headers=self.bearer)
        assert response.status_code == 200 and response.json()["text"] == "READY", response.text
        assert len(response.json()["sources"]) == 2  # Both memories were read and checked.

    def ready(self) -> None:
        # The server runs this in a helper process, where its connection could not be counted.
        checks = default_readiness_probe(datetime.now(UTC) + timedelta(seconds=30)).checks
        assert {c.name: c.status for c in checks} == {"database": "ready", "schema": "ready"}

    @property
    def actor(self) -> Actor:
        return Actor(self.owner.app.state.goal_api.owner_id, self.owner.app.state.goal_api.project_id)


@pytest.fixture
def database(r1_database: str) -> Iterator[MigrationDatabase]:
    # A database of its own tells this app's connections from those that another test may have left open.
    with migrated_copy(r1_database, "perf") as copied:
        yield copied


@pytest.fixture
def server(database: MigrationDatabase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Served]:
    monkeypatch.setenv("PANESTRIA_DATABASE_URL", database.dsn)
    owner = _app(database.dsn, tmp_path, monkeypatch)
    ask = owner.app.state.ask_api
    hardware = HardwareProbe(ARCHIVE).collect(preset="omen-8gb")
    ask.probe = lambda: hardware
    ask.provider.transport = transport(valid_frames())[0]
    served = Served(owner, database, str(uuid4()))
    actor = served.actor
    contract = {**json.loads(CONTRACT.read_text()), "owner_id": actor.owner_id, "project_id": actor.project_id}
    with database.connect() as c:
        for goal in (served.goal, str(uuid4())):
            GoalService().submit(UnitOfWork(c), actor, {**contract, "goal_id": goal}, goal)
            task = str(uuid4())
            c.execute(
                "INSERT INTO panestria.task(id,goal_id,contract_id,name,state)"
                " SELECT %s,goal_id,id,'synthetic','WAITING_APPROVAL' FROM panestria.goal_contract WHERE goal_id=%s",
                (task, goal),
            )
            c.execute(
                "INSERT INTO panestria.approval_request(id,goal_id,task_id,owner_id,project_id,minimum_actor_id,"
                " action_kind,effect_digest,policy_version,state,expires_at,preview)"
                " VALUES (%s,%s,%s,%s,%s,%s,'merge',%s,'synthetic-1','PENDING',now()+interval '1 hour','{}')",
                (str(uuid4()), goal, task, actor.owner_id, actor.project_id, actor.owner_id, "ab" * 32),
            )
            MemoryService().add(
                UnitOfWork(c), actor, MemorySubmission(body=f"Synthetic fact {goal}", label="PUBLIC", pinned=True)
            )
    # No lifespan, so no model starts and nothing runs between requests. It would also reuse connections.
    with reuse_connections(database.dsn):
        yield served
    owner.app.state.health.shutdown()


Send = Callable[[], None]


def with_token(path: str, **rows: int) -> Callable[[Served], Send]:
    return lambda s: lambda: s.get(path, s.bearer, rows)


def with_session(path: str, **rows: int) -> Callable[[Served], Send]:
    def prepare(s: Served) -> Send:
        headers = _session(s.owner, "activity").headers()  # Paired before the count starts.
        return lambda: s.get(path, headers, rows)

    return prepare


REQUESTS: dict[str, Callable[[Served], Send]] = {
    "GET /healthz": with_token("/healthz"),
    "GET /ui/mission.js": with_token("/ui/mission.js"),
    "GET /v1/mission/capabilities with the token": with_token("/v1/mission/capabilities"),
    "GET /v1/mission/capabilities with a browser session": with_session("/v1/mission/capabilities"),
    "GET /v1/activity with the token": with_token("/v1/activity?limit=16", entries=2),
    "GET /v1/activity with a browser session": with_session("/v1/activity?limit=16", entries=2),
    "GET /v1/activity/reviews with a browser session": with_session("/v1/activity/reviews", entries=2),
    "GET /v1/activity/goals/ID/events with a browser session": with_session(
        "/v1/activity/goals/{goal}/events", events=1
    ),
    "GET /v1/local/status with the token": with_token("/v1/local/status"),
    "Readiness check": lambda s: s.ready,
    "POST /v1/ask with the token": lambda s: s.ask,
}


def measure(served: Served, name: str, send: Send) -> dict[str, int]:
    with database_work(served.database.dsn) as work:
        send()
    return {
        f"{name}: new connections": work.connections,
        f"{name}: connections used": work.uses,
        f"{name}: queries": work.queries,
    }


def test_an_ordinary_and_a_server_side_cursor_both_count(database: MigrationDatabase) -> None:
    with database_work(database.dsn) as work, database.connect() as c, c.cursor("server_side") as cursor:
        c.execute("SELECT 1")
        cursor.execute("SELECT 1")
    assert (work.connections, work.uses, work.queries) == (1, 1, 2)


def test_a_reused_connection_counts_as_used_but_not_as_new(database: MigrationDatabase) -> None:
    with reuse_connections(database.dsn), database_work(database.dsn) as work:
        for _ in range(3):
            with open_database(database.dsn) as c:
                c.execute("SELECT 1")
    assert (work.connections, work.uses, work.queries) == (1, 3, 3)


@pytest.mark.parametrize("name", REQUESTS)
def test_database_work_per_request(server: Served, name: str) -> None:
    send = REQUESTS[name](server)
    send()  # Not counted: only the first request may open connections that later ones reuse.
    check(measure(server, name, send))


def test_one_extra_connection_or_query_fails_the_check(server: Served, monkeypatch: pytest.MonkeyPatch) -> None:
    name = "GET /v1/activity with a browser session"
    send, shipped = REQUESTS[name](server), activity.project_activity
    send()
    connections, _, queries = measure(server, name, send).values()

    def with_extra_connection(*args: Any, **kwargs: Any) -> Any:
        psycopg.connect(server.database.dsn).close()
        return shipped(*args, **kwargs)

    def with_extra_query(uow: UnitOfWork, *args: Any, **kwargs: Any) -> Any:
        uow.execute("SELECT 1")
        return shipped(uow, *args, **kwargs)

    for changed, message, above in (  # A new connection is also one more that is used.
        (
            with_extra_connection,
            f"'{name}: new connections' is {connections + 1}, above its limit of {connections}.",
            2,
        ),
        (with_extra_query, f"'{name}: queries' is {queries + 1}, above its limit of {queries}.", 1),
    ):
        monkeypatch.setattr(activity, "project_activity", changed)
        with pytest.raises(AssertionError) as failure:
            check(measure(server, name, send))
        assert message in str(failure.value) and str(failure.value).count("above its limit") == above
    monkeypatch.setattr(activity, "project_activity", shipped)
    check(measure(server, name, send))


# Holds the output open until Docker has recorded the exit. Without it the runner may ask
# "is it still running?" once or several times, depending on the speed of the machine.
ATTACHED = 'docker start --attach "$1"; code=$?; docker wait "$1" >/dev/null; exit $code'


@pytest.mark.docker_boundary
def test_docker_processes_per_sandbox_command(tmp_path: Path, docker_way: str) -> None:
    root, workspace, profile = setup(tmp_path)

    def until_exit(command: list[str]) -> list[str]:
        return ["sh", "-c", ATTACHED, "sh", command[-1]] if command[1] == "start" else command

    with started("docker", until_exit) as commands:
        receipt = DockerSandbox(root).run(
            workspace, ("/usr/local/bin/python", "-S", "-c", "pass"), replace(profile, wall_seconds=120)
        )
    assert receipt.reason == "completed", receipt.output
    if docker_way == "socket":
        assert commands == []
        return
    check({"One sandbox command: docker processes": len(commands)}, "Started: " + ", ".join(c[1] for c in commands))


def test_dashboard_size() -> None:
    """In steps of 10 kB, so that a small change passes. Only the platform lanes build the dashboard."""
    if not (DASHBOARD / "index.html").is_file():
        assert not os.environ.get("CI"), "The platform lane builds the dashboard before the tests"
        pytest.skip("The dashboard is not built: run `npm ci && npm run build` in apps/mission-control")
    sizes = {p.relative_to(DASHBOARD).as_posix(): p.stat().st_size for p in DASHBOARD.rglob("*") if p.is_file()}
    check({"Dashboard files: kB": math.ceil(sum(sizes.values()) / 10_000) * 10}, f"Bytes: {sizes}")
