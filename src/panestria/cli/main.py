"""The `panestria` command. It loads each command only when it is used."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import MutableMapping
from importlib import import_module
from typing import Any, NoReturn, TextIO, cast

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
    ("memory", "memory", "memory_app"),
    ("serve", "owner", "serve_command"),
    ("service", "service", "service_app"),
    ("pair-code", "owner", "pair_code_command"),
    ("setup", "setup", "setup_command"),
    ("doctor", "doctor", "doctor_command"),
    ("model", "setup", "model_app"),
    ("uninstall", "setup", "uninstall_command"),
    ("explain", "explain", "explain_command"),
    ("version", "main", "version_command"),
    ("health", "health", "health_command"),
    ("goal", "goals", "goal_app"),
    ("artifact", "goals", "artifact_app"),
    ("native", "native", "native_app"),
    ("build", "build", "build_app"),
    ("connections", "connections", "connections_app"),
    ("db", "db", "db_app"),
    ("backup", "backup", "backup_app"),
    ("restore", "backup", "restore_command"),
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


def _describe(error: Exception) -> tuple[str, int]:
    """The line and the exit code for an error that no command handled."""
    try:
        from panestria.cli.failure import describe

        return describe(error)
    except Exception:  # The installation itself is damaged. Still one line and no traceback.
        return json.dumps({"code": "unexpected_error"}), 1


def _tell(line: str) -> None:
    try:
        typer.echo(line, err=True)
    except OSError:  # stderr is full or closed too, so nobody can be told. The exit code still counts.
        sys.stderr = open(os.devnull, "w")  # Python flushes stderr once more when it ends.


class _Output:
    """stdout of a command. When it cannot be written any more, the command ends here with 1.

    SystemExit, because many commands print their result where they also handle OSError. They would report that
    their work failed, and a script would do it again.
    """

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)

    def write(self, text: str) -> int:
        try:
            return self._stream.write(text)
        except OSError as error:
            self._end(error)

    def flush(self) -> None:
        try:
            self._stream.flush()
        except OSError as error:
            self._end(error)

    def _end(self, error: OSError) -> NoReturn:
        self._stream = open(os.devnull, "w")  # Python flushes stdout once more when it ends.
        if not isinstance(error, BrokenPipeError):  # That one is `| head -1`: the reader has what it wanted.
            _tell(_describe(error)[0])
        raise SystemExit(1)


_LONGEST_LINE = 65536  # Of an error. A longer one has no code that somebody could look up.


class _Errors:
    """stderr of a command. If it is full or closed, the command still ends with its own code.

    On a terminal, a sentence for people follows a line with a code. A program that reads stderr gets the line alone.
    """

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream
        self._line = ""  # What is written of a line that has not ended: `print` ends it with a second call.

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)

    def write(self, text: str) -> int:
        try:
            self._stream.write(text)
            line, self._line = self._line + text, ""
            if not line.endswith("\n"):
                self._line = line[:_LONGEST_LINE]
            elif line.startswith("{") and self._stream.isatty() and (sentence := self._sentence(line)):
                self._stream.write(sentence + "\n")
        except OSError:
            self._stream = open(os.devnull, "w")
        return len(text)

    @staticmethod
    def _sentence(line: str) -> str | None:
        """What the code in a line means, unless the line has a sentence already."""
        from panestria.explanations import explain

        try:
            values = json.loads(line)
        except ValueError:
            return None
        code = values.get("code", values.get("reason", values.get("notice")))
        if not isinstance(code, str) or any(isinstance(value, str) and " " in value for value in values.values()):
            return None
        return explain(code)

    def flush(self) -> None:
        try:
            self._stream.flush()
        except OSError:
            self._stream = open(os.devnull, "w")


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
        if sys.stdout is not None:  # None if the caller closed it.
            sys.stdout = cast(TextIO, _Output(sys.stdout))
        if sys.stderr is not None:
            sys.stderr = cast(TextIO, _Errors(sys.stderr))
        try:
            return super().main(*args, **extra)
        except Exception as error:
            line, exit_code = _describe(error)
            _tell(line)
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
