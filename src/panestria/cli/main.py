"""The `panestria` command. It loads each command only when it is used."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterator, Mapping, MutableMapping
from importlib import import_module
from typing import Any, NoReturn, TextIO, cast

import typer
from typer.core import TyperCommand, TyperGroup

from panestria import installation, package_version

# Every command: its name, its module in panestria.cli, the function or group there, and what the first page says of it.
# The page is made from this list alone, so it does not load the commands.
_PANELS = {
    "First steps": (
        ("setup", "setup", "setup_command", "Prepare this computer: database, model and settings."),
        ("doctor", "doctor", "doctor_command", "Check whether Panestria can run, and say what is missing."),
        ("serve", "owner", "serve_command", "Start the page, your agents and Ask. Ctrl+C stops them."),
        ("service", "service", "service_app", "Start Panestria at every login, in the background."),
        (
            "pair-code",
            "owner",
            "pair_code_command",
            "Print a code that opens one part of the page.",
        ),
    ),
    "Agents": (
        ("agents", "agents", "agents_app", "Get an agent such as Codex ready, and sign in to it."),
        ("claude-desktop", "claude_desktop", "claude_desktop_app", "Let the Claude desktop app propose work for them."),
    ),
    "Ask": (
        ("ask", "ask", "ask_command", "Ask a question. Only the model on this computer reads it."),
        ("tui", "tui", "tui_command", "Ask in a window of the terminal."),
        ("memory", "memory", "memory_app", "Save, find, correct and forget what Ask knows about you."),
    ),
    "Look after it": (
        ("explain", "explain", "explain_command", "Say in plain words what a code means that you have seen."),
        ("health", "health", "health_command", "Say whether the database can be used."),
        ("storage", "storage", "storage_app", "Show the free disk space, or watch it and warn."),
        ("db", "db", "db_app", "Show and upgrade the tables of the database."),
        ("backup", "backup", "backup_app", "Write everything that cannot be made again into one file."),
        ("restore", "backup", "restore_command", "Bring a backup back, into an empty database only."),
        ("model", "setup", "model_app", "Get the files of the local model."),
        (
            "uninstall",
            "setup",
            "uninstall_command",
            "Remove setup's database container, but no data unasked.",
        ),
        ("version", "main", "version_command", "Print the version."),
    ),
    "Builds and research": (
        ("build", "build", "build_app", "Let Claude Code change public code, and review the result."),
        ("plan", "plan", "plan_app", "Divide a larger Build into tasks with checks of their own."),
        ("background", "background", "background_app", "Queue accepted plans, and start them when you want."),
        ("research", "research", "research_app", "Collect public pages for a question, and review the draft."),
        ("sandbox", "sandbox", "sandbox_app", "Prepare the container image in which workers run."),
        ("approvals", "approvals", "list_command", "List what waits for your approval."),
        ("approve", "approvals", "approve_command", "Approve one request, by its exact digest."),
        ("deny", "approvals", "deny_command", "Deny one request, by its exact digest."),
        ("quota", "quota", "quota_app", "Note how much of a provider's limit is used."),
        ("examples", "examples", "examples_app", "Keep your own examples as training data, if you consent."),
    ),
    "Single parts, for development and tests": (
        ("goal", "goals", "goal_app", "Submit, follow and cancel one goal through the API."),
        ("artifact", "goals", "artifact_app", "Show the kind, size and checks of one result of a goal."),
        ("local", "local", "local_app", "Set up and start Ask alone."),
        ("activity", "activity", "activity_app", "Start and read the list of activities alone."),
        ("mission-control", "mission", "mission_app", "Start the dashboard alone."),
        ("phone", "phone", "phone_app", "Show the dashboard on a phone, only for reading."),
        ("connections", "connections", "connections_app", "Declare and review what may be connected."),
        ("profile", "profile", "profile_app", "Keep an encrypted profile of your style for answers."),
        ("native", "native", "native_app", "Inspect Claude Code, and qualify it for Builds."),
        ("metrics", "metrics", "metrics_app", "Save and show measurements."),
    ),
}
_COMMANDS = {command[0]: command for panel in _PANELS.values() for command in panel}


def _load(name: str, module: str, attribute: str, text: str) -> Any:
    """The command as Typer builds it when it is registered at once."""
    found = getattr(import_module(f"panestria.cli.{module}"), attribute)
    holder = typer.Typer()
    if isinstance(found, typer.Typer):
        holder.add_typer(found, name=name)
    else:
        holder.command(name)(found)
    command = typer.main.get_group(holder).commands[name]
    command.help = command.help or text
    return command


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


class _Loaded(Mapping[str, Any]):
    """The commands by name. Each is loaded when somebody takes it, not to look at the names."""

    def __getitem__(self, name: str) -> Any:
        return _load(*_COMMANDS[name])

    def __iter__(self) -> Iterator[str]:
        return iter(_COMMANDS)

    def __len__(self) -> int:
        return len(_COMMANDS)


class _Commands(TyperGroup):
    """Loads one command to run it, and none for the first page or for a name that does not exist."""

    def format_help(self, ctx: Any, formatter: Any) -> None:
        described = [
            TyperCommand(name, help=text, rich_help_panel=title)
            for title, panel in _PANELS.items()
            for name, _, _, text in panel
        ]
        TyperGroup(name=self.name, help=self.help, params=self.params, commands=described).format_help(ctx, formatter)

    def list_commands(self, ctx: Any) -> list[str]:
        return list(_COMMANDS)

    def get_command(self, ctx: Any, cmd_name: str) -> Any:
        # Not Mapping.get, which would take a KeyError inside the module of a command for a wrong name.
        return _load(*_COMMANDS[cmd_name]) if cmd_name in _COMMANDS else None

    @property
    def commands(self) -> MutableMapping[str, Any]:
        return cast(MutableMapping[str, Any], _Loaded())

    @commands.setter
    def commands(self, registered: MutableMapping[str, Any]) -> None:
        """Typer passes what is registered on ``app``. A command there would never be found."""
        if registered:
            raise TypeError(f"Add {', '.join(registered)} to _PANELS instead of registering it on app")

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
    """Panestria: answers and Builds on your own computer. `panestria COMMAND --help` explains one command."""
    if refused := installation.use_stored_database():
        # Only a notice: `version` and `doctor` need no database, and the others then say that they have none.
        typer.echo(json.dumps({"notice": refused}), err=True)


def version_command() -> None:
    """Print the installed package version."""
    typer.echo(package_version())


if __name__ == "__main__":
    app()
