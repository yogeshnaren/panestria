"""E29: a Build that has ended leaves one copy of the project, and nothing that is still needed is deleted.

Actual PostgreSQL, Docker and Git; the worker's transport and the certificates are fixtures.
"""

from __future__ import annotations

import fcntl
from uuid import uuid4

import pytest
from test_native_plan_execution import native_plan as native_plan  # noqa: F401
from test_native_plan_execution import prepared_plan as prepared_plan  # noqa: F401
from test_owner_build_cli import contract, git, invoke, prepare, submit
from test_owner_build_cli import owner_cli as owner_cli  # noqa: F401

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


def test_what_may_still_be_in_use_is_kept(owner_cli, monkeypatch):  # noqa: F811
    f = owner_cli
    ref = prepare(f)
    monkeypatch.setattr(files, "_delete_unused", lambda *_: None)
    goals = []
    for _ in range(4):
        goals.append(contract(f, ref)["goal_id"])
        submit(f, {**contract(f, ref), "goal_id": goals[-1]})
    monkeypatch.undo()
    monkeypatch.setenv("PANESTRIA_DATABASE_URL", f.dsn)
    owner = OwnerBuild(load_build_settings(f.config), f.dsn)
    done, running, unknown, claimed = (attempt(f, goal) for goal in goals)
    foreign = str(uuid4())
    files.attempt_folder(f.root, foreign)
    (f.root / "workspaces/notes of the owner").mkdir()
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
    everything = {done, running, unknown, claimed, foreign, "notes of the owner"}

    def after() -> set[str]:
        with files.build_files(owner.settings, owner.connect):
            pass
        return {path.name for path in (f.root / "workspaces").iterdir()}

    with (f.root / "files.lock").open("a") as other:
        fcntl.flock(other, fcntl.LOCK_SH)  # As another Build that is running.
        assert after() == everything
    assert after() == everything - {done}


def test_a_build_does_not_fail_when_its_files_cannot_be_deleted(owner_cli, monkeypatch):  # noqa: F811
    f = owner_cli

    def broken(_):
        raise OSError("synthetic")

    monkeypatch.setattr(files, "_delete", broken)
    assert submit(f, contract(f, prepare(f)))["task_state"] == "WAITING_APPROVAL"
    monkeypatch.undo()
    assert left(f.root) == ({f.base}, 1)


def test_a_plan_with_two_workers_leaves_only_the_base_copy(native_plan):  # noqa: F811
    owner, runner, plan, _ = native_plan
    result = runner.run(plan.plan_id, public_subscription_run=True)
    assert result["status"] == "WAITING_APPROVAL", result
    assert left(owner.settings.root) == ({plan_base(owner)}, 0)
    assert "notes/build.txt" in owner.status(plan.goal_id, diff=True)["diff"]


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
