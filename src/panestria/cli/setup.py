"""From an installed package to a working Ask and dashboard with one command, and the way back.

Every step first looks whether it is done already. So setup can be interrupted at any moment, and run again at any time.
It changes only what it has made itself; panestria.ops.folder keeps the list.

Text for people goes to stderr while setup works. Only the result goes to stdout.
"""

from __future__ import annotations

import errno
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, NoReturn
from uuid import UUID, uuid4

import httpx2 as httpx
import psycopg
import typer

from panestria import installation
from panestria.api.db import DatabaseUnavailable, open_database
from panestria.assets import AssetUnavailable
from panestria.cli import db, setup_restore
from panestria.cli.local_init import first_run_files
from panestria.config import ProfileRejected
from panestria.config_local import (
    LocalApplicationRejected,
    LocalApplicationSettings,
    choose_graphics_card,
    chosen_settings,
    create_local_token,
    load_local_settings,
)
from panestria.contracts.inference import InferenceUnavailable
from panestria.execution.agent_launcher import COPIES_FOLDER, ROOT_FOLDER
from panestria.explanations import EXPLANATIONS
from panestria.fsutil import LocalStateUnavailable, make_removable, move_away
from panestria.inference import graphics_card
from panestria.inference.runtime import MODEL, ModelRuntime, threads_for
from panestria.kernel.errors import KernelDenied
from panestria.kernel.local_setup import LocalSetupIntent, LocalSetupService, ask_policy
from panestria.kernel.uow import UnitOfWork
from panestria.ops import database, doctor, model_files, service
from panestria.ops.folder import AGAIN, LOCK, RECORD, Folder, SetupStopped, chosen_folder, open_folder
from panestria.ops.restore import left_in
from panestria.resources.primary import state_directory
from panestria.sandbox import agent_container
from panestria.sandbox.compiled import CompiledLibraryUnavailable, prepare_compiled_library
from panestria.sandbox.images import ImageUnavailable, prepare_worker_image
from panestria.sandbox.profiles import DEFAULT_IMAGE, SandboxRejected

MB = 1_000_000
DOCKER_SECONDS = 60.0  # For one answer, as in ops/database.py. A busy computer can need more time than a check gives.
# What it is, and the size of the download.
_IMAGES = {
    DEFAULT_IMAGE: ("Python image, in which the model and Builds are shut in", 45 * MB),
    database.IMAGE: ("PostgreSQL image, for the database", 160 * MB),
}

_THEN_SETUP = re.compile("then (run )?`panestria setup`")

model_app = typer.Typer(no_args_is_help=True, help="The files of the local model.")
_YES = Annotated[bool, typer.Option("--yes", help="Download without a question, for scripts.")]
_JSON = Annotated[bool, typer.Option("--json", help="Print the result as one JSON object instead of text.")]


def _say(text: str = "") -> None:
    typer.echo(text, err=True)


def _stop(stopped: SetupStopped, json_output: bool = False) -> NoReturn:
    if json_output:
        body = {"schema_version": 1, "status": "STOPPED", "code": stopped.code}
        typer.echo(json.dumps({**body, "found": stopped.found, "advice": stopped.advice}), err=True)
    else:
        _say("\nStopped:")
        for found, advice in zip(stopped.found.splitlines(), stopped.advice.splitlines(), strict=True):
            _say(f"  {found}.\n    {advice}")
    raise typer.Exit(2)


@contextmanager
def _stops(json_output: bool = False, restoring: bool = False) -> Iterator[None]:
    """Whatever keeps a command from its end is said in words, and with a code."""
    try:
        yield
    except SetupStopped as stopped:
        if restoring:  # `doctor` gives some of the advice, and does not know of the backup.
            stopped.advice = _THEN_SETUP.sub("then run the same command again", stopped.advice)
        _stop(stopped, json_output)
    except (OSError, LocalStateUnavailable) as error:
        file = error.filename if isinstance(error, OSError) else state_directory()
        why = getattr(error, "strerror", None) or str(error) or type(error).__name__
        found, advice = f"{file} cannot be used ({why})", f"`ls -ld '{file}'` shows what is there, and whose it is."
        if file is None or getattr(error, "errno", None) in (errno.ENOSPC, errno.EDQUOT):
            found, advice = f"A file cannot be written ({why})", f"`df -H` shows whether a disk is full. {AGAIN}"
        _stop(SetupStopped("file_not_usable", found, advice), json_output)


def _somebody_is_here() -> bool:
    return sys.stdin.isatty()


