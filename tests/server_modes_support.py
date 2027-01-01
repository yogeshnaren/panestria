"""Every product server mode, assembled by the same public builder its server uses.

``SERVER_MODES`` is the list that the golden surface test pins and that the
request tests go through, so a new mode or route is covered by both at once.
Nothing here starts a server, a model or a worker. The database is only a URL.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from fastapi import FastAPI

from panestria.api.activity_server import build_activity_app
from panestria.api.app import build_app
from panestria.api.auth import GoalApi
from panestria.api.local_server import build_local_app
from panestria.api.mission_web import mount_mission_control
from panestria.api.owner import owner_profile
from panestria.api.routes.profiles import ProfileApi
from panestria.api.serve import goal_profile
from panestria.api.sessions import AcceptScopes
from panestria.config import Settings
from panestria.config_activity import ActivitySettings
from panestria.config_local import LocalApplicationSettings
from panestria.config_phone import PhoneSettings
from panestria.contracts.plan_run import PlanRunView
from panestria.execution.agent_copies import Project
from panestria.execution.research_intake import ResearchIntakeService
from panestria.kernel.errors import KernelDenied
from panestria.kernel.goals import Actor
from panestria.kernel.local_setup import offline_policy
from panestria.kernel.plan_run import PlanRunStore
from panestria.memory.keys import KeyStoreUnavailable, ProfileKeyHandle
from panestria.memory.vault import ProfileVault

TOKEN = "synthetic-loopback-token"
# Fixed, never-read paths: they feed scope digests, so they must not vary per run.
FIXED = Path("/nonexistent/panestria-golden")
RESEARCH_TEMPLATE = hashlib.sha256(b"golden-research").hexdigest()


@dataclass(frozen=True)
class Env:
    dsn: str
    owner: str
    project: str
    activity: ActivitySettings
    local: LocalApplicationSettings
    phone: PhoneSettings
    assets: Path
    review_root: Path
    evidence: Path
    research_intake: Path


class _StubRun:
    """Stands in for MissionRunService, which loads an owner's Build configuration."""

    def __init__(self, path: Path, actor: object, dsn: str) -> None:
        del path, actor, dsn
        self.settings = SimpleNamespace(root=_StubRun.root)
        self.configuration = hashlib.sha256(b"golden-build-run").hexdigest()
        self.store = PlanRunStore()

    root: Path = FIXED

    def start(self) -> None:
        pass

    def observe(self, view: PlanRunView) -> PlanRunView:
        return view

    def wake(self, plan_id: str, request_id: str) -> None:
        raise AssertionError("no test may start a Build")

    def signal_cancel(self, plan_id: str) -> None:
        pass

    def close(self) -> None:
        pass


class _StubResearch(ResearchIntakeService):
    """The real service, but its template hash does not depend on the folder of this run."""

    def __init__(self, path: Path, actor: Actor) -> None:
        super().__init__(path, actor)
        self.view = self.view.model_copy(update={"template_sha256": RESEARCH_TEMPLATE})


class _NoAgents:
    """A computer on which no agent can be used."""

    def version(self, agent: str) -> str:
        raise KernelDenied("agent_unavailable")

    def project(self, folder: str) -> Project:
        return Project(folder, None)

    def launch(self, run: object, agent: str) -> Any:
        raise AssertionError("no test may start an agent")

    def gone(self, run: object) -> bool:
        return False

    def left(self) -> list[Any]:
        return []

    def files(self, thread_id: str) -> None:
        return None

    def delete_files(self, thread_id: str) -> None:
        raise AssertionError("no test may delete files")

    def changes(self, thread_id: str, folder: str) -> Any:
        raise AssertionError("no test may look at changes")

    def take_changes(self, thread_id: str, folder: str, tree: str, message: str) -> Any:
        raise AssertionError("no test may take changes")


class _NoKeys:
    """A profile key store that holds nothing."""

    def load(self, handle: ProfileKeyHandle) -> Any:
        raise KeyStoreUnavailable("key_handle_missing")


