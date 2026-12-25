"""R1 PostgreSQL is separate from the owner's R0 review database."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest

from migration_harness import create_template, migrated_copy
from panestria.contracts.model_manifest import MIN_MODEL_THREADS
from panestria.execution.native_plan import NativePlanRunner

ROOT = Path(__file__).resolve().parents[2]
R1_DSN_TEMPLATE = "postgresql://panestria_synthetic:placeholder-not-a-secret@127.0.0.1:{port}/panestria_synthetic"
IMAGE = "postgres@sha256:ca0bd484cb98bf4b24eb1010e73fb3fcbd6714d240fbc1a10eea5b7dbecb641d"


@pytest.fixture(scope="session")
def r1_database() -> Iterator[str]:
    name = f"panestria-r1-tests-{uuid4().hex[:12]}"
    created = subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            name,
            "--label",
            "panestria.purpose=r1-test",
            "--publish",
            # Docker assigns a free loopback port atomically; read it back below.
            "127.0.0.1::5432",
            "--env",
            "POSTGRES_USER=panestria_synthetic",
            "--env",
            "POSTGRES_PASSWORD=placeholder-not-a-secret",
            "--env",
            "POSTGRES_DB=panestria_synthetic",
            IMAGE,
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    try:
        assert created.returncode == 0, created.stderr
        published = subprocess.run(
            ["docker", "port", name, "5432/tcp"], text=True, capture_output=True, check=True
        ).stdout.splitlines()[0]
        dsn = R1_DSN_TEMPLATE.format(port=published.rsplit(":", 1)[1])
        # Restore tests address this exact container (docker exec pg_dump/psql).
        os.environ["R1_TEST_CONTAINER"] = name
        deadline = time.monotonic() + 60
        while True:
            try:
                with psycopg.connect(dsn, connect_timeout=1):
                    break
            except psycopg.OperationalError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.2)
        upgraded = subprocess.run(
            ["uv", "run", "--frozen", "alembic", "-c", "migrations/alembic.ini", "upgrade", "head"],
            cwd=ROOT,
            env={**os.environ, "PANESTRIA_DATABASE_URL": dsn},
            text=True,
            capture_output=True,
            check=False,
        )
        assert upgraded.returncode == 0, upgraded.stderr
        create_template(dsn)
        yield dsn
    finally:
        os.environ.pop("R1_TEST_CONTAINER", None)
        # Only remove the exact container created by this fixture. Anonymous volume included.
        subprocess.run(["docker", "rm", "--force", "--volumes", name], capture_output=True, check=False)


@pytest.fixture(autouse=True)
def results_of_builds_are_shown() -> Iterator[None]:
    """pytest shows the log of a test that fails. Most of them look only at the status, not at the reason."""
    run = NativePlanRunner.run

    def shown(self: NativePlanRunner, *args: Any, **options: Any) -> dict[str, Any]:
        result = run(self, *args, **options)
        logging.getLogger("panestria.tests").warning("The Build ended with %s", result)
        return result

    # Not with the fixture ``monkeypatch``: a test's own patches would then only be undone after its other fixtures.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(NativePlanRunner, "run", shown)
        yield


@pytest.fixture
def r1_task(r1_database: str) -> dict[str, str]:
    return _seed_r1_task(r1_database)


@pytest.fixture
def r1_migration_task(r1_database: str) -> Iterator[dict[str, str]]:
    """Old-schema roundtrips must not downgrade another test's retained audits."""
    with migrated_copy(r1_database, "lease_migration") as database:
        yield _seed_r1_task(database.dsn)


def _seed_r1_task(r1_database: str) -> dict[str, str]:
    ids = {key: str(uuid4()) for key in ("owner", "project", "goal", "contract", "task", "check")}
    ids["dsn"] = r1_database
    with psycopg.connect(r1_database) as c:
        c.execute("INSERT INTO panestria.principal(id,display_name) VALUES (%s,'synthetic R1 owner')", (ids["owner"],))
        c.execute("INSERT INTO panestria.project(id,owner_id) VALUES (%s,%s)", (ids["project"], ids["owner"]))
        c.execute(
            "INSERT INTO panestria.goal(id,owner_id,project_id,intent,status) VALUES (%s,%s,%s,'test','ACTIVE')",
            (ids["goal"], ids["owner"], ids["project"]),
        )
        c.execute(
            "INSERT INTO panestria.goal_contract(id,goal_id,version,body,sha256) VALUES (%s,%s,1,%s::jsonb,%s)",
            (
                ids["contract"],
                ids["goal"],
                json.dumps(
                    {
                        "autonomy_profile_ref": "test-policy-v1",
                        "budget": {"max_api_usd": "1.000000", "max_attempts_per_task": 3},
                    }
                ),
                "ab" * 32,
            ),
        )
        c.execute(
            "INSERT INTO panestria.task(id,goal_id,contract_id,name,state) VALUES (%s,%s,%s,'test','READY')",
            (ids["task"], ids["goal"], ids["contract"]),
        )
        c.execute(
            "INSERT INTO panestria.acceptance_check"
            " (id,contract_id,check_key,description,verifier_type,verifier_spec)"
            " VALUES (%s,%s,'test','test','artifact-exists',%s::jsonb)",
            (ids["check"], ids["contract"], json.dumps({"type": "artifact-exists"})),
        )
    return ids


