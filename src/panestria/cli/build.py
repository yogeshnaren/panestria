"""Explicit local owner submission and exact review of PUBLIC native Build work."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID

import typer

from panestria.config import Settings
from panestria.config_build import BuildSettings, _directory, load_build_settings
from panestria.config_local import read_private
from panestria.execution.owner_build import OwnerBuild
from panestria.kernel.build import BuildEvidenceStore
from panestria.kernel.errors import KernelDenied
from panestria.sandbox.profiles import DEFAULT_WORKSPACE_BYTES
from panestria.sandbox.runner import FREE_DISK_BYTES

# Reasons that the owner can do something about, said in plain words beside the result.
_EXPLANATIONS = {
    "scoped_gateway_disk_space_low": "The worker was stopped because this computer's disk is nearly full: less than "
    f"{FREE_DISK_BYTES // 1024**2} MiB were free. Free some disk space before the next Build.",
    "scoped_gateway_workspace_quota_exceeded": "The worker was stopped because its working folder became too large: "
    f"the files and folders in it may take {DEFAULT_WORKSPACE_BYTES // 1024**3} GiB together. "
    "Ask for a change that needs less space.",
}

build_app = typer.Typer(no_args_is_help=True)
Config = Annotated[Path, typer.Option("--config")]


@build_app.command("tui")
def terminal_review(config: Config, goal_id: Annotated[str | None, typer.Argument()] = None) -> None:
    """Browse existing PUBLIC Builds, or review one goal with exact merge/cancel decisions."""
    from panestria.cli.build_tui import build_tui

    build_tui(config, goal_id)


def _service(config: Path) -> OwnerBuild:
    settings = load_build_settings(config)
    url = Settings(database_url=os.environ.get("PANESTRIA_DATABASE_URL", "")).validate_profile().database_url
    return OwnerBuild(settings, url.get_secret_value())


def _finish(operation: Callable[[], dict[str, Any]]) -> None:
    try:
        result = operation()
    except KeyboardInterrupt:
        typer.echo(json.dumps({"status": "UNAVAILABLE", "reason": "owner_build_interrupted_check_status"}))
        raise typer.Exit(130) from None
    except KernelDenied as exc:
        typer.echo(json.dumps({"status": "UNAVAILABLE", "reason": exc.code}))
        raise typer.Exit(1) from None
    except Exception:
        # Never echo config, database DSN, contract contents or native output.
        typer.echo(json.dumps({"status": "UNAVAILABLE", "reason": "owner_build_not_confirmed_check_status"}))
        raise typer.Exit(1) from None
    typer.echo(json.dumps(result, sort_keys=True))
    # A Build has one reason, and a plan has one for each worker.
    reasons = [result.get("reason"), *(seen.get("reason") for seen in result.get("worker_observations", ()))]
    for reason, explanation in _EXPLANATIONS.items():
        if reason in reasons:
            typer.echo(explanation, err=True)
    if result.get("status") in {"FAILED", "UNAVAILABLE", "CANCELLED"}:
        raise typer.Exit(1)


@build_app.command("prepare-policy")
def prepare_policy(config: Config, allow_public_native_build: bool = False) -> None:
    """Show a pending PUBLIC Build policy; do not approve it or call a model."""
    if not allow_public_native_build:
        raise typer.BadParameter("--allow-public-native-build is required")
    _finish(lambda: _service(config).prepare_policy())


@build_app.command("confirm-policy")
def confirm_policy(config: Config, review_id: str, effect_digest: str) -> None:
    """Approve the exact previously displayed policy digest as the local owner."""
    _finish(lambda: _service(config).confirm_policy(review_id, effect_digest))


@build_app.command("submit")
def submit(
    config: Config,
    contract: Annotated[Path, typer.Option("--contract")],
    selected_path: Annotated[list[str], typer.Option("--select")],
    expected_base: Annotated[str, typer.Option("--expected-base")],
    idempotency_key: Annotated[str, typer.Option("--idempotency-key")],
    public_subscription_run: bool = False,
) -> None:
    """Run one admitted PUBLIC Build and stop at independent review."""

    def run() -> dict[str, Any]:
        if public_subscription_run is not True:
            raise ValueError("explicit_public_build_intent_required")
        document = json.loads(read_private(contract, 64 * 1024))
        if not isinstance(document, dict):
            raise ValueError("invalid_build_contract")
        return _service(config).submit(
            document, tuple(selected_path), expected_base, idempotency_key, public_subscription_run=True
        )

    _finish(run)


@build_app.command("goals")
def goals(config: Config) -> None:
    """List up to 32 recent PUBLIC Builds in the configured owner/project."""
    _finish(lambda: _service(config).goals())


@build_app.command("storage-preview")
def storage_preview(config: Config) -> None:
    """Read the selected opt-in Build storage policy without starting work."""
    from panestria.execution.build_storage import build_storage_admission

    _finish(lambda: build_storage_admission(_service(config).settings) or {"status": "NOT_ENABLED"})


@build_app.command("status")
def status(config: Config, goal_id: str, diff: bool = False) -> None:
    """Inspect canonical state, exact approval, independent checks and optional diff."""
    _finish(lambda: _service(config).status(goal_id, diff=diff))


@build_app.command("capture-reference")
def capture_reference(config: Config, goal_id: str) -> None:
    """Explicitly retain a confirmed PUBLIC Build result for local reference, not training."""
    _finish(lambda: _service(config).capture_reference(goal_id))


@build_app.command("reference")
def show_reference(
    config: Config,
    reference_sha256: str,
    diff: bool = False,
    input_invocation: Annotated[UUID | None, typer.Option("--input")] = None,
) -> None:
    """Inspect integrity-checked historical metadata offline without a database connection."""
    from panestria.execution.offline_build import read_reference

    def read() -> dict[str, Any]:
        settings = BuildSettings.model_validate_json(read_private(config, 16 * 1024))
        _directory(settings.root)
        manifest = read_reference(settings.root, str(settings.owner_id), str(settings.project_id), reference_sha256)
        result = manifest.model_dump(mode="json")
        if diff:
            store = BuildEvidenceStore(settings.root / "offline-results/blobs")
            result["diff"] = b"".join(store.read_blob(sha) for sha in manifest.parts["diff"].chunks).decode()
        if input_invocation is not None:
            selected = next((i for i in manifest.invocations if i.invocation_id == input_invocation), None)
            if selected is None or selected.selected_context_part is None:
                raise KernelDenied("offline_context_not_retained")
            store = BuildEvidenceStore(settings.root / "offline-results/blobs")
            part = manifest.parts[selected.selected_context_part]
            result["selected_context"] = {
                "invocation_id": str(input_invocation),
                "scope": "SELECTED_PUBLIC_CONTEXT_NOT_ALL_MODEL_TRAFFIC",
                "sha256": part.sha256,
                "size_bytes": part.size_bytes,
                "payload": json.loads(b"".join(store.read_blob(sha) for sha in part.chunks)),
            }
        return result

    _finish(read)


def _recall(config: Path) -> Any:
    from panestria.execution.offline_build_recall import OfflineBuildRecall

    # Historical recall must not initialize certificates, Git, native auth or a
    # model merely to read a copied archive and review local memory consent.
    settings = BuildSettings.model_validate_json(read_private(config, 16 * 1024))
    url = Settings(database_url=os.environ.get("PANESTRIA_DATABASE_URL", "")).validate_profile().database_url
    return OfflineBuildRecall(settings, url.get_secret_value())


@build_app.command("prepare-recall")
def prepare_recall(config: Config, reference_sha256: str, retain_days: int = 30) -> None:
    """Preview a bounded confirmed-result note for separate local-memory consent."""
    _finish(lambda: _recall(config).prepare(reference_sha256, retain_days=retain_days))


@build_app.command("remember-reference")
def remember_reference(
    config: Config,
    reference_sha256: str,
    review_sha256: str,
    retain_days: int = 30,
    accept_local_recall: bool = False,
) -> None:
    """Confirm exact local recall; no training, inference or task authority."""
    _finish(
        lambda: _recall(config).remember(
            reference_sha256, review_sha256, retain_days=retain_days, accept_local_recall=accept_local_recall
        )
    )


@build_app.command("suppress-recall")
def suppress_recall(
    config: Config,
    reference_sha256: str,
    item_id: str,
    expected_version: int,
    confirm_local_suppression: bool = False,
) -> None:
    """Stop future recall without deleting archive, memory history or storage."""
    _finish(
        lambda: _recall(config).suppress(reference_sha256, item_id, expected_version, confirm=confirm_local_suppression)
    )


@build_app.command("metrics")
def metrics(config: Config, goal_id: str) -> None:
    """Explicitly save a private derived runtime snapshot for a canonical Build goal."""
    _finish(lambda: _service(config).capture_metrics(goal_id))


@build_app.command("progress")
def progress(config: Config, goal_id: str) -> None:
    """Inspect canonical plan progress using the existing owner Build configuration."""
    _finish(lambda: _service(config).progress(goal_id))


@build_app.command("approve")
def approve(config: Config, approval_id: str, effect_digest: str, expected_version: int, idempotency_key: str) -> None:
    """Approve an exact candidate and dispatch its protected, revalidated Git CAS."""
    _finish(lambda: _service(config).approve(approval_id, effect_digest, expected_version, idempotency_key))


@build_app.command("cancel")
def cancel(config: Config, goal_id: str, expected_version: int) -> None:
    """Revoke current execution using the task version from status."""
    _finish(lambda: _service(config).cancel(goal_id, expected_version))