def policy_ref(owner: str, project: str) -> str:
    """The policy that ``panestria local init`` gives a project."""
    return f"project-policy:1:{offline_policy(Actor(owner, project)).sha256()}"


def public_contract(owner: str, project: str, goal_id: str) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "goal_id": goal_id,
        "contract_version": 1,
        "owner_id": owner,
        "project_id": project,
        "intent": "synthetic",
        "privacy_class": "PUBLIC",
        "trust_profile_id": "SYNTHETIC_DEV",
        "autonomy_profile_ref": policy_ref(owner, project),
        "constraints": {
            "allowed_paths": ["brief"],
            "forbidden_paths": [".git/**"],
            "permitted_capabilities": ["public-search"],
            "cloud_egress": "deny",
        },
        "budget": {"max_attempts_per_task": 1, "max_wall_seconds": 60, "max_api_usd": "0"},
        "acceptance": [
            {
                "id": "AC-001",
                "description": "synthetic",
                "required": True,
                "evidence": {"required": True, "kind": "file"},
                "verifier": {"type": "artifact-exists", "artifact_ref": "brief", "expected_sha256": "ab" * 32},
            }
        ],
        "non_goals": [],
    }


def server_modes_env(root: Path, monkeypatch: pytest.MonkeyPatch, *, dsn: str, owner: str, project: str) -> Env:
    """Settings for every mode below ``root``, all for one owner, project and database."""
    assets = root / "assets"
    assets.mkdir(mode=0o700)
    (assets / "index.html").write_bytes(b'<!doctype html><div id="root"></div>')
    (assets / "mission.js").write_bytes(b"/* golden */")
    (assets / "mission.css").write_bytes(b"/* golden */")
    review_root = root / "review"
    (review_root / "reports").mkdir(parents=True, mode=0o700)
    review_root.chmod(0o700)
    evidence = root / "evidence"
    evidence.mkdir(mode=0o700)
    _StubRun.root = review_root
    monkeypatch.setattr("panestria.execution.mission_run.MissionRunService", _StubRun)
    monkeypatch.setattr("panestria.api.routes.mission_run.MissionRunService", _StubRun)
    monkeypatch.setattr("panestria.execution.research_intake.ResearchIntakeService", _StubResearch)
    research = root / "research"
    research.mkdir(mode=0o700)
    template = public_contract(owner, project, "00000000-0000-4000-8000-0000000000fe")
    settings = {"schema_version": 1, "root": str(research), "contract_template": template, "limits": {}}
    research_intake = root / "research.json"
    research_intake.write_text(json.dumps(settings))
    research_intake.chmod(0o600)
    # The phone scope digests the certificate bytes; the file itself is never served here.
    monkeypatch.setattr("panestria.api.phone.read_private", lambda path, limit: b"golden-certificate")
    common: dict[str, Any] = {"schema_version": 1, "owner_id": UUID(owner), "project_id": UUID(project)}
    return Env(
        dsn=dsn,
        owner=owner,
        project=project,
        activity=ActivitySettings(**common, bind_port=8769, token_file=FIXED / "activity.token"),
        local=LocalApplicationSettings(
            **common,
            bind_port=8766,
            token_file=FIXED / "local.token",
            model_cache=FIXED / "models",
            runtime_directory=FIXED / "run",
        ),
        phone=PhoneSettings(
            **common,
            bind_port=8443,
            token_file=FIXED / "activity.token",
            enabled=True,
            bind_address="10.0.0.1",
            allowed_clients=("10.0.0.2",),
            certificate_file=FIXED / "phone.crt",
            key_file=FIXED / "phone.key",
        ),
        assets=assets,
        review_root=review_root,
        evidence=evidence,
        research_intake=research_intake,
    )


def _settings(env: Env) -> Any:
    return Settings(database_url=env.dsn).validate_profile()


def _goal_api(env: Env) -> FastAPI:
    # As ``python -m panestria.api.serve`` assembles it.
    return build_app(goal_profile(_settings(env), GoalApi(TOKEN, env.owner, env.project, env.dsn), FIXED / "sandbox"))


