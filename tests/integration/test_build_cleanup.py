"""E29: a Build that has ended leaves one copy of the project, and nothing that is still needed is deleted.

Actual PostgreSQL, Docker and Git; the worker's transport and the certificates are fixtures.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import threading
import time
from dataclasses import replace
from uuid import uuid4

import pytest
from test_native_plan_execution import native_plan as native_plan  # noqa: F401
from test_native_plan_execution import prepared_plan as prepared_plan  # noqa: F401
from test_owner_build_cli import contract, git, invoke, prepare, submit
from test_owner_build_cli import owner_cli as owner_cli  # noqa: F401
from typer.testing import CliRunner

from panestria.brokers.harness.claude_build import ClaudeScopedBashAdapter
from panestria.cli.main import app
from panestria.config_build import load_build_settings
from panestria.execution import build_files as files
from panestria.execution.owner_build import OwnerBuild


def left(root) -> tuple[set[str], int]:
    """The commits that have a copy, and the number of folders of attempts."""
    return {path.name for path in (root / "bases").iterdir()} - {"lock"}, len(list((root / "workspaces").iterdir()))


def attempt(f, goal: str) -> str:
    with OwnerBuild(load_build_settings(f.config), f.dsn).connect() as c:
        return c.execute(
            "SELECT a.id::text FROM panestria.task_attempt a "
            "JOIN panestria.task t ON t.id=a.task_id WHERE t.goal_id=%s",
            (goal,),
        ).fetchone()[0]


def test_a_build_leaves_only_the_base_copy_and_can_still_be_reviewed_and_merged(owner_cli):  # noqa: F811
    f = owner_cli
    older = [f.root / name / "of an older version" for name in ("attempts", "plan-inventory", "plan-integration")]
    for folder in older:
        folder.mkdir(parents=True)
    document = contract(f, prepare(f))
    assert submit(f, document)["task_state"] == "WAITING_APPROVAL"
    assert left(f.root) == ({f.base}, 0)

    view = invoke(f, "status", document["goal_id"], "--diff")
    assert "+value = 43" in view["diff"] and all(check["verdict"] == "PASS" for check in view["checks"])
    approval = view["approval"]
    exact = (approval["approval_id"], approval["effect_digest"], str(approval["expected_version"]), "exact-test-owner")
    assert invoke(f, "approve", *exact)["task_state"] == "COMPLETED"

    f.base = git(f.bare, "rev-parse", "HEAD")
    f.transport.unavailable = True
    submit(f, contract(f, document["autonomy_profile_ref"]), expected=1)
    assert left(f.root)[0] == {f.base}  # The copy of the older commit is gone.
    assert all(folder.is_dir() for folder in older)


def test_work_without_a_candidate_stays_until_the_next_build_is_done(owner_cli):  # noqa: F811
    f = owner_cli
    ref = prepare(f)
    f.transport.unavailable = True
    for _ in range(2):
        document = contract(f, ref)
        submit(f, document, expected=1)
        assert [path.name for path in (f.root / "workspaces").iterdir()] == [attempt(f, document["goal_id"])]
    f.transport.unavailable = False
    assert submit(f, contract(f, ref))["task_state"] == "WAITING_APPROVAL"
    assert left(f.root) == ({f.base}, 0)


def move(connect, goal, project):
    with connect() as c:
        c.execute("SET LOCAL session_replication_role=replica")  # Its tasks and approvals stay behind.
        c.execute("UPDATE panestria.goal SET project_id=%s WHERE id=%s", (project, goal))


def test_what_may_still_be_in_use_is_kept(owner_cli, monkeypatch, request):  # noqa: F811
    f = owner_cli
    ref = prepare(f)
    monkeypatch.setattr(files, "_delete_unused", lambda *_: None)
    goals = []
    for _ in range(5):
        goals.append(contract(f, ref)["goal_id"])
        submit(f, {**contract(f, ref), "goal_id": goals[-1]})
    monkeypatch.undo()
    monkeypatch.setenv("PANESTRIA_DATABASE_URL", f.dsn)
    owner = OwnerBuild(load_build_settings(f.config), f.dsn)
    done, running, unknown, claimed, elsewhere = (attempt(f, goal) for goal in goals)
    unfinished_work, lost, cancelled, foreign = (str(uuid4()) for _ in range(4))
    for name in (unfinished_work, lost, cancelled, foreign):
        files.attempt_folder(f.root, name)
    leftover, other_commit = f.root / "bases" / str(uuid4()), f.root / "bases" / ("ab" * 20)
    for name in (leftover, other_commit, f.root / "bases/notes of the owner", f.root / "workspaces/notes of the owner"):
        name.mkdir()
    # Other tests back up this database and restore it, so the goal has to come back.
    request.addfinalizer(lambda: move(owner.connect, goals[-1], owner.actor.project_id))
    move(owner.connect, goals[-1], str(uuid4()))
    with owner.connect() as c:
        c.execute("SET LOCAL session_replication_role=replica")  # A trigger rightly refuses to change an ended worker.
        c.execute("UPDATE panestria.task_attempt SET status='RUNNING',finished_at=NULL WHERE id=%s", (running,))
        for state, identity in (("UNKNOWN", unknown), ("CLAIMED", claimed)):
            c.execute(
                "UPDATE panestria.worker_invocation SET state=%s,receipt_sha256=NULL,"
                "finished_at=CASE %s WHEN 'UNKNOWN' THEN finished_at END "
                "WHERE id=(SELECT id FROM panestria.worker_invocation WHERE attempt_id=%s LIMIT 1)",
                (state, state, identity),
            )
        # Attempts without evidence: one of the last Build that ended, and two of an earlier one.
        for number, (identity, status, of) in enumerate(
            ((unfinished_work, "FAILED", done), (lost, "LOST", running), (cancelled, "CANCELLED", running)), 7
        ):
            c.execute(
                "INSERT INTO panestria.task_attempt(id,task_id,attempt_number,lease_epoch,status,adapter,finished_at) "
                "SELECT %s,task_id,%s,%s,%s,adapter,'2020-01-01' FROM panestria.task_attempt WHERE id=%s",
                (identity, number, number, status, of),
            )
    kept = {running, unknown, claimed, elsewhere, unfinished_work, foreign, "notes of the owner"}
    everything = kept | {done, lost, cancelled}

    def after() -> set[str]:
        with files.build_files(owner.settings, owner.connect):
            pass
        return {path.name for path in (f.root / "workspaces").iterdir()}

    with (f.root / "files.lock").open("a") as other:
        fcntl.flock(other, fcntl.LOCK_SH)  # As another Build that is running.
        assert after() == everything and leftover.is_dir() and other_commit.is_dir()
    assert after() == kept
    assert {path.name for path in (f.root / "bases").iterdir()} == {f.base, "lock", "notes of the owner"}


def test_nothing_is_deleted_while_another_build_runs(owner_cli):  # noqa: F811
    f = owner_cli
    owner = OwnerBuild(load_build_settings(f.config), f.dsn)
    other_commit = f.root / "bases" / ("ab" * 20)
    seen = []

    def another_build_ends():
        other_commit.mkdir()
        with files.build_files(owner.settings, owner.connect):
            pass
        seen.append(other_commit.is_dir())

    f.transport.before = another_build_ends  # While the worker of the first one starts.
    submit(f, contract(f, prepare(f)))
    assert seen == [True] and left(f.root) == ({f.base}, 0)


def test_work_that_ended_while_this_build_ran_is_not_its_to_delete(owner_cli):  # noqa: F811
    """A plan and a Build in the background overlap. Work stays until a Build that began later has ended."""
    f = owner_cli
    ref = prepare(f)
    owner = OwnerBuild(load_build_settings(f.config), f.dsn)
    f.transport.unavailable = True
    with files.build_files(owner.settings, owner.connect):  # As the plan.
        lost = contract(f, ref)
        submit(f, lost, expected=1)
        f.transport.unavailable = False
        submit(f, contract(f, ref))  # The other Build ends after it.
    names = {path.name for path in (f.root / "workspaces").iterdir()}
    assert names == {attempt(f, lost["goal_id"])}
    submit(f, contract(f, ref))
    assert left(f.root) == ({f.base}, 0)


def test_the_locks_are_free_after_a_build_although_a_child_has_their_files_open(owner_cli):  # noqa: F811
    """As the server's readiness check, which is forked while a Build runs and goes on for as long as the server."""
    f = owner_cli
    children = []

    def fork():
        locks = {str(f.root / "files.lock"), str(f.root / "operation.lock")}
        numbers = [int(n) for n in os.listdir("/proc/self/fd") if os.path.exists(f"/proc/self/fd/{n}")]
        opened = [n for n in numbers if os.readlink(f"/proc/self/fd/{n}") in locks]
        assert len(opened) == 2
        children.append(subprocess.Popen(["sleep", "60"], pass_fds=opened))

    f.transport.before = fork
    ref = prepare(f)
    try:
        submit(f, contract(f, ref))
        f.transport.before = None
        for name in ("files.lock", "operation.lock"):
            with (f.root / name).open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        submit(f, contract(f, ref))
    finally:
        for child in children:
            child.kill()
            child.wait()
    assert len(children) == 1