def _require_ready(port: int | None, project: UUID | None, saved: setup_restore.Saved | None) -> None:
    """The problems that setup cannot repair, all at once."""
    chosen_folder()
    settings, file = doctor.own_settings(), installation.settings_file()
    if saved is not None:
        settings = None  # If there are some, they are of the same backup, or setup stops a little later.
        if project is not None:
            found = "The project comes from the backup"
            raise SetupStopped("project_already_chosen", found, "Run the command without `--project`.")
    elif settings is not None:  # They can still name the model and the port of the old computer.
        setup_restore.require_finished(Folder(chosen_folder()))
    if settings is not None and port not in (None, settings.bind_port):
        found = f"This installation uses the port {settings.bind_port}"
        raise SetupStopped("port_already_chosen", found, f"Change `bind_port` in `{file}`.")
    if settings is not None and project not in (None, settings.project_id):
        found = f"This installation uses the project {settings.project_id}"
        raise SetupStopped("project_already_chosen", found, f"First run `{move_away(file)}`.")
    # How much space it takes is known only later; see _agree.
    checks = [entry for entry in doctor.BEFORE_SETUP if entry[0] != "disk"]
    if saved is None:
        checks += [entry for entry in doctor.EVERYTHING if entry[0] == "files"]
        checks.append(("port", lambda: doctor.port_check(settings, port or doctor.PORT)))
    else:  # The port comes later. An installation that is here already can use it, and then no other port helps.
        checks.append(("files", doctor.files_before_restore))
    _require_no_problem(checks)


def _require_no_problem(checks: list[tuple[str, Callable[[], doctor.Check]]]) -> None:
    found = doctor.examine(checks)
    if any(check.name == "docker" and check.found == doctor.NO_ANSWER for check in found):
        _say("Docker does not answer yet. Setup waits up to a minute for it.")
        found = [doctor.docker_check(DOCKER_SECONDS) if check.name == "docker" else check for check in found]
    problems = [check for check in found if check.status == "PROBLEM" and check.stops_setup]
    if problems:
        words = "\n".join(f"{check.name}: {check.found}" for check in problems)
        raise SetupStopped("computer_not_ready", words, "\n".join(check.advice for check in problems))


def _address() -> str | None:
    file = installation.database_file()
    try:
        return installation.stored_database()
    except ValueError as error:
        found = f"{file} is not private, or there is no address in it"
        advice = f"If the address in it is right, run `chmod 600 '{file}'`. Otherwise run `{move_away(file)}`."
        raise SetupStopped(str(error), found, advice) from None


def _stored_database() -> str | None:
    stored = _address()
    # An empty one counts too: it means no database.
    if os.environ.get(installation.DATABASE_URL, stored) != stored:
        raise SetupStopped(
            "database_address_exported", "PANESTRIA_DATABASE_URL names another database than this installation",
            "Run `unset PANESTRIA_DATABASE_URL`, then the same command again.",
        )  # fmt: skip
    if stored is not None and (refused := doctor.refused_address(stored)) is not None:
        raise SetupStopped("invalid_database_url", *refused)
    return stored


def _missing_images(with_database: bool) -> list[str]:
    _say("Looking for the images.")
    try:
        missing = doctor.missing_images(DOCKER_SECONDS)
    except (OSError, TimeoutError):
        raise SetupStopped("docker_unavailable", doctor.NO_ANSWER, "Run `panestria doctor`.") from None
    return [image for image in missing if with_database or image != database.IMAGE]


def _agree(folder: Folder, images: list[str], parts: list[model_files.Part], yes: bool, backup: int = 0) -> None:
    """Say what is going to be downloaded, from where, and how large it is. Nothing is loaded without a yes."""
    downloads = [(_IMAGES[image][0], _IMAGES[image][1], "registry-1.docker.io (Docker Hub)") for image in images]
    if size := sum(part.size for part in parts if part.source is None):
        downloads.append((f"Local model {MODEL}", size, model_files.REGISTRY.removeprefix("https://")))
    needs = [(folder.path, model_files.missing_bytes(folder.path / "models", parts))]
    try:
        if images or backup:
            docker = doctor.image_folder(DOCKER_SECONDS)
            needs += [(docker, doctor.IMAGE_BYTES[image]) for image in images]
        if backup:  # At least this much, for its files and for the database. Only PostgreSQL knows how much exactly.
            needs += [(folder.path, backup), (docker, backup)]
    except (OSError, ValueError, KeyError) as error:
        found = doctor.NO_ANSWER if isinstance(error, OSError) else "Docker gives an answer that cannot be read"
        raise SetupStopped("docker_unavailable", found, "Run `panestria doctor`.") from None
    if (problem := doctor.disk_problem(needs)) is not None:
        raise SetupStopped("disk_space_required", *problem)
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


