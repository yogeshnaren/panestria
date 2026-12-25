"""End the Builds whose process was killed, or whose computer stopped, in the middle of their work.

Every process that works on a Build holds ``files.lock`` of the Build folder, shared, from before its claim until its
last record. The native worker that it starts holds it too. The kernel lets go of the lock when the process ends, and
not earlier: not when the process is slow or stopped, and not when its lease expires. Whoever holds the lock alone
therefore knows that nobody works on a Build that was started from this folder. A process id would prove less, because
it is used again.

This holds for one kernel and one lock file. A folder can also be shared with another computer or a container, or be
copied. So each attempt has a file that says where its process ran. Without that proof everything stays as it is, and a
note in the folder of the attempt says why. ``panestria build status`` shows it.

What was started from this folder is on disk before the database knows it: a folder for each attempt, a file for each
run of Mission Control, and a file for each container of a final check. A Build of another folder, or of another
computer with the same database, has none of them here, and is left alone.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable, Iterable
from contextlib import suppress
from functools import partial
from pathlib import Path
from typing import Any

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
from panestria.sandbox.runner import DockerSandbox, LaunchReconciliation, SandboxLaunchReference

Connect = Callable[[], psycopg.Connection[Any]]
Launch = tuple[str, float, Callable[[], LaunchReconciliation]]  # Its id, its age in seconds, and how to remove it.
# Two files in the folder of an attempt: where its process ran, and why nobody could end it.
CONTROLLER, NOTE = "controller", "not-ended"
_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
# ``docker create`` goes on when Panestria is killed, so a container can appear a little later. Nobody would start it.
_DOCKER_SETTLES_SECONDS = 10.0


def launch_records(attempt: Path) -> Path:
    """The containers of the final checks of an attempt that may exist. No worker can write here."""
    return attempt / "launches"


def record_controller(file: Path, root: Path) -> None:
    """Say that this process works on something. Do it before the database knows of the work."""
    atomic_write_json(file, _controller(root))
    sync_folder(file.parent)


def run_record(root: Path, plan_id: str) -> Path:
    """Says that Mission Control runs this plan from this folder. Make it before the run is claimed."""
    record = private_dir(root / "runs") / plan_id
    record_controller(record, root)
    return record


def _controller(root: Path) -> dict[str, Any]:
    lock, computer = (root / "files.lock").stat(), Path("/etc/machine-id")
    context = os.environ.get("DOCKER_CONTEXT")
    with suppress(OSError, ValueError, AttributeError):
        folder = Path(os.environ.get("DOCKER_CONFIG") or Path.home() / ".docker")
        context = context or json.loads((folder / "config.json").read_bytes()).get("currentContext")
    return {
        "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "computer": computer.read_text().strip() if computer.is_file() else "",
        "pid_namespace": os.readlink("/proc/self/ns/pid"),
        "lock": [lock.st_dev, lock.st_ino],
        "docker": [os.environ.get("DOCKER_HOST"), context],
    }


def _doubt(file: Path, root: Path) -> tuple[str | None, bool]:
    """Why ``files.lock`` does not prove that the process that wrote ``file`` has ended. And whether it ran before the
    computer was restarted."""
    try:
        then = json.loads(file.read_bytes())
    except (FileNotFoundError, ValueError):
        return "controller_not_recorded", False
    now = _controller(root)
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
    attempts, runs = _names(settings.root / "workspaces"), _names(settings.root / "runs")
    if not attempts and not runs:
        return
    try:
        actor = Actor(str(settings.owner_id), str(settings.project_id))
        with waiting_lock(settings.root / "files.lock", seconds=patience):
            folder = settings.root / "workspaces"
            recorded = [name for name in attempts if _names(launch_records(folder / name))]
            with connect() as c:
                interrupted = interrupted_attempts(UnitOfWork(c), actor, attempts, recorded)
            # Each one by itself: one that cannot be ended must not keep the others, or the new Build, from going on.
            left = [attempt for attempt in interrupted if not _end(settings.root, connect, actor, attempt)]
            for plan_id in runs:
                _return_run(settings.root, connect, actor, plan_id, left)
    except Exception:
        pass  # Another Build runs, or something does not answer. The new Build does not fail because of an old one.


def _names(folder: Path) -> list[str]:
    try:
        return sorted(path.name for path in folder.iterdir() if _ID.fullmatch(path.name))
    except (FileNotFoundError, NotADirectoryError):
        return []


def _end(root: Path, connect: Connect, actor: Actor, attempt: str) -> bool:
    folder = root / "workspaces" / attempt
    try:
        doubt, restarted = _doubt(folder / CONTROLLER, root)
        if doubt is None:
            doubt = _end_proven(root, connect, actor, attempt, restarted)
    except Exception:
        doubt = "end_unconfirmed"
    with suppress(OSError):
        if doubt is not None:
            atomic_write_json(folder / NOTE, doubt)
        else:
            (folder / NOTE).unlink(missing_ok=True)
    return doubt is None


def why_not_ended(root: Path, attempts: Iterable[str]) -> str | None:
    """What the last start has noted about one of these attempts."""
    for attempt in attempts:
        with suppress(OSError, ValueError):
            return str(json.loads((root / "workspaces" / attempt / NOTE).read_bytes()))
    return None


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


def _return_run(root: Path, connect: Connect, actor: Actor, plan_id: str, left: list[str]) -> None:
    """Without a return, Mission Control starts no other run of the project."""
    if _doubt(root / "runs" / plan_id, root)[0] is not None:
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
