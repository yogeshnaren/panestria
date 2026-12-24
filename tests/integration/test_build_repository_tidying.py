"""E33: both kinds of Builds tidy their repository at the end, and never one that they refused.

Actual PostgreSQL, Docker and Git; the worker's transport and the certificates are fixtures.
"""

from __future__ import annotations

import pytest
from test_native_plan_execution import native_plan as native_plan  # noqa: F401
from test_native_plan_execution import prepared_plan as prepared_plan  # noqa: F401
from test_owner_build_cli import contract, git, invoke, prepare, submit
from test_owner_build_cli import owner_cli as owner_cli  # noqa: F401

from panestria.verification import repository as build_repository


@pytest.fixture(autouse=True)
def few_objects_are_many(monkeypatch):
    monkeypatch.setattr(build_repository, "MANY_OBJECTS", 1)


def single(repository) -> int:
    return int(git(repository, "count-objects").split()[0])


def test_a_build_packs_its_repository_and_can_then_be_merged(owner_cli):  # noqa: F811
    f = owner_cli
    document = contract(f, prepare(f))
    assert submit(f, document)["task_state"] == "WAITING_APPROVAL"
    assert single(f.bare) == 0
    git(f.bare, "gc", "--quiet", "--prune=now")
    view = invoke(f, "status", document["goal_id"], "--diff")
    assert "+value = 43" in view["diff"]
    approval = view["approval"]
    exact = (approval["approval_id"], approval["effect_digest"], str(approval["expected_version"]), "exact-test-owner")
    assert invoke(f, "approve", *exact)["task_state"] == "COMPLETED"
    assert git(f.bare, "rev-parse", "HEAD") == view["candidate_commit"]


def test_a_plan_packs_its_repository(native_plan):  # noqa: F811
    owner, runner, plan, _ = native_plan
    assert runner.run(plan.plan_id, public_subscription_run=True)["status"] == "WAITING_APPROVAL"
    assert single(owner.settings.repository) == 0
    assert "notes/build.txt" in owner.status(plan.goal_id, diff=True)["diff"]


def test_a_repository_that_a_build_refuses_is_not_changed(owner_cli, tmp_path):  # noqa: F811
    f = owner_cli
    document = contract(f, prepare(f))
    elsewhere = tmp_path / "of somebody else.git"
    f.bare.rename(elsewhere)
    f.bare.symlink_to(elsewhere)
    before = {path for path in elsewhere.rglob("*")}
    assert submit(f, document, expected=1)["status"] == "UNAVAILABLE"
    assert {path for path in elsewhere.rglob("*")} == before and single(elsewhere) > 0