def test_a_build_does_not_fail_when_its_files_cannot_be_deleted(owner_cli, monkeypatch):  # noqa: F811
    f = owner_cli

    stubborn, delete = f.root / "bases" / ("ab" * 20), files._delete_all

    def broken(folder):
        if folder == stubborn:
            raise OSError("synthetic")
        delete(folder)

    ref = prepare(f)
    files.base_copies(f.root)
    stubborn.mkdir()
    monkeypatch.setattr(files, "_delete_all", broken)
    assert submit(f, contract(f, ref))["task_state"] == "WAITING_APPROVAL"
    assert left(f.root) == ({f.base, stubborn.name}, 0)  # The rest went.
    monkeypatch.setattr(files, "_delete_unused", lambda *_: 1 / 0)
    assert submit(f, contract(f, ref))["task_state"] == "WAITING_APPROVAL"
    assert left(f.root) == ({f.base, stubborn.name}, 1)


def test_an_integration_that_is_refused_leaves_no_folder(owner_cli):  # noqa: F811
    f = owner_cli
    prepare(f)
    arguments = ["plan", "integrate", "--config", str(f.config), str(uuid4()), str(uuid4()), "1"]
    assert CliRunner().invoke(app, arguments).exit_code == 1
    assert list((f.root / "workspaces").iterdir()) == []