def _mission(**modes: Any) -> Callable[[Env], FastAPI]:
    """As ``panestria mission-control serve`` assembles it; a callable mode value takes the env."""

    def build(env: Env) -> FastAPI:
        storage = FIXED / "storage.json" if modes.get("storage_mode") else None
        app = build_activity_app(env.activity, _settings(env), TOKEN, storage_config=storage)
        selected = {key: value(env) if callable(value) else value for key, value in modes.items()}
        mount_mission_control(app, env.activity, TOKEN, env.assets, **selected)
        return app

    return build


def _phone(**changes: Any) -> Callable[[Env], FastAPI]:
    from panestria.api.phone import build_phone_app

    return lambda env: build_phone_app(env.phone.model_copy(update=changes), _settings(env), TOKEN, env.assets)


def _profiles_api() -> ProfileApi:
    return ProfileApi(ProfileVault(_NoKeys(), enabled=True))


SERVER_MODES: dict[str, Callable[[Env], FastAPI]] = {
    "goal-api": _goal_api,
    "ask-web": lambda env: build_local_app(env.local, _settings(env), TOKEN),
    "ask-profiles": lambda env: build_local_app(env.local, _settings(env), TOKEN, profiles=_profiles_api()),
    "ask-mission": lambda env: build_local_app(env.local, _settings(env), TOKEN, mission_assets=env.assets),
    "activity": lambda env: build_activity_app(env.activity, _settings(env), TOKEN),
    "activity-storage": lambda env: build_activity_app(
        env.activity, _settings(env), TOKEN, storage_config=FIXED / "storage.json"
    ),
    "connection-reviews": lambda env: build_activity_app(env.activity, _settings(env), TOKEN, connection_reviews=True),
    "mission": _mission(),
    "mission-evidence": _mission(build_evidence_store=lambda env: env.evidence),
    "mission-review": _mission(build_review_root=lambda env: env.review_root),
    "mission-research": _mission(research_intake=lambda env: env.research_intake),
    "mission-build-intake": _mission(build_intake=True),
    "mission-plan-review": _mission(build_plan_review=True),
    "mission-build-run": _mission(build_run=FIXED / "build.json"),
    "mission-storage": _mission(storage_mode=True),
    "phone": _phone(),
    "phone-agents": _phone(agents=True),
    "owner": lambda env: build_app(
        owner_profile(env.local, _settings(env), TOKEN, env.assets, build_run=FIXED / "build.json")
    ),
    "owner-agents": lambda env: build_app(
        owner_profile(env.local, _settings(env), TOKEN, env.assets, launcher=_NoAgents())
    ),
}


def mode_origin(name: str, env: Env) -> str:
    if name.startswith("phone"):
        return env.phone.origin
    if name.startswith("ask-") or name.startswith("owner"):
        return env.local.origin
    return env.activity.origin


def _accepted(dependencies: list[Any] | None) -> tuple[str, ...]:
    return tuple(
        scope
        for dependency in dependencies or []
        if isinstance(getattr(dependency, "dependency", None), AcceptScopes)
        for scope in dependency.dependency.scopes
    )


def flat_routes(routes: list[Any], prefix: str = "", scopes: tuple[str, ...] = ()) -> list[str]:
    """Flatten included routers (FastAPI keeps them nested) in matching order, with accepted session scopes."""
    found = []
    for route in routes:
        original = getattr(route, "original_router", None)
        if original is not None:
            context = route.include_context
            found += [
                f"{entry} [router-hidden]" if not context.include_in_schema else entry
                for entry in flat_routes(
                    original.routes, prefix + context.prefix, scopes + _accepted(context.dependencies)
                )
            ]
            continue
        methods = ",".join(sorted(getattr(route, "methods", None) or [])) or "-"
        hidden = "" if getattr(route, "include_in_schema", True) else " [hidden]"
        accepted = scopes + _accepted(getattr(route, "dependencies", None))
        scoped = " {" + ",".join(accepted) + "}" if accepted else ""
        found.append(f"{methods} {prefix}{getattr(route, 'path', type(route).__name__)}{scoped}{hidden}")
    return found
