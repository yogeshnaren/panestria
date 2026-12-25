"""The `panestria` command. It loads each command only when it is used."""

from __future__ import annotations

import json
import sys
from collections.abc import MutableMapping
from importlib import import_module
from typing import Any

import typer
from typer.core import TyperGroup

from panestria import installation, package_version

# Every other command: its name, its module in panestria.cli, and the function or group there.
# The order is the one of `panestria --help`.
_COMMANDS = (
    ("approve", "approvals", "approve_command"),
    ("deny", "approvals", "deny_command"),
    ("approvals", "approvals", "list_command"),
    ("ask", "ask", "ask_command"),
    ("tui", "tui", "tui_command"),
    ("serve", "owner", "serve_command"),
    ("pair-code", "owner", "pair_code_command"),
    ("version", "main", "version_command"),
    ("health", "health", "health_command"),
    ("goal", "goals", "goal_app"),
    ("artifact", "goals", "artifact_app"),
    ("native", "native", "native_app"),
    ("build", "build", "build_app"),
    ("connections", "connections", "connections_app"),
    ("db", "db", "db_app"),
    ("examples", "examples", "examples_app"),
    ("background", "background", "background_app"),
    ("profile", "profile", "profile_app"),
    ("plan", "plan", "plan_app"),
    ("phone", "phone", "phone_app"),
    ("quota", "quota", "quota_app"),
    ("research", "research", "research_app"),
    ("sandbox", "sandbox", "sandbox_app"),
    ("local", "local", "local_app"),
    ("activity", "activity", "activity_app"),
    ("mission-control", "mission", "mission_app"),
    ("storage", "storage", "storage_app"),
    ("metrics", "metrics", "metrics_app"),
)


def _load(name: str, module: str, attribute: str) -> Any:
    """The command as Typer builds it when it is registered at once."""
    found = getattr(import_module(f"panestria.cli.{module}"), attribute)
    holder = typer.Typer()
    if isinstance(found, typer.Typer):
        holder.add_typer(found, name=name)
    else:
        holder.command(name)(found)
    return typer.main.get_group(holder).commands[name]


class _Commands(TyperGroup):
    """Loads one command to run it, and all of them for the help and for a name that does not exist."""

    def list_commands(self, ctx: Any) -> list[str]:
        return [name for name, _, _ in _COMMANDS]

    def get_command(self, ctx: Any, cmd_name: str) -> Any:
        for name, module, attribute in _COMMANDS:
            if name == cmd_name:
                return _load(name, module, attribute)
        return None

    @property
    def commands(self) -> MutableMapping[str, Any]:
        return {name: self.get_command(None, name) for name in self.list_commands(None)}

    @commands.setter
    def commands(self, registered: MutableMapping[str, Any]) -> None:
        """Typer passes what is registered on ``app``. A command there would never be found."""
        if registered:
            raise TypeError(f"Add {', '.join(registered)} to _COMMANDS instead of registering it on app")

    def main(self, *args: Any, **extra: Any) -> Any:
        """Runs a command. An error that the command did not handle becomes one line instead of a traceback."""
        try:
            return super().main(*args, **extra)
        except Exception as error:
            from panestria.cli.failure import describe

            line, exit_code = describe(error)
            typer.echo(line, err=True)
            sys.exit(exit_code)


app = typer.Typer(cls=_Commands, add_completion=False, no_args_is_help=True)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(package_version())
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(
        False,
        "--version",
        callback=_version_callback,
        is_eager=True,
        help="Print the installed package version.",
    ),
) -> None:
    """Panestria local process commands."""
    if refused := installation.use_stored_database():
        # Only a notice: `version` and `doctor` need no database, and the others then say that they have none.
        typer.echo(json.dumps({"notice": refused}), err=True)


def version_command() -> None:
    """Print the installed package version."""
    typer.echo(package_version())


if __name__ == "__main__":
    app()
