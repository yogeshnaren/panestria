"""``panestria backup``, ``panestria backup verify`` and ``panestria restore``."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import typer

from panestria import installation
from panestria.assets import AssetUnavailable
from panestria.cli import db
from panestria.config import ProfileRejected
from panestria.config_local import LocalApplicationRejected, chosen_settings
from panestria.fsutil import make_private_folders
from panestria.kernel.errors import KernelDenied
from panestria.ops import backup, restore
from panestria.ops.backup_file import BackupRejected

backup_app = typer.Typer(
    invoke_without_command=True,
    help="Write one private file with everything that cannot be made again. Panestria may keep running.",
)

_BUILD_HELP = "Also the evidence and the repository of this Build configuration."
_RESEARCH_HELP = "Also the questions, sources and drafts in the folder of this research configuration."


def _run(command: Callable[[], dict[str, Any]]) -> None:
    try:
        typer.echo(json.dumps(command()))
    except BackupRejected as error:
        typer.echo(json.dumps({"code": error.code, **error.details}), err=True)
    except (LocalApplicationRejected, ProfileRejected, KernelDenied) as error:
        typer.echo(json.dumps({"code": error.code}), err=True)
    except (AssetUnavailable, installation.NoFolder) as error:
        typer.echo(json.dumps({"code": str(error)}), err=True)
    else:
        return
    raise typer.Exit(2)


def _new_file() -> Path:
    """With the time in its name, in the folder of the installation."""
    folder = installation.folder() / "backups"
    try:
        make_private_folders(folder)
    except OSError:
        raise BackupRejected("backup_folder_unavailable") from None
    return folder / f"panestria-{datetime.now(UTC):%Y%m%d-%H%M%S}.zip"


@backup_app.callback()
def backup_command(
    context: typer.Context,
    output: Annotated[Path | None, typer.Option("--output", help="A new file. It never replaces one.")] = None,
    config: Annotated[Path | None, typer.Option("--config")] = None,
    build_config: Annotated[Path | None, typer.Option("--build-config", help=_BUILD_HELP)] = None,
    research_config: Annotated[Path | None, typer.Option("--research-config", help=_RESEARCH_HELP)] = None,
) -> None:
    if context.invoked_subcommand is not None:
        return
    _run(
        lambda: backup.create(
            output or _new_file(),
            db._database_url(),
            chosen_settings(config, with_database=True),
            build_config,
            research_config,
        )
    )


@backup_app.command("verify")
def verify_command(file: Path) -> None:
    """Check every part of a backup, and that PostgreSQL can read its dump. It changes nothing."""
    _run(lambda: backup.verify(file))


def _upgrade(url: str) -> None:
    """``panestria db upgrade`` for the new database. The migrations take its address from the environment."""
    named = os.environ[installation.DATABASE_URL]
    os.environ[installation.DATABASE_URL] = url
    try:
        db._upgrade(db._alembic())
    except db._Refused as error:
        raise BackupRejected(error.code) from None
    finally:
        os.environ[installation.DATABASE_URL] = named


def _empty_database() -> str:
    """The one of the environment or of the installation. If both name one, it has to be the same: the restored files
    go into the installation, and its next command would use them with the other database."""
    url = db._database_url()
    try:
        stored = installation.stored_database()
    except ValueError as error:
        raise BackupRejected(str(error)) from None
    if stored not in {None, os.environ[installation.DATABASE_URL].strip()}:
        raise BackupRejected("stored_database_address_differs", file=str(installation.database_file()))
    db.say_which_database()
    return url


def restore_command(
    file: Path,
    build_config: Annotated[
        Path | None, typer.Option("--build-config", help="Where the Build configuration of the backup goes.")
    ] = None,
    build_root: Annotated[
        Path | None, typer.Option("--build-root", help="Where the folder of Build goes. It must be empty or missing.")
    ] = None,
    research_config: Annotated[
        Path | None, typer.Option("--research-config", help="Where the research configuration of the backup goes.")
    ] = None,
    research_root: Annotated[
        Path | None,
        typer.Option("--research-root", help="Where the folder of research goes. It must be empty or missing."),
    ] = None,
) -> None:
    """Bring a backup back, into an empty database only. Use only a backup that you made yourself."""
    _run(
        lambda: restore.restore(
            file,
            _empty_database(),
            upgrade=_upgrade,
            build=restore.Places(build_config, build_root),
            research=restore.Places(research_config, research_root),
        )
    )
