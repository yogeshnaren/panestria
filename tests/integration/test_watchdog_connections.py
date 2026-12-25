"""A running job is checked many times a second: over one kept connection, but always against the current state."""

import hashlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import psycopg
import pytest
from pydantic import SecretStr
from test_admitted_native_build import NativeTransportFixture
from test_admitted_native_build import admitted as admitted
from test_admitted_native_build import run as run_build
from test_configured_search import search_server as search_server
from test_connection_pool import Relay
from test_fetch_admission import FETCH
from test_scoped_bash import build as build
from test_scoped_bash import configured as configured
from test_scoped_bash import execute, rows
from test_search_admission import admitted_search as admitted_search
from test_search_admission import query

from panestria.brokers.research.fetch import FetchDenied, PublicHttpsFetcher
from panestria.brokers.research.search import LocalSearxngProvider, SearchUnavailable
from panestria.connection_pool import Answering
from panestria.execution import search
from panestria.execution.mission_run import MissionRunService
from panestria.execution.owner_build import OwnerBuild
from panestria.execution.registered_checks import RegisteredCheckController, _ReadAuthority
from panestria.execution.research_collection import OwnerCollection
from panestria.execution.research_fetch import AdmittedFetch
from panestria.execution.research_policy import OwnerResearchPolicy
from panestria.execution.research_synthesis import OwnerSynthesis
from panestria.execution.scoped_bash import ScopedBashController
from panestria.execution.search import AdmittedSearch
from panestria.execution.tool_authority import tool_binding
from panestria.kernel.errors import KernelDenied
from panestria.kernel.invocations import InvocationService
from panestria.kernel.leases import LeaseService
from panestria.kernel.uow import UnitOfWork
from panestria.sandbox.native_tool_gateway import ToolPermit
from perf_budget_support import database_work


def end_lease(dsn, actor, attempt, epoch):
    with psycopg.connect(dsn) as connection:
        LeaseService().release(UnitOfWork(connection), actor, attempt, epoch)


def change_policy(dsn, actor, _attempt, _epoch):
    with psycopg.connect(dsn) as connection:
        connection.execute(
            "UPDATE panestria.project SET policy_version=policy_version+1 WHERE id=%s", (actor.project_id,)
        )


def checked_over_one_connection(dsn, job):
    """For a whole second the running job is checked, and nothing connects anew."""
    for _ in range(8):  # The start has connections of its own.
        assert not job.done(), "the job ended too early"
        with database_work(dsn) as work:
            time.sleep(1)
        if work.uses >= 3 and not work.connections:
            return
    raise AssertionError(f"{work.connections} new connections in one second for {work.uses} checks")


def stopped_by(revoke, controller, job, *, attempt, epoch):
    """Withdraw the permission and return how the job ended, which it must do soon."""
    checked_over_one_connection(controller.dsn, job)
    started = time.monotonic()
    revoke(controller.dsn, controller.actor, attempt, epoch)
    try:
        return job.result(timeout=20)
    finally:
        assert time.monotonic() - started < 6
        nothing_left_open(controller.dsn)


def nothing_left_open(dsn):
    """A kept connection ends with its job. PostgreSQL needs a moment to notice."""
    with psycopg.connect(dsn, autocommit=True) as connection:
        for _ in range(50):
            others = connection.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid()"
                " AND backend_type='client backend'"
            ).fetchone()[0]
            if not others:
                return
            time.sleep(0.05)
    raise AssertionError(f"{others} connections are still open")


@pytest.mark.parametrize("revoke", [end_lease, change_policy])
def test_a_running_script(build, revoke):
    task, args, _contract, _policy = build
    controller = ScopedBashController(*args)
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(execute, controller, "sleep 25; printf 'value = 44\\n' > calculator.py")
        scope = controller.scope
        receipt = stopped_by(revoke, controller, job, attempt=str(scope.attempt_id), epoch=scope.lease_epoch)
    assert receipt.outcome == "UNKNOWN" and rows(task) == [("UNKNOWN", None)]
    assert controller.last_failure_code in {"stale_lease", "controller_authority_denied"}  # Not a deadline.
    assert (controller.workspace / "calculator.py").read_text() == "value = 42\n"