def _backup_command(folder: Folder, *, is_stored: bool = True) -> str:
    """How to save the database that setup has made. ``is_stored``: ``database.url`` names it.

    `panestria backup` saves only that one, with the settings and the token. Without all of them, there is PostgreSQL's
    own program, but `panestria setup --restore` cannot read its file.
    """
    if is_stored and _can_back_up():
        return "`panestria backup`"
    program = f"docker exec {database.name(folder.path)} pg_dump -U {database.USER} -Fc {database.DATABASE}"
    return f"`{program} > panestria-backup.dump`"


def _can_back_up() -> bool:
    settings = doctor.own_settings()
    return settings is not None and os.path.isfile(settings.token_file)


def _migrate(folder: Folder, url: str) -> None:
    try:
        current, head = db._state(url)
        if current == head:
            return
        if current is not None:
            command = "`panestria backup`" if _can_back_up() else "`pg_dump`"
            if database.belongs_to_setup(folder, url):
                command = _backup_command(folder)
            found = "The database belongs to an older version of Panestria"
            advice = f"Make a backup of it with {command}, then run `panestria db upgrade`."
            raise SetupStopped("database_schema_behind", found, advice)
        db._upgrade(db._alembic())
    except (db._Refused, ProfileRejected, AssetUnavailable, DatabaseUnavailable, psycopg.Error) as error:
        code, file = db._code(error), installation.database_file()
        found, advice = f"The tables of the database cannot be made ({code})", AGAIN
        if code == "database_schema_newer_than_package":
            found, advice = "A newer version of Panestria has changed the database", "Install that version again."
        elif code == "database_unavailable":
            found = f"The database that {file} names does not answer"
            start = "Start it"
            if database.may_be_here(folder.path, url) and database.container(folder.path) is not None:
                # It has the port of this address. But the owner can have a database of their own there.
                start = f"Start it; the one of setup starts with `docker start {database.name(folder.path)}`"
            advice = f"{start}. If it is gone, run `{move_away(file)}`, then the same command again."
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


def _leave_out_model(folder: Folder, models: Path) -> None:
    if models == folder.path / "models":
        model_files.require_own_folder(models)
        model_files.leave_out(folder, models)
    elif not models.is_dir() or {entry.name for entry in models.iterdir()} != {"blobs", "manifests"}:
        settings = doctor.own_settings()
        assert settings is not None  # They name this folder.
        raise SetupStopped("model_files_incomplete", *doctor.model_folder_refused(settings))


def _bring_model(folder: Folder, models: Path, parts: list[model_files.Part]) -> None:
    if not parts and model_files.has_manifest(models):
        return
    for source in sorted({str(part.source.parent.parent) for part in parts if part.source is not None}):
        _say(f"The model is copied from {source}.")
    with typer.progressbar(length=sum(part.size for part in parts), label="Model", file=sys.stderr) as bar:
        model_files.complete(folder, models, parts, bar.update)


def _owner_and_project(url: str, wanted: UUID | None, port: int | None, own_database: bool) -> tuple[UUID, UUID]:
    """For new settings. If the old ones were lost, everything that is saved belongs to a project in the database.

    A database that setup has not made can also have the project of another installation.
    """
    try:
        with open_database(url) as connection:
            found = connection.execute(
                "SELECT s.project_id, s.owner_id, s.created_at::date, count(r.id)"
                " FROM panestria.local_project_setup s LEFT JOIN panestria.ask_request r USING (project_id)"
                " GROUP BY s.project_id ORDER BY s.created_at"
            ).fetchall()
    except (DatabaseUnavailable, psycopg.Error):
        raise SetupStopped("database_unavailable", "The database does not answer", AGAIN) from None
    if wanted is not None and wanted not in {project for project, *_ in found}:
        advice = "Run the command without `--project`. It uses the one that is there, makes one, or names several."
        raise SetupStopped("project_unknown", f"There is no project {wanted} in the database", advice)
    if not found:
        return uuid4(), uuid4()
    if wanted is None and len(found) > 1:
        lines = [f"Project {project} is from {day} and has {asked} questions" for project, _, day, asked in found]
        more = "" if port is None else f" --port {port}"
        choices = [f"`panestria setup --project {project}{more}` uses it." for project, *_ in found]
        several = f"There is no {installation.settings_file()}, and the database has several projects"
        advice = "\n".join(["Choose one of them. For a new project, use a database without one.", *choices])
        raise SetupStopped("project_choice_required", "\n".join([several, *lines]), advice)
    project, owner, day, asked = next(row for row in found if wanted in (None, row[0]))
    how = "The new settings use it again." if own_database else "This installation uses it too."
    _say(f"The database has the project {project} from {day} with {asked} questions. {how}")
    return owner, project


