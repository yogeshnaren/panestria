"""End the Builds whose process was killed, or whose computer stopped, in the middle of their work.

Every process that works on a Build holds ``files.lock`` of the Build folder, shared, from before its claim until its
last record. The native worker that it starts holds it too. The kernel lets go of the lock when the process ends, and
not earlier: not when the process is slow or stopped, and not when its lease expires. Whoever holds the lock alone
therefore knows that nobody works on a Build that was started from this folder. A process id would prove less, because
it is used again.

This holds for one kernel and one lock file. A folder can also be shared with another computer or a container, or be
copied, and someone can delete the lock file and so get a new one. So each attempt has a file that says where its
process ran and which file it had locked. Without that proof everything stays as it is, and a note says why.
``panestria build status`` shows it.

What was started from this folder is on disk before the database knows it: a folder for each attempt, a file for each
run of Mission Control, and a file for each container of a final check. A Build of another folder, or of another
computer with the same database, has none of them here, and is left alone.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import time
from collections.abc import Callable, Iterable
from contextlib import suppress
from functools import partial
from pathlib import Path
from typing import IO, Any

import psycopg

from panestria.config_build import BuildSettings
from panestria.contracts.invocation import InvocationBinding
from panestria.contracts.plan_run import PlanRunReturn
from panestria.execution.tool_authority import DurableToolAuthority
from panestria.fsutil import atomic_write_json, private_dir, sync_folder, waiting_lock
from panestria.kernel.errors import KernelDenied
from panestria.kernel.goals import Actor
from panestria.kernel.interruptions import end_attempt, interrupted_attempts
from panestria.kernel.plan_run import PlanRunStore
from panestria.kernel.uow import UnitOfWork
from panestria.sandbox.profiles import SandboxRejected
from panestria.sandbox.runner import DockerSandbox, LaunchReconciliation, SandboxLaunchReference

Connect = Callable[[], psycopg.Connection[Any]]
Launch = tuple[str, float, Callable[[], LaunchReconciliation]]  # Its id, its age in seconds, and how to remove it.
# Files in the folder of an attempt: where its process ran, that the owner can go on with it, and why it was not ended.
CONTROLLER, RETURNED, NOTE = "controller", "returned", "not-ended"
LOCK_REPLACED = "build_lock_replaced"
MACHINE_ID = Path("/etc/machine-id")
_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
# ``docker create`` goes on when Panestria is killed, so a container can appear a little later. Nobody would start it.
_DOCKER_SETTLES_SECONDS = 10.0


def launch_records(attempt: Path) -> Path:
    """The containers of the final checks of an attempt that may exist. No worker can write here."""
    return attempt / "launches"


def require_current_lock(root: Path, lock: IO[str]) -> None:
    """Begin nothing new when others lock another file than this process. They could not see that it works."""
    try:
        shown = (root / "files.lock").stat()
    except FileNotFoundError:
        raise KernelDenied(LOCK_REPLACED) from None
    if not os.path.samestat(shown, os.fstat(lock.fileno())):
        raise KernelDenied(LOCK_REPLACED)


def record_controller(file: Path, lock: IO[str]) -> None:
    """Say that this process, which holds ``lock``, works on something. Do it before the database knows of the work."""
    atomic_write_json(file, _controller(lock))
    sync_folder(file.parent)


def run_record(root: Path, plan_id: str, lock: IO[str]) -> Path:
    """Says that Mission Control runs this plan from this folder. Make it before the run is claimed."""
    require_current_lock(root, lock)
    record = private_dir(root / "runs") / plan_id
    record_controller(record, lock)
    return record


def leave_to_owner(attempt: Path) -> None:
    """Its process has returned, and the owner can go on with the work. No start ends it before the owner cancels it."""
    (attempt / RETURNED).touch()


def _computer() -> str:
    """Not the id itself: ``man machine-id`` asks for a keyed hash. Empty if the file has no id, only a placeholder."""
    try:
        identity = MACHINE_ID.read_text().strip()
    except OSError:
        return ""
    if re.fullmatch(r"[0-9a-f]{32}", identity) is None:
        return ""
    return hmac.digest(identity.encode(), b"panestria build controller", "sha256").hex()


def _controller(lock: IO[str]) -> dict[str, Any]:
    # Of the file that is open here. The path can show another one by now.
    held = os.fstat(lock.fileno())
    context = os.environ.get("DOCKER_CONTEXT")
    with suppress(OSError, ValueError, AttributeError):
        folder = Path(os.environ.get("DOCKER_CONFIG") or Path.home() / ".docker")
        context = context or json.loads((folder / "config.json").read_bytes()).get("currentContext")
    return {
        "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "computer": _computer(),
        "pid_namespace": os.readlink("/proc/self/ns/pid"),
        "lock": [held.st_dev, held.st_ino],
        "docker": [os.environ.get("DOCKER_HOST"), context],
    }


def _doubt(file: Path, lock: IO[str]) -> tuple[str | None, bool]:
    """Why ``lock``, held alone, does not prove that the process that wrote ``file`` has ended. And whether it ran
    before the computer was restarted."""
    now = _controller(lock)
    try:
        then = json.loads(file.read_bytes())
    except (OSError, ValueError):
        then = None
    if not isinstance(then, dict) or then.keys() != now.keys():
        return "controller_not_recorded", False
    if then["pid_namespace"] != now["pid_namespace"]:
        return "controller_in_another_pid_namespace", False
    if then["docker"] != now["docker"]:
        return "controller_used_another_docker", False
    if then["boot_id"] == now["boot_id"]:
        return (None if then["lock"] == now["lock"] else "controller_used_another_folder"), False
    # Another start of this computer, or another computer that shares the folder. A disk can get another number.
    if not now["computer"] or then["computer"] != now["computer"] or then["lock"][1] != now["lock"][1]:
        return "controller_on_another_computer", True
    return None, True


def end_interrupted_builds(settings: BuildSettings, connect: Connect, *, patience: float = 0) -> None:
    """Remove the recorded containers of interrupted Builds, and record that they were interrupted.

    Does nothing while any Build uses the folder. What cannot be confirmed, for example because Docker does not
    answer, stays as it is, and the next start tries again.
    """
    try:
        root, folder = settings.root, settings.root / "workspaces"
        attempts, runs = _names(folder), _names(root / "runs")
        if not attempts and not runs:
            return
        actor = Actor(str(settings.owner_id), str(settings.project_id))
        with waiting_lock(root / "files.lock", seconds=patience) as lock:
            recorded = [name for name in attempts if _names(launch_records(folder / name))]
            returned = [name for name in attempts if (folder / name / RETURNED).exists()]
            with connect() as c:
                interrupted = interrupted_attempts(UnitOfWork(c), actor, attempts, recorded, returned)
            # One whose container could not be removed comes last, and among those the one that was asked last. So none
            # holds up another for ever.
            interrupted.sort(key=lambda attempt: _last_asked(folder / attempt / NOTE))
            left, silent = [], False
            doubt: str | None
            for attempt in interrupted:
                if silent:
                    # If Docker hangs, each question takes half a minute, and a new Build waits for this lock.
                    # An older note stays as it is, with its time: this one was not asked now.
                    doubt = _read_note(folder / attempt / NOTE)
                    if doubt is None:
                        doubt = "another_container_unconfirmed"
                        _write_note(folder / attempt / NOTE, doubt)
                else:
                    doubt = _end(root, connect, actor, attempt, lock)
                    silent = doubt == "container_unconfirmed"
                    _write_note(folder / attempt / NOTE, doubt)
                if doubt is not None:
                    left.append(attempt)
            for plan_id in runs:
                with suppress(Exception):  # Each one by itself, too.
                    _return_run(root, connect, actor, plan_id, left, lock)
    except Exception:
        pass  # Another Build runs, or something does not answer. The new Build does not fail because of an old one.


def _names(folder: Path) -> list[str]:
    try:
        return sorted(path.name for path in folder.iterdir() if _ID.fullmatch(path.name))
    except (FileNotFoundError, NotADirectoryError):
        return []


def _write_note(note: Path, doubt: str | None) -> None:
    with suppress(OSError):
        if doubt is not None:
            atomic_write_json(note, doubt)
        else:
            note.unlink(missing_ok=True)


def _read_note(note: Path) -> str | None:
    try:
        return str(json.loads(note.read_bytes()))
    except (OSError, ValueError):
        return None


def _last_asked(note: Path) -> int:
    """When Docker did not confirm its container, or 0 if that was not the last answer."""
    with suppress(OSError):
        if _read_note(note) == "container_unconfirmed":
            return note.stat().st_mtime_ns
    return 0


def _run_note(root: Path, plan_id: str) -> Path:
    return root / "runs" / f"{plan_id}.{NOTE}"


def why_not_ended(root: Path, attempts: Iterable[str], plan_id: str | None) -> str | None:
    """What the last start has noted about one of these attempts, or about the run of this plan."""
    notes = [root / "workspaces" / attempt / NOTE for attempt in attempts]
    if plan_id is not None:
        notes.append(_run_note(root, plan_id))
    return next((doubt for note in notes if (doubt := _read_note(note)) is not None), None)


def _end(root: Path, connect: Connect, actor: Actor, attempt: str, lock: IO[str]) -> str | None:
    """Why it was not ended. By itself: one that cannot be ended must not keep the others from it."""
    try:
        doubt, restarted = _doubt(root / "workspaces" / attempt / CONTROLLER, lock)
        return _end_proven(root, connect, actor, attempt, restarted) if doubt is None else doubt
    except SandboxRejected:
        return "container_unconfirmed"
    except Exception:
        return "end_unconfirmed"


def _end_proven(root: Path, connect: Connect, actor: Actor, attempt: str, restarted: bool) -> str | None:
    records = launch_records(root / "workspaces" / attempt)
    launches = [*_tool_launches(root, connect, actor, attempt), *_check_launches(root, records)]
    # No container goes on when a computer restarts. If one runs, it was perhaps another computer after all.
    if restarted and any(DockerSandbox(root).is_running(launch_id) for launch_id, _, _ in launches):
        return "container_still_runs"
    containers = []
    for launch_id, age, remove in launches:
        observed = remove()
        if observed.status == "NOT_OBSERVED" and age < _DOCKER_SETTLES_SECONDS:
            time.sleep(min(_DOCKER_SETTLES_SECONDS - age, _DOCKER_SETTLES_SECONDS))
            observed = remove()
        if observed.status == "UNCONFIRMED":
            return "container_unconfirmed"
        containers.append({"launch_id": launch_id, "status": observed.status, "container_id": observed.container_id})
    with connect() as c:
        end_attempt(UnitOfWork(c), actor, attempt, containers)
    for name in _names(records):
        (records / name).unlink()
    return None


def _tool_launches(root: Path, connect: Connect, actor: Actor, attempt: str) -> list[Launch]:
    with connect() as c:
        rows = c.execute(
            "SELECT i.id::text,i.binding,l.launch_id::text,extract(epoch FROM clock_timestamp()-l.created_at)::float "
            "FROM panestria.worker_invocation i JOIN panestria.worker_invocation_launch l ON l.invocation_id=i.id "
            "WHERE i.attempt_id=%s AND i.state IN ('CLAIMED','UNKNOWN') ORDER BY i.id",
            (attempt,),
        ).fetchall()
    return [
        (
            launch_id,
            age,
            partial(
                DurableToolAuthority(connect, actor, identity).reconcile_launch,
                InvocationBinding.model_validate_json(json.dumps(binding)),
                root,
            ),
        )
        for identity, binding, launch_id, age in rows
    ]


def _check_launches(root: Path, records: Path) -> list[Launch]:
    launches: list[Launch] = []
    for name in _names(records):
        launch = SandboxLaunchReference(**json.loads((records / name).read_bytes()))
        age = time.time() - (records / name).stat().st_mtime
        launches.append((launch.launch_id, age, partial(DockerSandbox(root).reconcile_launch, launch)))
    return launches


def _return_run(root: Path, connect: Connect, actor: Actor, plan_id: str, left: list[str], lock: IO[str]) -> None:
    """Without a return, Mission Control starts no other run of the project."""
    doubt = _doubt(root / "runs" / plan_id, lock)[0]
    _write_note(_run_note(root, plan_id), doubt)
    if doubt is not None:
        return
    store = PlanRunStore()
    try:
        with connect() as c:
            claims = "SELECT 1 FROM panestria.build_worker_claim WHERE plan_id=%s AND attempt_id=ANY(%s::uuid[])"
            if c.execute(claims, (plan_id, left)).fetchone():
                return
            view = store.inspect(UnitOfWork(c), actor, plan_id, "")
            if view.state == "CLAIMED_UNCONFIRMED" and view.record is not None:
                returned = PlanRunReturn(
                    request_id=view.record.intent.request_id,
                    record_sha256=view.record.sha256(),
                    outcome="CONTROLLER_ERROR",
                    runner_status="INTERRUPTED",
                )
                store.finish(UnitOfWork(c), actor, plan_id, returned, "")
    except KernelDenied:
        return  # Of another project that uses the same folder.
    (root / "runs" / plan_id).unlink()
