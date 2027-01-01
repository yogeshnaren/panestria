"""The owner app: ``panestria serve`` and its per-scope browser pairing codes."""

from __future__ import annotations

import json
import re
import sys
from enum import Enum
from pathlib import Path
from typing import Annotated

import httpx2 as httpx
import psycopg
import typer

from panestria import installation
from panestria.api.db import DatabaseUnavailable
from panestria.config import ProfileRejected
from panestria.config_local import LocalApplicationRejected, chosen_settings, load_local_settings
from panestria.contracts.inference import InferenceUnavailable
from panestria.execution.agent_launcher import HANDOVER_KEY, ROOT_FOLDER, ContainerLauncher
from panestria.kernel.errors import KernelDenied

_CONFIG = typer.Option(
    "--config",
    help="The local Ask configuration (local.json): owner, project, token and port. "
    "Defaults to the one of this computer's installation.",
)


class Scope(str, Enum):
    agents = "agents"
    activity = "activity"
    ask = "ask"
    build = "build"


def serve_command(
    config: Annotated[Path | None, _CONFIG] = None,
    build_config: Annotated[
        Path | None,
        typer.Option("--build-config", help="Private Build configuration; adds Build review, plans and runs."),
    ] = None,
    assets: Annotated[
        Path | None,
        typer.Option("--assets", help="A Mission Control build directory; defaults to the packaged one."),
    ] = None,
) -> None:
    """Run your agents, Ask and, with a Build configuration, Build on one port; Ctrl+C stops them and the model."""
    from panestria.api.owner import serve_owner

    try:
        settings = chosen_settings(config, with_database=True)
        launcher = _launcher(settings, build_config)
        key = None if launcher is None else installation.folder().resolve() / ROOT_FOLDER / HANDOVER_KEY
        serve_owner(settings, build_run=build_config, assets=assets, launcher=launcher, handover_key=key)
    except (LocalApplicationRejected, ProfileRejected, KernelDenied, InferenceUnavailable) as exc:
        code = exc.code
    except (DatabaseUnavailable, psycopg.Error, OSError, ValueError):
        code = "local_startup_failed"
    else:
        return
    typer.echo(json.dumps({"code": code}), err=True)
    raise typer.Exit(2)


def _launcher(settings: Path, build_config: Path | None) -> ContainerLauncher | None:
    """None without a place for an installation: the programs, the sign-ins and the copies would have none either."""
    try:
        database = installation.database_file()
    except installation.NoFolder:
        return None
    found, _token = load_local_settings(settings)
    private = [settings, found.token_file, found.runtime_directory, found.model_cache, database]
    if build_config is not None:
        private.append(build_config)
    return ContainerLauncher.of_this_installation(str(found.project_id), *private)


def pair_code_command(
    scope: Annotated[Scope, typer.Option("--scope", help="The session to pair: agents, activity, ask or build.")],
    config: Annotated[Path | None, _CONFIG] = None,
) -> None:
    """Print a one-use browser code for one session scope; never print the bearer token.

    In a terminal it says where to enter the code. In a script it prints one JSON object.
    """
    try:
        settings, token = load_local_settings(chosen_settings(config))
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=5) as client:
            with client.stream(
                "POST",
                f"{settings.origin}/v1/session/{scope.value}/code",
                json={},
                headers={"Authorization": "Bearer " + token.get_secret_value()},
            ) as response:
                data = bytearray()
                for chunk in response.iter_bytes():
                    if len(data) + len(chunk) > 4096:
                        raise LocalApplicationRejected("local_pairing_unavailable")
                    data.extend(chunk)
                body = json.loads(data)
        if (
            response.status_code != 200
            or not isinstance(body, dict)
            or re.fullmatch(r"[0-9A-F]{8}", str(body.get("code"))) is None
        ):
            raise LocalApplicationRejected("local_pairing_unavailable")
        if sys.stdout and sys.stdout.isatty():
            typer.echo(f"{body['code']}\n")
            if scope is Scope.agents:
                typer.echo(f"Enter this code at {settings.origin}.")
            else:
                typer.echo(f'Enter this code at {settings.origin}/#more under "{scope.value.capitalize()} session".')
            typer.echo("It works once, and for two minutes.")
            if scope is Scope.build:
                typer.echo("The page has that part only if Panestria was started with `--build-config`.")
        else:
            result = {"code": body["code"], "scope": scope.value, "expires_in_seconds": 120, "origin": settings.origin}
            typer.echo(json.dumps(result))
        return
    except LocalApplicationRejected as exc:
        code = exc.code
    except (ValueError, OSError, httpx.HTTPError):
        code = "local_pairing_unavailable"
    typer.echo(json.dumps({"code": code}), err=True)
    raise typer.Exit(2)