def _prepare_owner(
    folder: Folder, url: str, models: Path, port: int, new: tuple[UUID, UUID] | None
) -> LocalApplicationSettings:
    """What `panestria local init` does. A later policy, for example after a Build setup, stays as it is.

    ``new``: the owner and the project of new settings. None if there are settings.
    """
    local = folder.path / "local"
    try:
        if new is None:
            known = doctor.own_settings()
            if known is not None and not os.path.lexists(known.token_file):
                if known.token_file.is_relative_to(folder.path):
                    folder.will_make(known.token_file)
                create_local_token(known.token_file)
                restart = " Restart Panestria, which still has the old one." if doctor.is_running() else ""
                _say(f"The token was lost, so there is a new one. Each browser needs a new code.{restart}")
            settings, _ = load_local_settings(local / "local.json")
        else:
            names = (".init.lock", "local.token", "local.json", "runtime")
            folder.will_make(local, *(local / name for name in names))
            with first_run_files(local, models, port, new) as settings:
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


def _set_up(
    folder: Folder, yes: bool, port: int | None, project: UUID | None, saved: setup_restore.Saved | None
) -> tuple[LocalApplicationSettings, dict[str, Any] | None]:
    stored = _stored_database()
    own_database, restored = database.belongs_to_setup(folder, stored), None
    if saved is None:
        setup_restore.require_finished(folder)
        models = _models_folder(folder)
    else:
        setup_restore.require_new(folder, saved, stored, own_database)
        _require_no_problem([("port", lambda: setup_restore.port_check(saved, port))])
        models = setup_restore.models_folder(folder, saved)
        _say(setup_restore.description(folder, saved))
    # The programs that load a backup are in the image of the database.
    images = _missing_images(own_database or saved is not None)
    without_model = doctor.runs_without_model()
    parts = [] if without_model else _missing_model(folder, models)
    _agree(folder, images, parts, yes, 0 if saved is None else saved.size)
    for image in images:
        _pull(image)
    if saved is not None:
        setup_restore.note(folder, saved)
    _say("Preparing the database.")
    url = database.provide(folder)
    os.environ[installation.DATABASE_URL] = url
    if saved is not None:
        _say("Bringing the backup back.")
        restored = setup_restore.bring_back(folder, saved, url, models, port)
    _migrate(folder, url)
    setup_restore.require_finished(folder, url)
    new = None if installation.settings_file().exists() else _owner_and_project(url, project, port, own_database)
    _say("Preparing the image for Builds.")
    _prepare_worker()
    if without_model:
        _leave_out_model(folder, models)
    else:
        _bring_model(folder, models, parts)
    _say("Preparing the settings.")
    settings = _prepare_owner(folder, url, models, port or doctor.PORT, new)
    folder.restoring = None
    if not without_model and not yes:  # Last, so that Ctrl+C at this question loses nothing.
        settings = _offer_graphics_card(settings)
    return settings, restored


def _offer_graphics_card(settings: LocalApplicationSettings) -> LocalApplicationSettings:
    """Ask once, and only a person. With ``--yes`` nobody is asked anything, and the card stays unused."""
    if settings.graphics_card is not None or settings.pin_model_manifest or not _somebody_is_here():
        return settings
    card = graphics_card.can_be_offered()
    if card is None or graphics_card.problem() is not None:  # After a repair of the driver it is offered again.
        return settings
    _say(f"This computer has a graphics card: {card.name}. With it, the local model can answer sooner.")
    _say("It then needs about 2.5 GB of the card's memory while it answers, and for five minutes after that.")
    use = typer.confirm("Use the graphics card?", default=False, err=True)
    _say(f"You can change this at any time with `panestria model graphics-card {'off' if use else 'on'}`.")
    settings = choose_graphics_card(installation.settings_file(), use)
    if use and doctor.is_running():
        _say("Restart Panestria now, so that it counts.")
    return settings


