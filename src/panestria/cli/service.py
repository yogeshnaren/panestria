"""``panestria service``: the owner app as a service of the user's systemd."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any

import typer

from panestria import installation
from panestria.config_local import LocalApplicationRejected, chosen_settings, load_local_settings
from panestria.ops import service
from panestria.ops.service import ServiceRejected

service_app = typer.Typer(
    no_args_is_help=True, help="Run Panestria in the background, from login on, with systemd. No administrator needed."
)


def _run(command: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        answer = command()
    except ServiceRejected as error:
        typer.echo(json.dumps({"code": error.code, "message": error.message}), err=True)
    except (LocalApplicationRejected, installation.NoFolder) as error:
        typer.echo(json.dumps({"code": str(error)}), err=True)
    else:
        typer.echo(json.dumps(answer))
        return answer
    raise typer.Exit(2)


def _install(build_config: Path | None) -> dict[str, Any]:
    settings, _token = load_local_settings(chosen_settings(None))
    # The service does not have the environment of this terminal, so the address has to be stored.
    try:
        stored = installation.stored_database()
    except ValueError:  # Others can read the file, or it has no address.
        stored = None
    if stored is None:
        raise ServiceRejected(
            "database_address_not_stored",
            f"Write the address of the database into {installation.database_file()}, readable only by you (mode 600).",
        )
    arguments = None
    if build_config is not None:
        build_file = Path(os.path.abspath(build_config))
        if not build_file.is_file():
            raise ServiceRejected("build_configuration_unavailable", f"{build_file} is not a file.")
        arguments = ["--build-config", str(build_file)]
    return service.install(installation.folder(), arguments, settings.origin)


@service_app.command("install")
def install_command(
    build_config: Annotated[
        Path | None, typer.Option("--build-config", help="Also Build, with this configuration.")
    ] = None,
) -> None:
    """Start Panestria now and at every login. Again after an upgrade or to change an option."""
    if _run(lambda: _install(build_config))["status"] != "RUNNING":
        raise typer.Exit(1)


@service_app.command("uninstall")
def uninstall_command() -> None:
    """Stop the service and remove it. Your data stays."""
    _run(lambda: service.uninstall(installation.folder()))


@service_app.command("status")
def status_command() -> None:
    """Whether the service runs, and whether it starts by itself."""
    _run(service.status)


@service_app.command("logs")
def logs_command(
    lines: Annotated[int, typer.Option("--lines", min=1, max=100_000)] = 50,
    follow: Annotated[bool, typer.Option("--follow", help="Go on until Ctrl+C.")] = False,
) -> None:
    """What the server printed."""
    try:
        code = service.logs(lines, follow)
    except ServiceRejected as error:
        typer.echo(json.dumps({"code": error.code, "message": error.message}), err=True)
        code = 2
    raise typer.Exit(code)