@pytest.fixture(scope="session")
def offline_model(tmp_path_factory: pytest.TempPathFactory) -> Iterator[object]:
    from panestria.inference.runtime import ModelRuntime

    runtime = ModelRuntime(
        ROOT / ".panestria-runtime/models", tmp_path_factory.mktemp("model-socket"), gpu=True, threads=MIN_MODEL_THREADS
    )
    try:
        runtime.start()
        yield runtime
    finally:
        runtime.stop()


@pytest.fixture
def loads_early() -> None:
    """For tests of the early loading of the model."""


@pytest.fixture(autouse=True)
def _model_loads_with_the_first_question(request: pytest.FixtureRequest) -> Iterator[None]:
    """Most tests count what the model gets for a question, so they do without the server's head start."""
    with pytest.MonkeyPatch.context() as patch:
        if "loads_early" not in request.fixturenames:
            patch.setattr("panestria.api.routes.ask.AskApi.load_early", lambda _self: False)
        yield


@pytest.fixture(autouse=True)
def r1_evidence_metadata(request: pytest.FixtureRequest, record_property: pytest.RecordProperty) -> None:
    import hashlib

    names = {
        "test_aos_006.py",
        "test_aos_007.py",
        "test_aos_008.py",
        "test_aos_009.py",
        "test_aos_010.py",
        "test_native_profile.py",
        "test_sandbox_cancellation.py",
        "test_native_tool_gateway.py",
        "test_invocations.py",
        "test_build_invocation_fence.py",
        "test_claude_proposal.py",
        "test_proposal_demo.py",
        "test_scoped_bash.py",
        "test_admitted_native_build.py",
        "test_owner_build_cli.py",
        "test_native_plan_execution.py",
        "test_returned_build_release.py",
        "test_plan_revisions.py",
        "test_local_plan_native_bridge.py",
        "test_local_build_repair.py",
        "test_repair_draft_intents.py",
        "test_build_progress.py",
        "test_search_admission.py",
        "test_research_brief.py",
        "test_research_synthesis.py",
        "test_research_review.py",
        "test_research_synthesis_live.py",
        "test_fetch_admission.py",
        "test_shared_research_runtime.py",
        "test_research_submission.py",
        "test_owner_research_collection.py",
        "test_owner_research_policy.py",
        "test_aos_011.py",
        "test_aos_012.py",
        "test_aos_014.py",
        "test_aos_015.py",
        "test_aos_016.py",
        "test_aos_017.py",
        "test_aos_018.py",
        "test_aos_027a.py",
        "test_build_evidence.py",
        "test_approval_revocation.py",
        "test_build_snapshot.py",
        "test_memory_context.py",
        "test_profile_style.py",
        "test_profile_style_terminal.py",
        "test_profile_ask_terminal.py",
        "test_profile_keys_live.py",
        "test_profile_runtime_live.py",
        "test_profile_service.py",
        "test_local_provider.py",
        "test_local_benchmark.py",
        "test_model_runtime.py",
        "test_ask_kernel.py",
        "test_ask_api.py",
        "test_ask_cli.py",
        "test_ask_tui.py",
        "test_ask_tui_live.py",
        "test_build_tui.py",
        "test_background_queue.py",
        "test_research_query_plan.py",
        "test_background_account.py",
        "test_background_run.py",
        "test_background_selection.py",
        "test_background_controller.py",
        "test_project_activity.py",
        "test_activity_event_timeline.py",
        "test_project_activity_tui.py",
        "test_background_owner_journey.py",
        "test_offline_build_reference.py",
        "test_build_storage_admission.py",
        "test_build_runtime_metrics.py",
        "test_local_init.py",
        "test_resource_admission.py",
        "test_telemetry.py",
        "test_memory_api.py",
        "test_memory_review.py",
        "test_memory_restore.py",
        "test_primary_lease.py",
        "test_sandboxed_verifier.py",
        "test_protected_merge.py",
    }
    path = Path(str(request.node.path))
    if path.name not in names:
        return
    candidate = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    dirty = subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT, text=True)
    fixture_bytes = path.read_bytes() + (ROOT / "uv.lock").read_bytes()
    if path.name in {"test_aos_027a.py", "test_build_evidence.py", "test_approval_revocation.py"}:
        fixture_bytes += path.with_name("build_support.py").read_bytes()
    if path.name == "test_approval_revocation.py":
        fixture_bytes += path.with_name("test_aos_027a.py").read_bytes()
    if path.name == "test_scoped_bash.py":
        fixture_bytes += path.with_name("test_registered_check_authority.py").read_bytes()
    if path.name == "test_admitted_native_build.py":
        fixture_bytes += path.with_name("test_scoped_bash.py").read_bytes()
        fixture_bytes += path.with_name("test_registered_check_authority.py").read_bytes()
    fingerprint = hashlib.sha256(fixture_bytes).hexdigest()
    record_property("candidate_commit", candidate)
    record_property("fixture_digest", fingerprint)
    record_property("worktree_state", "dirty" if dirty.strip() else "clean")
    record_property("lane", "live" if request.node.get_closest_marker("live") else "integration")
