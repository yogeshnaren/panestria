"""Get the agents of other vendors ready, such as Codex."""

from __future__ import annotations

import json
import sys
from enum import Enum
from pathlib import Path
from typing import Annotated

import typer

from panestria import failure_log, installation
from panestria.contracts.threads import SignInPage
from panestria.execution import agent_programs
from panestria.execution.agent_launcher import AGENTS, PROGRAMS_FOLDER, ROOT_FOLDER
from panestria.execution.agent_sign_in import AgentSignIn
from panestria.kernel.errors import KernelDenied

agents_app = typer.Typer(no_args_is_help=True)
_TRIED = ("agent_sign_in_failed", "agent_sign_in_not_offered")  # Everything was there, and the answer was no.

_NO_TESTED_ONE = ("agent_program_not_tested", "agent_program_not_installed")


class Agent(str, Enum):
    codex = "codex"


@agents_app.callback()
def agents() -> None:
    """Get agents such as Codex ready. `panestria serve` runs them."""


@agents_app.command("add")
def add_command(
    agent: Annotated[Agent, typer.Argument(help="Which one.")],
    installed: Annotated[
        Path | None,
        typer.Option("--from", help="The folder with its program, if Panestria does not find it by itself."),
    ] = None,
) -> None:
    """Take over the agent that you have installed: Panestria checks it and keeps a copy of its own.

    Do it again after an update of the agent. If Panestria is not tested with the new version yet, it goes on with
    the copy that it has.

    Your installed program, its settings and its sign-in stay as they are.
    """
    versions, not_taken = AGENTS[agent.value].versions, None
    programs = agent_programs.AgentPrograms(_root() / PROGRAMS_FOLDER)
    try:
        programs.prepare()
        try:
            version = programs.keep(versions, agent_programs.folder_of(agent.value, installed))
        except KernelDenied as error:
            if error.code not in _NO_TESTED_ONE or (had := programs.newest(versions)) is None:
                raise
            version, not_taken = had, error.code
    except KernelDenied as error:
        typer.echo(json.dumps({"code": error.code, "agent": agent.value, "tested_versions": [*versions]}), err=True)
        raise typer.Exit(2) from None
    others = {sha256 for kind, one in AGENTS.items() if kind != agent.value for sha256 in _all(one.versions)}
    programs.forget_others(others | set(versions[version].values()))
    if _for_a_person():
        typer.echo(f"{agent.value.capitalize()} {version} is tested with Panestria, which has its own copy now.")
        if not_taken == "agent_program_not_tested":
            typer.echo("That is the copy from before. What you have installed is not a tested version.")
        elif not_taken:
            typer.echo("That is the copy from before. No complete program was found to take over.")
        typer.echo(f"Next, if you are not signed in to it here yet: panestria agents sign-in {agent.value}")
    else:
        said = {"agent": agent.value, "version": version}
        typer.echo(json.dumps(said | ({"not_taken": not_taken} if not_taken else {})))


@agents_app.command("sign-in")
def sign_in_command(agent: Annotated[Agent, typer.Argument(help="To which one.")]) -> None:
    """Sign in to an agent for Panestria, with your account and in your own browser.

    Panestria never sees your password. The agent that you use without Panestria stays signed in as it is.
    """

    def show(offer: SignInPage) -> None:
        if _for_a_person():
            typer.echo(f"1. Open this page and sign in:  {offer.page}")
            typer.echo(f"2. Type this code there:         {offer.code}")
            typer.echo("Waiting for you. The code works for about 15 minutes. Ctrl+C stops, and nothing changes then.")
        else:
            typer.echo(json.dumps({"page": offer.page, "code": offer.code}))

    with failure_log.keep_lines() as log:
        try:
            AgentSignIn(_root()).sign_in(agent.value, show)
        except KernelDenied as error:
            typer.echo(json.dumps({"code": error.code, "agent": agent.value, "log": log}), err=True)
            raise typer.Exit(1 if error.code in _TRIED else 2) from None
    if _for_a_person():
        typer.echo(f"You are signed in to {agent.value.capitalize()} for Panestria. `panestria serve` can run it now.")
    else:
        typer.echo(json.dumps({"agent": agent.value, "signed_in": True}))


def _all(versions: agent_programs.Versions) -> set[str]:
    return {sha256 for files in versions.values() for sha256 in files.values()}


def _root() -> Path:
    try:
        return installation.folder().resolve() / ROOT_FOLDER
    except installation.NoFolder as error:
        typer.echo(json.dumps({"code": str(error)}), err=True)
        raise typer.Exit(2) from None


def _for_a_person() -> bool:
    return bool(sys.stdout and sys.stdout.isatty())
