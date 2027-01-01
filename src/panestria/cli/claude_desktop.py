"""Connect the Claude desktop app: it can propose work for your agents, and see what became of it."""

from __future__ import annotations

import json
import os
import secrets
import stat
import sys
import zipfile
import zlib
from io import BytesIO
from pathlib import Path
from typing import Annotated, Any

import typer

from panestria import installation, package_version
from panestria.config_local import LocalApplicationRejected, chosen_settings, extension_key, local_address
from panestria.execution.agent_launcher import HANDOVER_KEY, ROOT_FOLDER
from panestria.fsutil import LocalStateUnavailable, private_dir, sync_folder, write_private
from panestria.ops.service import ServiceRejected, program

claude_desktop_app = typer.Typer(no_args_is_help=True)
FILE = "panestria.mcpb"


@claude_desktop_app.callback()
def claude_desktop() -> None:
    """Let the Claude desktop app propose work for your agents. You start it on the page, and only you can."""


@claude_desktop_app.command("add")
def add_command(
    to: Annotated[
        Path, typer.Option("--to", help=f"The folder for the file {FILE}. Without it: the folder you are in.")
    ] = Path(),
) -> None:
    """Make the file that connects the Claude desktop app, and the key that it uses.

    The key can only propose work and see what became of it. It can start nothing and approve nothing.
    """
    target = Path(os.path.abspath(to)) / FILE
    try:
        local_address(chosen_settings(None))  # Without an installation the file would connect nothing.
        body = bundle(program(), package_version())
        if os.path.lexists(target) and not _is_ours(target):
            raise LocalApplicationRejected("extension_file_exists")
        write_private(target, body)  # Before the key, so that a folder that is not there leaves no key behind.
        key = _key_file()
        private_dir(key.parent)
        try:
            extension_key(key)
        except LocalApplicationRejected:  # None yet, or one that is damaged or that others could read.
            write_private(key, secrets.token_urlsafe(32).encode() + b"\n")
    except (LocalApplicationRejected, ServiceRejected) as error:
        _refuse(error.code)
    except (LocalStateUnavailable, OSError):
        _refuse("extension_file_not_written")
    if _for_a_person():
        typer.echo(f"Open this file with the Claude desktop app, and choose to install it:  {target}")
        typer.echo("Then you can say there, for example: give this to Codex in Panestria.")
        typer.echo(
            "The work waits on Panestria's page until you start it. To end this: panestria claude-desktop remove"
        )
    else:
        typer.echo(json.dumps({"file": str(target)}))


@claude_desktop_app.command("remove")
def remove_command() -> None:
    """Take the key away, so that the Claude desktop app can do nothing here any more. Work that waits stays."""
    try:
        key = _key_file()
        had = os.path.lexists(key)
        key.unlink(missing_ok=True)
        if had:
            sync_folder(key.parent)
    except LocalApplicationRejected as error:
        _refuse(error.code)
    except OSError:
        _refuse("extension_key_not_removed")
    if _for_a_person():
        typer.echo("The Claude desktop app is not connected any more." if had else "It was not connected.")
        typer.echo("You can also remove Panestria in the app, in its settings under Extensions.")
    else:
        typer.echo(json.dumps({"removed": had}))


@claude_desktop_app.command("run", hidden=True)
def run_command() -> None:
    """The Claude desktop app starts this by itself. It is of no use in a terminal."""
    from panestria.cli.claude_desktop_server import NotDone, Panestria, Server, serve

    def where() -> tuple[str, int, str]:
        try:
            return (*local_address(chosen_settings(None)), extension_key(_key_file()))
        except LocalApplicationRejected:
            raise NotDone(
                "Panestria is not connected with this app. The user can connect it in a terminal: "
                "panestria claude-desktop add"
            ) from None

    serve(Server(Panestria(where), package_version()), sys.stdin.buffer, sys.stdout.buffer)


def bundle(command: Path, version: str) -> bytes:
    """The file for the Claude app. Everything in it is about this computer, and none of it is secret."""
    places = {name: os.environ[name] for name in ("PANESTRIA_HOME", "XDG_DATA_HOME") if os.environ.get(name)}
    manifest: dict[str, Any] = {
        "manifest_version": "0.3",
        "name": "panestria",
        "display_name": "Panestria",
        "version": version,
        "description": "Propose work for the agents that Panestria runs on this computer, and see what became of it.",
        "long_description": "The work waits on Panestria's page until you start it there. This extension starts no "
        "agent and answers none. It talks only to the Panestria on this computer.",
        "author": {"name": "Panestria"},
        "license": "MIT",
        "server": {
            "type": "binary",
            "entry_point": "server/panestria",
            "mcp_config": {"command": str(command), "args": ["claude-desktop", "run"], "env": places},
        },
        "tools": _tools(),
        "compatibility": {"platforms": [sys.platform]},
    }
    # The app wants a file here. The one that runs is Panestria's own command, which an upgrade replaces in its place.
    note = "#!/bin/sh\necho 'Panestria runs this extension with its own installed command.' >&2\nexit 1\n"
    made = BytesIO()
    with zipfile.ZipFile(made, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
        archive.writestr("server/panestria", note)
    return made.getvalue()


def _tools() -> list[dict[str, str]]:
    from panestria.cli.claude_desktop_server import TOOLS

    return [{"name": tool["name"], "description": tool["description"]} for tool in TOOLS]


def _is_ours(path: Path) -> bool:
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return False
        with zipfile.ZipFile(path) as archive:
            if archive.getinfo("manifest.json").file_size > 65536:
                return False
            found = json.loads(archive.read("manifest.json"))
        return isinstance(found, dict) and found.get("name") == "panestria"
    except (OSError, ValueError, KeyError, RuntimeError, EOFError, zlib.error, zipfile.BadZipFile):
        return False


def _key_file() -> Path:
    try:
        return installation.folder().resolve() / ROOT_FOLDER / HANDOVER_KEY
    except installation.NoFolder as error:
        raise LocalApplicationRejected(str(error)) from None


def _refuse(code: str) -> None:
    typer.echo(json.dumps({"code": code}), err=True)
    raise typer.Exit(2)


def _for_a_person() -> bool:
    return bool(sys.stdout and sys.stdout.isatty())