def _not_yet() -> list[str]:
    """Why Panestria would not start, or Ask would refuse questions at the moment, although everything is ready."""
    checks = doctor.examine(entry for entry in doctor.BEFORE_SETUP if entry[0] in ("start", "memory", "power"))
    return [f"{check.found}. {check.advice}" for check in checks if check.status == "PROBLEM"]


def setup_command(
    yes: _YES = False,
    port: Annotated[
        int | None,
        typer.Option("--port", min=1024, max=65535, help=f"Of Ask and the dashboard. Otherwise {doctor.PORT}."),
    ] = None,
    project: Annotated[
        UUID | None,
        typer.Option("--project", help="If the settings are lost: which project in the database the new ones use."),
    ] = None,
    restore: Annotated[
        Path | None,
        typer.Option("--restore", metavar="FILE", help="Begin with the data of this backup, if there is none here."),
    ] = None,
    json_output: _JSON = False,
) -> None:
    """Prepare everything that Ask and the dashboard need: database, images, local model and settings.

    A computer that is too small for the local model gets everything else.

    It asks before it downloads anything. Run it again after an interruption; it goes on where it stopped.
    """
    with _stops(json_output, restoring=restore is not None):
        saved = None if restore is None else setup_restore.read(restore)
        _require_ready(port, project, saved)
        with open_folder() as folder:
            settings, restored = _set_up(folder, yes, port, project, saved)
    notes, without_model = _not_yet(), doctor.runs_without_model()
    steps = ["panestria serve", 'panestria ask "What is a database?"', "panestria pair-code --scope agents"]
    if without_model:
        notes.insert(0, f"This computer is too small for the local model. {doctor.WITHOUT_MODEL}")
        steps.pop(1)
    if json_output:
        body = {"schema_version": 1, "status": "READY", "folder": str(folder.path), "dashboard": settings.origin}
        more = {} if restored is None else {"restored": restored}
        typer.echo(json.dumps({**body, "next_steps": steps, "notes": notes, **more}))
        return
    ask = "" if without_model else f"  2. {steps[1]}\n     Asks a question, in a second window.\n"
    typer.echo(f"""
Panestria is ready. Everything is in {folder.path}.

  1. {steps[0]}
     Starts the page{"" if without_model else " and Ask"}. Leave this window open.
{ask}  {len(steps)}. {settings.origin}
     The page for your agents, in your browser. It asks for a code: {steps[-1]}

If something does not work: panestria doctor""")
    if restored is not None:
        typer.echo("\n  - ".join([f"\nThe backup from {restored['created_at']} is back:", *restored["notices"]]))
    for note in notes:
        typer.echo(f"\nNow: {note}")


@model_app.command("pull")
def model_pull_command(yes: _YES = False, json_output: _JSON = False) -> None:
    """Bring the pinned local model to this computer, or complete it. Every file is compared with its SHA-256."""
    with _stops(json_output), open_folder() as folder:
        models = _models_folder(folder)
        parts = _missing_model(folder, models)
        _agree(folder, [], parts, yes)
        _bring_model(folder, models, parts)
    if json_output:
        typer.echo(json.dumps({"schema_version": 1, "status": "READY", "model": MODEL, "files_added": len(parts)}))
    else:
        typer.echo(f"The local model {MODEL} is complete.")


class OnOff(StrEnum):
    on = "on"
    off = "off"


@model_app.command("graphics-card")
def graphics_card_command(
    choice: Annotated[OnOff, typer.Argument(help="Whether the local model may use the graphics card.")],
    json_output: _JSON = False,
) -> None:
    """Let the local model use the Nvidia graphics card of this computer, or only the processor."""
    use = choice is OnOff.on
    with _stops(json_output):
        try:
            if use and (code := graphics_card.problem()) is not None:
                raise LocalApplicationRejected(code)
            choose_graphics_card(chosen_settings(None), use)
        except LocalApplicationRejected as error:
            # The commands of this file say a reason in words. Here the words are those of `panestria explain`.
            found, _, advice = EXPLANATIONS.get(error.code, f"The settings cannot be used ({error.code}).").partition(
                ". "
            )
            stopped = SetupStopped(error.code, found.removesuffix("."), advice or "Run `panestria doctor`.")
            raise stopped from None
    restart = doctor.is_running()
    if json_output:
        body = {"schema_version": 1, "status": "READY", "graphics_card": use, "restart_needed": restart}
        typer.echo(json.dumps(body))
        return
    typer.echo(f"The local model uses {'the graphics card' if use else 'only the processor'} from the next start on.")
    if restart:
        typer.echo("Restart Panestria now, so that it counts.")