@pytest.mark.parametrize("revoke", [end_lease, change_policy])
def test_a_running_registered_check(configured, revoke):
    task, args = configured
    script = args[6].script
    script.write_text("import time\ntime.sleep(9)\n")
    values = list(args)
    values[6] = replace(args[6], sha256=hashlib.sha256(script.read_bytes()).hexdigest())
    controller = RegisteredCheckController(*values)
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(controller.execute, controller.command.ref, controller.candidate_ref, threading.Event())
        scope = controller.scope
        receipt = stopped_by(revoke, controller, job, attempt=str(scope.attempt_id), epoch=scope.lease_epoch)
    assert receipt.outcome == "UNKNOWN" and rows(task) == [("UNKNOWN", None)]


@pytest.mark.parametrize("revoke", [end_lease, change_policy])
def test_a_running_build(admitted, revoke):
    task, controller = admitted

    class Waiting(NativeTransportFixture):
        def build_public(self, session, *, public_context, cancel=None, startup_only=False, before_launch=None):
            before_launch()
            assert cancel.wait(20)
            raise KernelDenied("stopped_as_told")

    adapter = Waiting(controller.workspace.parent.parent, controller)
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(run_build, task, controller, adapter)
        scope = controller.scope
        outcome = stopped_by(revoke, controller, job, attempt=str(scope.attempt_id), epoch=scope.lease_epoch)
    assert outcome.status in {"UNAVAILABLE", "CANCELLED"} and rows(task) == [("UNKNOWN", None)]


def test_a_running_search(admitted_search):
    f = admitted_search
    f.server["delay"] = 0.5
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(f.controller.search, query(f))
        with pytest.raises((SearchUnavailable, KernelDenied)):
            stopped_by(end_lease, f.controller, job, attempt=f.lease.attempt_id, epoch=f.lease.epoch)


@pytest.mark.parametrize("admitted_search", [FETCH], indirect=True)
def test_a_running_fetch(admitted_search, monkeypatch):
    def slow(_self, _target, _url, _cap, _deadline, cancel):
        assert cancel.wait(20)
        raise FetchDenied("cancelled")

    monkeypatch.setattr(PublicHttpsFetcher, "_one", slow)
    f = admitted_search
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(f.controller.collect, SecretStr("https://example.org/one"))
        with pytest.raises(KernelDenied):
            stopped_by(end_lease, f.controller, job, attempt=f.lease.attempt_id, epoch=f.lease.epoch)


# Nothing arrives from the database any more, but nothing is closed. The job must stop as soon as it did when every
# check connected anew, after the two seconds that the driver waits for a connection. In the middle of a check it waits
# for three.
MOMENTS = {"freeze_when_idle": 2.7, "freeze_at_commit": 3.7}


def stops_when_silent(relay, moment, cancel):
    time.sleep(0.5)  # Now the watchdog has its connection.
    setattr(relay, moment, True)
    while not relay.frozen:
        time.sleep(0.01)
    started = time.monotonic()
    try:
        return cancel.wait(20) and time.monotonic() - started < MOMENTS[moment]
    finally:
        setattr(relay, moment, False)
        relay.frozen = False


@pytest.mark.parametrize("moment", MOMENTS)
def test_a_build_stops_when_the_database_is_silent(admitted, moment):
    task, controller = admitted
    in_time = []  # Judged outside the job, because it turns every exception into an outcome.

    class Waiting(NativeTransportFixture):
        def build_public(self, session, *, public_context, cancel=None, startup_only=False, before_launch=None):
            before_launch()
            in_time.append(stops_when_silent(relay, moment, cancel))
            raise KernelDenied("stopped_as_told")

    with Relay(controller.dsn) as relay:
        controller.dsn = relay.url
        outcome = run_build(task, controller, Waiting(controller.workspace.parent.parent, controller))
    assert in_time == [True]
    assert outcome.status in {"UNAVAILABLE", "CANCELLED"} and rows(task) == [("UNKNOWN", None)]


@pytest.mark.parametrize("moment", MOMENTS)
def test_a_search_stops_when_the_database_is_silent(admitted_search, monkeypatch, moment):
    in_time = []

    def slow(_self, _query, _before_send, cancel):
        in_time.append(stops_when_silent(relay, moment, cancel))
        raise SearchUnavailable("cancelled")

    monkeypatch.setattr(LocalSearxngProvider, "search", slow)
    f = admitted_search
    with Relay(f.controller.dsn) as relay:
        f.controller.dsn = relay.url
        with pytest.raises(SearchUnavailable, match="cancelled"):
            f.controller.search(query(f))
    assert in_time == [True]


