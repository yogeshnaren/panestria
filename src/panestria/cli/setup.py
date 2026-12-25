"""From an installed package to a working Ask and dashboard with one command, and the way back.

Every step first looks whether it is done already. So setup can be interrupted at any moment, and run again at any time.
It changes only what it has made itself; panestria.ops.folder keeps the list.

Text for people goes to stderr while setup works. Only the result goes to stdout.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Annotated, NoReturn

import psycopg
import typer

from panestria import installation
from panestria.api.db import DatabaseUnavailable, open_database
from panestria.assets import AssetUnavailable
from panestria.cli import db
from panestria.cli.local_init import first_run_files
from panestria.config import ProfileRejected
from panestria.config_local import LocalApplicationRejected, LocalApplicationSettings, load_local_settings
from panestria.inference.runtime import MODEL
from panestria.kernel.errors import KernelDenied
from panestria.kernel.local_setup import LocalSetupIntent, LocalSetupService, ask_policy
from panestria.kernel.uow import UnitOfWork
from panestria.ops import database, doctor, model_files
from panestria.ops.folder import AGAIN, Folder, SetupStopped, chosen_folder, open_folder
from panestria.resources.storage import GIB
from panestria.sandbox.compiled import CompiledLibraryUnavailable, prepare_compiled_library
from panestria.sandbox.images import ImageUnavailable, prepare_worker_image
from panestria.sandbox.profiles import DEFAULT_IMAGE

MB = 1_000_000
# What it is, the size of the download, and the size on the disk.
_IMAGES = {
    DEFAULT_IMAGE: ("Python image, in which the model and Builds are shut in", 45 * MB, 120 * MB),
    database.IMAGE: ("PostgreSQL image, for the database", 160 * MB, 452 * MB),
}
_DISK_FREE_GIB = 2.0  # What Ask needs to run.

model_app = typer.Typer(no_args_is_help=True, help="The files of the local model.")
_YES = Annotated[bool, typer.Option("--yes", help="Download without a question, for scripts.")]
_JSON = Annotated[bool, typer.Option("--json", help="Print the result as one JSON object instead of text.")]


def _say(text: str = "") -> None:
    typer.echo(text, err=True)


def _stop(stopped: SetupStopped, json_output: bool = False) -> NoReturn:
    if json_output:
        body = {"schema_version": 1, "status": "STOPPED", "code": stopped.code}
        typer.echo(json.dumps({**body, "found": stopped.found, "advice": stopped.advice}))
    else:
        _say("\nStopped:")
        for found, advice in zip(stopped.found.splitlines(), stopped.advice.splitlines(), strict=True):
            _say(f"  {found}.\n    {advice}")
    raise typer.Exit(2)


def _somebody_is_here() -> bool:
    return sys.stdin.isatty()


def _require_ready(port: int | None) -> None:
    """The problems that setup cannot repair, all at once."""
    chosen_folder()
    settings, checks = doctor.own_settings(), list(doctor.BEFORE_SETUP)
    if installation.settings_file().exists():
        checks += [entry for entry in doctor.EVERYTHING if entry[0] == "files"]
    if settings is not None and port not in (None, settings.bind_port):
        found = f"This installation uses the port {settings.bind_port}"
        raise SetupStopped("port_already_chosen", found, f"Change `bind_port` in `{installation.settings_file()}`.")
    checks.append(("port", lambda: doctor.port_check(settings, port or doctor.PORT)))
    problems = [check for check in doctor.examine(checks) if check.status == "PROBLEM"]
    if problems:
        found = "\n".join(f"{check.name}: {check.found}" for check in problems)
        raise SetupStopped("computer_not_ready", found, "\n".join(check.advice for check in problems))


def _stored_database() -> str | None:
    file = installation.database_file()
    try:
        stored = installation.stored_database()
    except ValueError as error:
        found = f"{file} is not private, or there is no address in it"
        advice = f"If the address in it is right, run `chmod 600 '{file}'`. Otherwise run `mv '{file}' '{file}.old'`."
        raise SetupStopped(str(error), found, advice) from None
    # An empty one counts too: it means no database.
    if os.environ.get(installation.DATABASE_URL, stored) != stored:
        raise SetupStopped(
            "database_address_exported", "PANESTRIA_DATABASE_URL names another database than this installation",
            "Run `unset PANESTRIA_DATABASE_URL`, then `panestria setup` again.",
        )  # fmt: skip
    return stored


def _missing_images(own_database: bool) -> list[str]:
    try:
        missing = doctor.missing_images()
    except (OSError, TimeoutError):
        raise SetupStopped("docker_unavailable", "Docker does not answer", "Run `panestria doctor`.") from None
    return [image for image in missing if own_database or image != database.IMAGE]


def _agree(folder: Folder, images: list[str], parts: list[model_files.Part], yes: bool) -> None:
    """Say what is going to be downloaded, from where, and how large it is. Nothing is loaded without a yes."""
    downloads = [(_IMAGES[image][0], _IMAGES[image][1], "registry-1.docker.io (Docker Hub)") for image in images]
    if size := sum(part.size for part in parts if part.source is None):
        downloads.append((f"Local model {MODEL}", size, model_files.REGISTRY.removeprefix("https://")))
    on_disk = sum(_IMAGES[image][2] for image in images) + sum(part.size for part in parts)
    free = doctor.free_gib(folder.path)
    if on_disk and free is not None and free - on_disk / GIB < _DISK_FREE_GIB:
        found = f"{on_disk / GIB + _DISK_FREE_GIB:.1f} GiB of disk space are needed, and {free:.1f} GiB are free"
        raise SetupStopped("disk_space_required", found, f"Delete files on the disk of `{folder.path}`; see `df -h`.")
    if not downloads:
        return
    _say("This has to be downloaded:")
    for what, size, source in downloads:
        _say(f"  {what}: about {max(1, round(size / MB))} MB from {source}")
    _say(f"Together about {max(1, round(sum(size for _, size, _ in downloads) / MB))} MB.")
    if yes:
        return
    if not _somebody_is_here():
        advice = "Run the command in a terminal, or with `--yes` if you agree to the download."
        raise SetupStopped("consent_required", "Nobody can be asked for a yes here", advice)
    if not typer.confirm("Download it now?", err=True):
        raise SetupStopped("consent_required", "Nothing was downloaded", "Run the command again when you want to.")


def _pull(image: str) -> None:
    """Docker compares every part with the digest, and goes on after an interruption. Its messages go to stderr."""
    if subprocess.run(["docker", "pull", image], stdin=subprocess.DEVNULL, stdout=2, check=False).returncode:
        advice = f"See the message of Docker above. {AGAIN}"
        raise SetupStopped("image_pull_failed", "Docker could not download an image", advice)


def _migrate(folder: Folder, url: str) -> None:
    try:
        current, head = db._state(url)
        if current == head:
            return
        if current is not None:
            backup = "Make a backup of it"
            if database.container(folder.path) is not None:
                program = f"docker exec {database.name(folder.path)} pg_dump -U {database.USER} -Fc {database.DATABASE}"
                backup += f" with `{program} > panestria-backup.dump`"
            found = "The database belongs to an older version of Panestria"
            raise SetupStopped("database_schema_behind", found, f"{backup}, then run `panestria db upgrade`.")
        db._upgrade(db._alembic())
    except (db._Refused, ProfileRejected, AssetUnavailable, DatabaseUnavailable, psycopg.Error) as error:
        code, file = db._code(error), installation.database_file()
        found, advice = f"The tables of the database cannot be made ({code})", AGAIN
        if code == "database_schema_newer_than_package":
            found, advice = "A newer version of Panestria has changed the database", "Install that version again."
        elif code == "database_unavailable":
            found = f"The database that {file} names does not answer"
            advice = f"Start it. If it is gone, run `mv '{file}' '{file}.old'`, then `panestria setup` again."
        raise SetupStopped(code, found, advice) from None


def _prepare_worker() -> None:
    try:
        prepare_worker_image()
    except ImageUnavailable as error:
        raise SetupStopped(error.code, "The image for Builds is not usable", "Run `panestria doctor`.") from None
    try:
        prepare_compiled_library()
    except CompiledLibraryUnavailable as error:
        _say(f"Builds will start more slowly ({error}).")


def _models_folder(folder: Folder) -> Path:
    settings = doctor.own_settings()
    return folder.path / "models" if settings is None else settings.model_cache


def _missing_model(folder: Folder, models: Path) -> list[model_files.Part]:
    _say("Looking for the local model.")
    own = models == folder.path / "models"
    if own:
        model_files.require_own_folder(models)
    parts = model_files.missing_parts(models)
    if not own and (parts or not model_files.has_manifest(models)):
        found = f"The model in {models} is not complete, and that folder does not belong to setup"
        advice = f"Put {MODEL} there again, or change `model_cache` in `{installation.settings_file()}`."
        raise SetupStopped("model_files_incomplete", found, advice)
    return parts


def _bring_model(folder: Folder, models: Path, parts: list[model_files.Part]) -> None:
    if not parts and model_files.has_manifest(models):
        return
    for source in sorted({str(part.source.parent.parent) for part in parts if part.source is not None}):
        _say(f"The model is copied from {source}.")
    with typer.progressbar(length=sum(part.size for part in parts), label="Model", file=sys.stderr) as bar:
        model_files.complete(folder, models, parts, bar.update)


def _prepare_owner(folder: Folder, url: str, models: Path, port: int) -> LocalApplicationSettings:
    """What `panestria local init` does. A later policy, for example after a Build setup, stays as it is."""
    local = folder.path / "local"
    try:
        if (local / "local.json").exists():
            settings, _ = load_local_settings(local / "local.json")
        else:
            names = (".init.lock", "local.token", "local.json", "runtime")
            folder.will_make(local, *(local / name for name in names))
            with first_run_files(local, models, port) as settings:
                pass
        intent = LocalSetupIntent(owner_id=settings.owner_id, project_id=settings.project_id, intent="OFFLINE_ASK")
        with open_database(url) as connection:
            uow = UnitOfWork(connection)
            try:
                ask_policy(uow, intent.actor(), accept_successor=True)
            except KernelDenied:
                LocalSetupService().initialize(uow, intent)
    except (LocalApplicationRejected, KernelDenied) as error:
        found, advice = f"The settings in {local} cannot be used ({error.code})", "Run `panestria doctor`."
        raise SetupStopped(error.code, found, advice) from None
    except (DatabaseUnavailable, psycopg.Error):
        raise SetupStopped("database_unavailable", "The database does not answer", AGAIN) from None
    return settings


def _set_up(folder: Folder, yes: bool, port: int | None) -> LocalApplicationSettings:
    own_database = database.belongs_to_setup(folder.path, _stored_database())
    models = _models_folder(folder)
    images, parts = _missing_images(own_database), _missing_model(folder, models)
    _agree(folder, images, parts, yes)
    for image in images:
        _pull(image)
    _say("Preparing the database.")
    url = database.provide(folder)
    os.environ[installation.DATABASE_URL] = url
    _migrate(folder, url)
    _say("Preparing the image for Builds.")
    _prepare_worker()
    _bring_model(folder, models, parts)
    _say("Preparing the settings.")
    return _prepare_owner(folder, url, models, port or doctor.PORT)


def setup_command(
    yes: _YES = False,
    port: Annotated[
        int | None,
        typer.Option("--port", min=1024, max=65535, help=f"Of Ask and the dashboard. Otherwise {doctor.PORT}."),
    ] = None,
    json_output: _JSON = False,
) -> None:
    """Prepare everything that Ask and the dashboard need: database, images, local model and settings.

    It asks before it downloads anything. Run it again after an interruption; it goes on where it stopped.
    """
    try:
        _require_ready(port)
        with open_folder() as folder:
            settings = _set_up(folder, yes, port)
    except SetupStopped as stopped:
        _stop(stopped, json_output)
    steps = ["panestria serve", 'panestria ask "What is a database?"', "panestria pair-code --scope ask"]
    if json_output:
        body = {"schema_version": 1, "status": "READY", "folder": str(folder.path), "dashboard": settings.origin}
        typer.echo(json.dumps({**body, "next_steps": steps}))
        return
    typer.echo(f"""