def test_a_plan_with_two_workers_leaves_only_the_base_copy(native_plan):  # noqa: F811
    owner, runner, plan, _ = native_plan
    result = runner.run(plan.plan_id, public_subscription_run=True)
    assert result["status"] == "WAITING_APPROVAL", result
    assert left(owner.settings.root) == ({plan_base(owner)}, 0)
    assert "notes/build.txt" in owner.status(plan.goal_id, diff=True)["diff"]


@pytest.mark.parametrize("both", [False, True], ids=["one", "both"])
def test_work_of_a_plan_without_a_candidate_stays_when_the_plan_ends(native_plan, monkeypatch, both):  # noqa: F811
    """Also if the other worker ends later, with a candidate or without."""
    owner, runner, plan, state = native_plan
    state["expected_workers"] = 1  # They do not wait for each other in the fixture.
    work = ClaudeScopedBashAdapter.build_public
    together = threading.Barrier(2)

    def ended() -> int:
        with owner.connect() as c:
            row = c.execute("SELECT count(*) FROM panestria.task_attempt WHERE finished_at IS NOT NULL").fetchone()
        return row[0]

    def worker(self, session, *, public_context, **options):
        first = json.loads(public_context)["assignment"]["paths"] == ["calculator.py"]
        together.wait(timeout=10)
        until = time.monotonic() + 20
        while not first and not ended() and time.monotonic() < until:
            time.sleep(0.02)
        observation = work(self, session, public_context=public_context, **options)
        if not (first or both):
            return observation
        process = replace(observation.process, status="UNAVAILABLE", reason="quota_unavailable")
        return replace(observation, process=process)

    monkeypatch.setattr(ClaudeScopedBashAdapter, "build_public", worker)
    runner.run(plan.plan_id, public_subscription_run=True)
    assert ended() == 2
    found = {file.read_text() for file in (owner.settings.root / "workspaces").rglob("work/**/*.*") if file.is_file()}
    assert "value = 43\n" in found and ("bounded Bash build\n" in found) is both


@pytest.mark.parametrize("fault", ["changed", "missing"])
def test_a_plan_never_works_with_a_changed_base_copy(native_plan, fault):  # noqa: F811
    owner, runner, plan, state = native_plan
    copy = owner.settings.root / "bases" / plan_base(owner) / "calculator.py"
    copy.unlink()
    if fault == "changed":
        copy.write_text("value = 44\n")
    result = runner.run(plan.plan_id, public_subscription_run=True)
    assert result["status"] == "WAITING_APPROVAL", result
    assert copy.read_text() == "value = 42\n"
    contents = {file["path"]: file["content"] for context in state["contexts"] for file in context["files"]}
    assert contents == {"calculator.py": "value = 42\n"}


def plan_base(owner) -> str:
    return git(owner.settings.repository, "rev-parse", "HEAD")