@pytest.mark.parametrize("moment", MOMENTS)
@pytest.mark.parametrize("admitted_search", [FETCH], indirect=True)
def test_a_fetch_stops_when_the_database_is_silent(admitted_search, monkeypatch, moment):
    in_time = []

    def slow(_self, _target, _url, _cap, _deadline, cancel):
        in_time.append(stops_when_silent(relay, moment, cancel))
        raise FetchDenied("cancelled")

    monkeypatch.setattr(PublicHttpsFetcher, "_one", slow)
    f = admitted_search
    with Relay(f.controller.dsn) as relay:
        f.controller.dsn = relay.url
        with pytest.raises(KernelDenied):
            f.controller.collect(SecretStr("https://example.org/one"))
    assert in_time == [True]


def test_the_job_itself_does_not_wait_for_a_silent_database_either(admitted_search, monkeypatch):
    f = admitted_search
    direct = f.controller.dsn
    monkeypatch.setattr(Answering, "patience", 1.0)
    with Relay(direct) as relay:
        f.controller.dsn = relay.url
        relay.freeze_at_commit = True
        started = time.monotonic()
        with pytest.raises(psycopg.OperationalError):
            f.controller.search(query(f))
        assert relay.frozen and time.monotonic() - started < 4
        relay.freeze_at_commit = relay.frozen = False


@pytest.mark.parametrize(
    "owner",
    [
        AdmittedSearch,
        AdmittedFetch,
        ScopedBashController,
        RegisteredCheckController,
        OwnerBuild,
        OwnerCollection,
        OwnerSynthesis,  # Planning a query uses the same one.
        OwnerResearchPolicy,
        MissionRunService,
    ],
)
def test_every_connection_of_a_job_has_its_limits(r1_database, owner):
    """The tests above show what the limits do, but not with every kind of job."""
    with owner.connect(SimpleNamespace(dsn=r1_database)) as connection:
        assert isinstance(connection, Answering) and connection.patience == 10
        if owner is not OwnerBuild:  # Its transactions are the owner's own.
            assert connection.execute("SHOW idle_in_transaction_session_timeout").fetchone() == ("10s",)


def test_every_check_gives_up_after_three_seconds(r1_database):
    job = SimpleNamespace(dsn=r1_database, connect=None, actor=None)
    for pool in (ScopedBashController.observations(job), _ReadAuthority(job, "check").observations):
        with closing(pool), pool.open() as connection:
            assert connection.patience == 3


def test_a_silent_job_does_not_hold_up_the_owner(admitted_search, monkeypatch):
    """Its check holds locks, and the database hears neither from it nor that it is gone."""
    f = admitted_search
    direct, options = f.controller.dsn, search._CONNECTION["options"]
    assert "idle_in_transaction_session_timeout=10000" in options
    monkeypatch.setitem(search._CONNECTION, "options", options.replace("=10000", "=1500"))
    with Relay(direct) as relay:
        f.controller.dsn = relay.url
        connection = f.controller.connect()
        f.controller._current(connection)
        relay.frozen = True
        started = time.monotonic()
        with psycopg.connect(direct) as owner:
            LeaseService().release(UnitOfWork(owner), f.controller.actor, f.lease.attempt_id, f.lease.epoch)
        assert 0.5 < time.monotonic() - started < 5
        relay.frozen = False
        connection.close()


def test_a_lost_connection_is_replaced_and_the_state_still_counts(build):
    from panestria.execution.scoped_bash import _EditAuthority

    _task, args, _contract, _policy = build
    controller = ScopedBashController(*args)
    permit = ToolPermit(
        controller.scope,
        "ab" * 32,
        controller.registry.sha256(),
        controller.workspace,
        controller.profile,
        time.monotonic() + 20,
    )
    with controller.connect() as connection:
        identity = InvocationService().prepare(
            UnitOfWork(connection), controller.actor, tool_binding(permit), "kept-connection", ttl_seconds=30
        )
    authority = _EditAuthority(controller, identity)
    try:
        authority.claim(permit)
        with database_work(controller.dsn) as work:
            for _ in range(5):
                authority.observe(permit)
            assert (work.connections, work.uses) == (1, 5)
            with psycopg.connect(controller.dsn) as owner:
                owner.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
                    " WHERE datname=current_database() AND pid<>pg_backend_pid()"
                )
            authority.observe(permit)
        end_lease(controller.dsn, controller.actor, str(controller.scope.attempt_id), controller.scope.lease_epoch)
        with pytest.raises(KernelDenied, match="stale_lease"):
            authority.observe(permit)
    finally:
        authority.observations.close()
