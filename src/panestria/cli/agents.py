"""Get the agents of other vendors ready, such as Codex."""

from __future__ import annotations

import json
import sys
from enum import Enum
from pathlib import Path
from typing import Annotated

import typer

from panestria import installation
from panestria.execution import agent_programs
from panestria.execution.agent_launcher import AGENTS, PROGRAMS_FOLDER, ROOT_FOLDER
from panestria.kernel.errors import KernelDenied

agents_app = typer.Typer(no_args_is_help=True)


class Agent(str, Enum):
    codex = "codex"


@agents_app.callback()
def agents() -> None:
    """Get agents such as Codex ready. Panestria cannot start one yet."""


@agents_app.command("add")
def add_command(
    agent: Annotated[Agent, typer.Argument(help="Which one.")],
    installed: Annotated[
        Path | None,
        typer.Option("--from", help="The folder with its program, if Panestria does not find it by itself."),
    ] = None,
) -> None:
    """Take over the agent that you have installed: Panestria checks it and keeps a copy of its own.

    Your installed program, its settings and its sign-in stay as they are.
    """
    pin = AGENTS[agent.value]
    try:
        folder = installation.folder().resolve()
    except installation.NoFolder as error:
        typer.echo(json.dumps({"code": str(error)}), err=True)
        raise typer.Exit(2) from None
    programs = agent_programs.AgentPrograms(folder / ROOT_FOLDER / PROGRAMS_FOLDER)
    try:
        programs.prepare()
        if not programs.have(pin.files):  # Later, the owner may have a newer version.
            programs.keep(pin.files, agent_programs.folder_of(agent.value, installed))
    except KernelDenied as error:
        typer.echo(json.dumps({"code": error.code, "agent": agent.value, "tested_version": pin.version}), err=True)
        raise typer.Exit(2) from None
    programs.forget_others({sha256 for one in AGENTS.values() for sha256 in one.files.values()})
    if sys.stdout and sys.stdout.isatty():
        typer.echo(f"{agent.value.capitalize()} {pin.version} is tested with Panestria, which has its own copy now.")
        typer.echo("Panestria cannot start it yet.")
    else:
        typer.echo(json.dumps({"agent": agent.value, "version": pin.version}))
