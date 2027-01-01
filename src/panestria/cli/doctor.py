"""One command that finds what keeps Panestria from working."""

from __future__ import annotations

import json
from typing import Annotated

import typer

from panestria.ops.doctor import Check, examine, nothing_is_wrong, runs_without_model


def show(check: Check) -> None:
    """One line for the check. A second one says what to do."""
    typer.echo(f"{check.status:<9} {check.name:<10} {check.found}")
    if check.advice:
        typer.echo(f"{'':<9} {'':<10} {check.advice}")


def doctor_command(
    json_output: Annotated[bool, typer.Option("--json", help="Print one JSON object instead of text.")] = False,
) -> None:
    """Check whether Panestria can run on this computer, and say how to solve each problem. It changes nothing."""
    checks = examine()
    ready, without_model = nothing_is_wrong(checks), runs_without_model()
    if json_output:
        shown = [{"name": c.name, "status": c.status, "found": c.found, "advice": c.advice} for c in checks]
        typer.echo(json.dumps({"schema_version": 1, "ask_can_run": ready and not without_model, "checks": shown}))
    else:
        for check in checks:
            show(check)
        problems = sum(check.status == "PROBLEM" for check in checks)
        typer.echo("")
        if without_model:
            typer.echo("Panestria can run here, without Ask." if ready else f"Problems: {problems}.")
        else:
            typer.echo("Ask can run on this computer." if ready else f"Ask cannot run yet. Problems: {problems}.")
    raise typer.Exit(0 if ready else 1)