Panestria is ready. Everything is in {folder.path}.

  1. {steps[0]}
     Starts Ask and the dashboard. Leave this window open.
  2. {steps[1]}
     Asks a question, in a second window.
  3. {settings.origin}
     The dashboard, in your browser. It asks for a code: {steps[2]}

If something does not work: panestria doctor""")


@model_app.command("pull")
def model_pull_command(yes: _YES = False, json_output: _JSON = False) -> None:
    """Bring the pinned local model to this computer, or complete it. Every file is compared with its SHA-256."""
    try:
        with open_folder() as folder:
            models = _models_folder(folder)
            parts = _missing_model(folder, models)
            _agree(folder, [], parts, yes)
            _bring_model(folder, models, parts)
    except SetupStopped as stopped:
        _stop(stopped, json_output)
    if json_output:
        typer.echo(json.dumps({"schema_version": 1, "status": "READY", "model": MODEL, "files_added": len(parts)}))
    else:
        typer.echo(f"The local model {MODEL} is complete.")


def uninstall_command(
    delete_data: Annotated[
        bool,
        typer.Option("--delete-data", help="Delete the database, the settings and the model too. It asks first."),
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", help="Remove the container without a question.")] = False,
) -> None:
    """Remove the container that setup has made. All data stays, unless you ask for its deletion."""
    try:
        with open_folder(create=False) as folder:
            _uninstall(folder, delete_data, yes)
    except SetupStopped as stopped:
        _stop(stopped)


def _uninstall(folder: Folder, delete_data: bool, yes: bool) -> None:
    ours = database.name(folder.path)
    if doctor.port_check(doctor.own_settings()).found.startswith(doctor.RUNNING):
        raise SetupStopped("panestria_is_running", doctor.RUNNING, "End `panestria serve` first, with Ctrl+C.")
    box, volume = database.container(folder.path) is not None, database.volume(folder.path) is not None
    doomed = [f"container {ours}"] if box else []
    if delete_data:
        # The database never holds the text of a question or an answer; see kernel/ask.py.
        kept = "what you have saved (memory, corrections, goals), and the records of your questions"
        doomed += [f"volume    {ours}: {kept}"] if volume else []
        doomed += [f"file      {path}" for path in folder.made() if not path.is_dir()]
        doomed += [f"folder    {path}" for path in folder.made() if path.is_dir()]
    _say("\n  ".join(["This is removed:", *doomed]) if doomed else "There is nothing to remove.")
    if not delete_data:
        _say(f"This stays: the data in the volume {ours}, and {folder.path}.")
    _say("The program stays, and so do the Docker images and ~/.local/state/panestria.")
    if not doomed:
        return
    if (delete_data or not yes) and not _somebody_is_here():
        advice = "Run the command in a terminal" + (" to delete data." if delete_data else ", or with `--yes`.")
        raise SetupStopped("consent_required", "Nobody can be asked for a yes here", advice)
    if delete_data:
        typed = typer.prompt(f"This cannot be undone. Type the name of the folder, {folder.path.name}", err=True)
        if typed != folder.path.name:
            raise SetupStopped("consent_required", "Nothing was removed", "The name was another one.")
    elif not yes and not typer.confirm("Remove it?", err=True):
        raise SetupStopped("consent_required", "Nothing was removed", "Run the command again when you want to.")
    database.remove_container(folder.path)
    if delete_data:
        # From here on, an interrupted uninstall leaves a database that setup would make anew.
        folder.database_unfinished = True
        if folder.has_made(installation.database_file().resolve()):
            installation.database_file().unlink(missing_ok=True)
        database.remove_volume(folder.path)
        if left := folder.delete_made():
            _say("\n  ".join(["These folders stay, because there are other files in them:", *map(str, left)]))
    typer.echo("Panestria's data was deleted." if delete_data else "The container was removed. The data is still here.")
