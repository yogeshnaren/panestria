"""``panestria explain``: what a code means, and what to do."""

from __future__ import annotations

import json

import typer

from panestria.explanations import EXPLANATIONS, explain


def explain_command(
    code: str = typer.Argument(None, help="A code such as model_busy. Without it, all of them are listed."),
) -> None:
    """Say in plain words what a code means that Panestria has shown, and what to do."""
    if code is None:
        for name in sorted(EXPLANATIONS):
            typer.echo(f"{name}\n    {EXPLANATIONS[name]}")
        return
    sentence = explain(code.strip().strip('"').lower())
    if sentence is None:
        typer.echo(json.dumps({"code": "code_without_explanation"}), err=True)
        raise typer.Exit(1)
    typer.echo(sentence)