def uninstall_command(
    delete_data: Annotated[
        bool,
        typer.Option(
            "--delete-data",
            help="Delete the database, the settings, the sign-ins of agents and the model too. It asks first.",
        ),
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", help="Remove the container without a question.")] = False,
) -> None:
    """Remove the container that setup has made. All data stays, unless you ask for its deletion."""
    with _stops(), open_folder(create=False) as folder:
        _uninstall(folder, delete_data, yes)


def _begins_to_answer(url: str) -> None:
    with httpx.stream("GET", url, timeout=2, trust_env=False):
        pass  # What the answer is does not matter, and it may never end.


def _require_unused(folder: Folder) -> None:
    """Nothing may lose its database, or the files that it reads, while it works."""
    settings = doctor.own_settings()
    host, port = ("127.0.0.1", doctor.PORT) if settings is None else (settings.bind_host, settings.bind_port)
    if service.is_installed_for(installation.folder(), folder.path):  # Also if it does not run now. It would again.
        found = "Panestria is installed as a service, which needs this installation"
        raise SetupStopped("service_is_installed", found, "Run `panestria service uninstall` first.")
    if doctor.is_running():
        raise SetupStopped("panestria_is_running", doctor.RUNNING, "End `panestria serve` first, with Ctrl+C.")
    if os.getuid() in doctor.users_listening(port):
        try:
            doctor._within(3, lambda: _begins_to_answer(f"http://{f'[{host}]' if ':' in host else host}:{port}/"))
        except (httpx.HTTPError, TimeoutError):
            found = f"A program of yours uses the port {port} and does not answer. It can be Panestria"
            advice = f"End it first; `ss -ltnp 'sport = :{port}'` shows its name."
            raise SetupStopped("panestria_may_be_running", found, advice) from None
    if database.is_used(folder.path):
        advice = "End what uses it, for example another command of Panestria, then run this one again."
        raise SetupStopped("database_in_use", "Another program is connected with the database", advice)


def _other_database(folder: Folder, address: str | None) -> str | None:
    """What to say about the database that stays, because setup has not made it for this installation. None: it has."""
    if address is None or database.belongs_to_setup(folder, address):
        return None
    file, place = installation.database_file(), database.folder_at(address)
    # The old place can also be a link to this folder.
    is_link = place is not None and os.path.realpath(place) == str(folder.path)
    if place is not None and not is_link and database.is_installation(place):
        return f"The database that {file} names belongs to the installation in {place}. It stays."
    if place is None and not folder.has_written(address):
        if database.may_be_here(folder.path, address):
            return f"The database that {file} names stays, unless it is the one in {database.name(folder.path)}."
        return f"The database that {file} names is yours. It stays, with Panestria's data in it."
    places = database.left_behind() if place is None else [place]
    if not places:
        _say("Docker has no database of this installation any more.")
        return None
    # The names in Docker come from the folder, so the database is found only from the old one.
    names = " or ".join(f"{database.name(old)}, made for the folder {old}" for old in places)
    found = f"The database of this installation {'may be' if place is None else 'is'} {names}"
    back = "move it back in place of the link" if is_link else "move it back"
    advice = (
        f"If you have moved the installation to {folder.path}, {back} and run the command there. "
        f"Otherwise run `{move_away(file)}` and then the command again; it leaves that database alone."
    )
    raise SetupStopped("installation_was_moved", found, advice)


def _dead_model_containers(*, remove: bool = False) -> list[str]:
    """The names of what a server of this installation has left behind, because it was killed."""
    model = ModelRuntime(
        doctor.models_folder(), doctor.runtime_folder() / "model", preserve_existing=True, threads=threads_for()
    )
    try:
        found = model.dead_containers()
        if remove and found:
            model.remove_dead_containers()
    except InferenceUnavailable as error:
        why, advice = f"The model's container of a killed server cannot be removed ({error.code})", AGAIN
        raise SetupStopped(error.code, why, f"Run `panestria doctor`. {advice}") from None
    return [str(container["Name"]).removeprefix("/") for container in found]


def _dead_agents(folder: Folder, *, remove: bool = False) -> list[str]:
    """What a killed server of this installation has left of agents, a line for each. They can still work."""
    try:
        found = agent_container.using(folder.path.resolve() / ROOT_FOLDER)
        if remove and not all([agent_container.remove(run) for run in {each.run for each in found}]):
            raise SandboxRejected("container_operation_failed")
    except SandboxRejected as error:
        why = f"The container of an agent of a killed server cannot be looked for or removed ({error})"
        raise SetupStopped(str(error), why, f"Run `panestria doctor`. {AGAIN}") from None
    agent, network = "an agent, or the sign-in to one, that has not ended", "the network between an agent and its gate"

    def what(each: agent_container.Left) -> str:
        return network if each.kind == "network" else "the gate of an agent" if each.name == each.run.gate else agent

    return [f"{each.kind} {each.name}: {what(each)}" for each in found]


def _agents_files(folder: Folder) -> tuple[list[Path], list[Path]]:
    """What goes with the data, and what stays: the copies of projects, because the work of the owner can be in them."""
    ours, copies = folder.path / ROOT_FOLDER, folder.path / COPIES_FOLDER
    inside = [Path(where, name) for where, names, _ in os.walk(ours) for name in names if not ours.is_symlink()]
    folder.require_open(copies, *(path for path in (ours, *inside) if os.path.lexists(path) and _is_of_another(path)))
    found = [path for path in (ours, copies) if path.is_dir() and not path.is_symlink()]
    goes = [path for path in found if path == ours or not any(path.iterdir())]
    return goes, [path for path in (ours, copies) if os.path.lexists(path) and path not in goes]


def _is_of_another(path: Path) -> bool:
    return path.lstat().st_uid != os.geteuid()


def _files_to_delete(folder: Folder, left: list[Path]) -> list[str]:
    """Everything that ``Folder.delete_made`` deletes, and ``left``. The files of the model are one line."""
    made, models = folder.made(), folder.path / "models"
    model = [path for path in made if path.is_relative_to(models)]
    lines = [f"file      {path}" for path in made if path not in model and not path.is_dir()]
    if model:
        size = sum(path.stat().st_size for path in model if path.is_file())
        lines.append(f"model     {models}: what setup has put there of {MODEL}, {round(size / MB)} MB")
    for path in made:
        if path.is_dir() and path not in model:
            lines.append(f"folder    {path}" + (", with everything in it" if folder.goes_whole(path) else ""))
    for path in left:
        if path not in made:
            what = f"folder    {path}, with everything in it" if path.is_dir() else f"file      {path}"
            lines.append(f"{what}, from an unfinished restore")
    return lines


def _delete_whole(path: Path) -> None:
    try:
        if path.name == COPIES_FOLDER:  # It was empty. If it is not any more, that stays.
            path.rmdir()
        elif not path.is_symlink():
            make_removable(path)
            shutil.rmtree(path)
    except OSError as error:
        why = f"{error.filename or path} cannot be deleted ({error.strerror}). The database is still there"
        raise SetupStopped("file_not_usable", why, AGAIN) from None


def _uninstall(folder: Folder, delete_data: bool, yes: bool) -> None:
    ours, address = database.name(folder.path), _address()
    _require_unused(folder)
    box, volume = database.container(folder.path) is not None, database.volume(folder.path) is not None
    doomed = [f"container {ours}"] if box else []
    doomed += [f"container {name}: the model of a server that was killed" for name in _dead_model_containers()]
    doomed += _dead_agents(folder)
    other_database, staying = _other_database(folder, address), list[Path]()
    of_agents, agents_stay = list[Path](), list[Path]()
    copies, copies_of_others, left = list[str](), list[str](), list[Path]()
    if delete_data:
        if other_database is not None:
            folder.leave_to_owner(folder.path / installation.database_file().name)
        # The database never holds the text of a question or an answer; see kernel/ask.py.
        kept = "what you have saved (memory, corrections, goals), your work with agents, and your questions' records"
        doomed += [f"volume    {ours}: {kept}"] if volume else []
        # One that setup has made for another installation is not touched at all.
        if address is not None and other_database is not None and database.folder_at(address) is None:
            unfinished = setup_restore.unfinished_databases(folder, address)
            copies = [copy for copy, is_mine in unfinished if is_mine]
            copies_of_others = [copy for copy, is_mine in unfinished if not is_mine]
        doomed += [f"database  {copy}: what a killed restore has left on your server" for copy in copies]
        left = left_in(folder.path)
        # Nobody can see whether a restore has left a closed one. Those of this user are opened when they are deleted.
        closed = [path for path in folder.path.glob(".*.restoring") if not os.access(path, os.R_OK | os.X_OK)]
        folder.require_open(*closed, *(path for path in left if path.lstat().st_uid != os.geteuid()))
        doomed += _files_to_delete(folder, left)
        of_agents, agents_stay = _agents_files(folder)
        for path in of_agents:
            what = "with everything in it: the sign-ins, the programs and the conversations of your agents"
            doomed.append(f"folder    {path}, {what if any(path.iterdir()) else 'empty'}")
        # Also those that an unfinished restore has put there: the owner can have gone on with them in another way.
        of_restore = (folder.path / name for name in ("build", "build.json", "research", "research.json"))
        staying = [path for path in of_restore if os.path.lexists(path)]
        if doomed:
            doomed.append(f"notes     {RECORD} and {LOCK} in {folder.path}, and then this folder, if it is empty")
    _say("\n  ".join(["This is removed:", *doomed]) if doomed else "There is nothing to remove.")
    if not delete_data:
        _say(f"This stays: {f'the data in the volume {ours}, and ' if volume else ''}{folder.path}.")
    elif (backups := folder.path / "backups").is_dir():
        _say(f"The backups in {backups} stay.")
    if staying:
        _say(f"The files of Build and research stay: {', '.join(map(str, staying))}. Your work can be in them.")
    if agents_stay:
        where = " and ".join(map(str, agents_stay))
        _say(f"What is in {where} stays. It belongs to your agents, and your work can be in it.")
    for copy in copies_of_others:
        _say(f"The database {copy}, which a killed restore has left on your server, belongs to another user. It stays.")
    _say("The program stays, and so do the Docker images and ~/.local/state/panestria.")
    if other_database is not None:
        _say(other_database)
    if not doomed:
        if delete_data:
            folder.restoring = None  # An interrupted restore into a database of the owner has made no file yet.
        return
    if delete_data and volume and not setup_restore.is_still_empty(folder, address):
        before = "" if other_database is None else f"`{move_away(installation.database_file())}` and "
        how = f"after {before}`panestria setup`, which starts the database again"
        if (found := database.container(folder.path)) is not None:
            start = "" if found["State"]["Running"] else f"after `docker start {ours}` "
            how = f"{start}with {_backup_command(folder, is_stored=other_database is None)}"
        _say(f"If you may need the data later, first make a backup {how}.")
    if delete_data:
        folder.require_deletable()
    if (delete_data or not yes) and not _somebody_is_here():
        advice = "Run the command in a terminal" + (" to delete data." if delete_data else ", or with `--yes`.")
        raise SetupStopped("consent_required", "Nobody can be asked for a yes here", advice)
    if delete_data:
        typed = typer.prompt(f"This cannot be undone. Type the name of the folder, {folder.path.name}", err=True)
        if typed != folder.path.name:
            raise SetupStopped("consent_required", "Nothing was removed", "The name was another one.")
    elif not yes and not typer.confirm("Remove it?", err=True):
        raise SetupStopped("consent_required", "Nothing was removed", "Run the command again when you want to.")
    _require_unused(folder)  # It can have been started while the question was open.
    if left:
        setup_restore.remove_left(left)  # First, because it can fail, and the backup still has all of it.
    if address is not None and other_database is None:
        folder.note_address(address)  # Without the container, this alone says whose it is.
    _dead_model_containers(remove=True)
    _dead_agents(folder, remove=True)
    for path in of_agents:  # Before the database, because it can fail.
        _delete_whole(path)
    database.remove_container(folder.path)
    if delete_data:
        # From here on, an interrupted uninstall leaves a database that setup would make anew.
        folder.database_unfinished = True
        if folder.has_made(installation.database_file().resolve()):
            installation.database_file().unlink(missing_ok=True)
        database.remove_volume(folder.path)
        if address is not None and copies:
            setup_restore.unfinished_databases(folder, address, remove=True)
        folder.restoring = None
        if kept_folders := folder.delete_made():
            _say("\n  ".join(["These folders stay, because there are other files in them:", *map(str, kept_folders)]))
    done = "The container was removed. The data is still here."
    if delete_data:
        rest = ["the files of Build and research"] if staying else []
        rest += [f"what is in {path}" for path in agents_stay]
        if volume or copies:
            rest = (["what is in the other database"] if other_database else []) + rest
        done = "Panestria's data was deleted" if volume or copies else "The files of this installation were deleted"
        done += f", but not {' and '.join(rest)}." if rest else "."
        if not volume and not copies:
            done += " No database was."
    typer.echo(done)
