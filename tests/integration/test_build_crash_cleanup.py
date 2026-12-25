"""A Build is killed, and the next start ends it. Real SIGKILL, PostgreSQL, Git and Docker; the worker is synthetic."""

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path
from uuid import uuid4

import httpx2 as httpx
import psycopg
import pytest
from test_background_run import setup as background_setup
from test_mission_build_run import intent, pair, wait_return
from test_mission_control_browser import configure
from test_native_plan_execution import native_plan as native_plan  # noqa: F401
from test_native_plan_execution import prepared_plan as prepared_plan  # noqa: F401
from test_owner_build_cli import contract, invoke, prepare, submit
from test_owner_build_cli import owner_cli as owner_cli  # noqa: F401
from typer.testing import CliRunner

from panestria.brokers.harness import claude_check
from panestria.cli.main import app
from panestria.config_build import load_build_settings
from panestria.contracts.goal import contract_sha256, load_contract
from panestria.contracts.plan import HandoffSubmission
from panestria.contracts.plan_run import PlanRunIntent
from panestria.execution import build_files, interrupted_builds
from panestria.execution.owner_build import OwnerBuild
from panestria.fsutil import waiting_lock
from panestria.kernel.errors import KernelDenied
from panestria.kernel.interruptions import interrupted_attempts
from panestria.kernel.plan_lifecycle import PlanLifecycle
from panestria.kernel.plan_run import PlanRunStore
from panestria.kernel.plan_store import PlanStore
from panestria.kernel.plan_submission import PlanSubmissionService
from panestria.kernel.uow import UnitOfWork
from panestria.sandbox.profiles import DEFAULT_IMAGE, SandboxRejected
from panestria.sandbox.runner import DockerSandbox
from sandbox_launch_support import docker

ROOT = Path(__file__).resolve().parents[2]
# With what a slow worker leaves, the final check takes so long that it can be killed.
CHECK = (
    "from pathlib import Path\nimport time\n"
    "notes = Path('/workspace/notes')\n"
    "if (notes / 'slow').exists() or 'slow' in (notes / 'build.txt').read_text(): time.sleep(45)\n"
    "assert Path('/workspace/calculator.py').read_text() == 'value = 43\\n'\n"
)
SLOW_CHECK = "; if [ -d notes ]; then echo slow >> notes/build.txt; fi"  # Only one worker of a plan has this path.
THEN = {
    "tool": "; mkdir -p notes; touch notes/slow; sleep 25",
    "check": "; mkdir -p notes; touch notes/slow",
    "final check": SLOW_CHECK,
}


@pytest.fixture
def build(owner_cli):  # noqa: F811
    f = owner_cli
    script = f.root / "reviewed/required.py"
    script.write_text(CHECK)
    f.cfg["checks"][0]["sha256"] = hashlib.sha256(script.read_bytes()).hexdigest()
    f.config.write_text(json.dumps(f.cfg))
    f.children, f.folders = [], set()
    yield f
    for child in f.children:
        child.kill()
        child.wait()
    f.folders.add(f.root / "reviewed")  # Final checks have it, and their own folder can be gone.
    for identity in containers(f):
        docker("rm", "--force", "--volumes", identity)


def containers(f) -> dict[str, tuple[str, str]]:
    """The containers that have a folder of this test, with their state and that folder. No other one is looked at."""
    for pattern in ("workspaces/*/*", "workspaces/*/*/final"):  # The second is of the last step of a plan.
        f.folders |= {folder for folder in f.root.glob(pattern) if folder.is_dir()}
    found = {}
    for folder in f.folders:
        listed = docker("ps", "--all", "--no-trunc", "--filter", f"volume={folder}", "--format", "{{.ID}} {{.State}}")
        for line in listed.splitlines():
            identity, state = line.split()
            found[identity] = (state, folder.name)
    return found


def start(f, phase, run="submit", within=(), **job):
    """A process that runs a Build. It has reached ``phase`` when this returns."""
    name = f.root.parent / ("job-" + uuid4().hex)
    ready = name.with_suffix(".ready")
    body = {"run": run, "config": str(f.config), "dsn": f.dsn, "phase": phase, "ready": str(ready), "base": f.base}
    name.write_text(json.dumps({**body, "then": THEN.get(phase, ""), **job}))
    child = subprocess.Popen(
        [*within, sys.executable, str(ROOT / "tests/fixtures/build_crash_child.py"), str(name)],
        env={"PATH": os.environ["PATH"], "HOME": str(f.root.parent), "PYTHONPATH": str(ROOT / "src")},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    f.children.append(child)
    if phase and run != "server":
        reach(f, child, phase, ready)
    return child, ready


def reach(f, child, phase, ready=None):
    until = time.monotonic() + 60
    while True:
        running = [folder for state, folder in containers(f).values() if state == "running"]
        if phase == "tool" and "work" in running and list(f.root.glob("workspaces/*/work/notes/slow")):
            return
        if phase == "check" and "verified" in running or phase == "final check" and "final" in running:
            return
        if ready is not None and ready.exists():
            return
        assert child.poll() is None, child.communicate()[1].decode()
        assert time.monotonic() < until, phase
        time.sleep(0.05)


def kill(child):
    child.kill()  # SIGKILL to this one process only.
    assert child.wait(10) == -signal.SIGKILL


def owner_of(f) -> OwnerBuild:
    return OwnerBuild(load_build_settings(f.config), f.dsn)


def end_interrupted(f, *, patience=0, **changed):
    owner = owner_of(f)
    settings = owner.settings.model_copy(update=changed)
    interrupted_builds.end_interrupted_builds(settings, owner.connect, patience=patience)


def rows(f, goal):
    with psycopg.connect(f.dsn) as c:
        return c.execute(
            "SELECT t.state,t.row_version,a.id::text,a.status,a.error_code,a.finished_at IS NOT NULL,"
            "ARRAY(SELECT i.state FROM panestria.worker_invocation i WHERE i.attempt_id=a.id ORDER BY i.id) "
            "FROM panestria.task t LEFT JOIN panestria.task_attempt a ON a.task_id=t.id "
            "WHERE t.goal_id=%s ORDER BY t.id",
            (goal,),
        ).fetchall()


def events(f, goal, kind="build.interrupted"):
    with psycopg.connect(f.dsn) as c:
        return [
            row[0]
            for row in c.execute(
                "SELECT payload FROM panestria.task_event WHERE goal_id=%s AND kind=%s ORDER BY seq", (goal, kind)
            )
        ]


def killed(f, phase, **job):
    document = contract(f, prepare(f))
    child, _ = start(f, phase, document=document, **job)
    kill(child)
    return document


def is_interrupted(f, goal):
    view = invoke(f, "status", goal)
    assert (view["task_state"], view["reason"]) == ("FAILED", "build_interrupted")
    [(state, _, _, status, error, finished, invocations)] = rows(f, goal)
    assert (state, error, finished) == ("FAILED", "build_interrupted", True) and status in {"LOST", "SUCCEEDED"}
    assert "CLAIMED" not in invocations
    [event] = events(f, goal)
    return event


@pytest.mark.parametrize(
    "phase", ["launch recorded", "tool", "between two tools", "check", "checks recorded", "create under way"]
)
def test_the_next_build_ends_a_killed_one(build, phase):
    f = build
    goal = (document := killed(f, phase))["goal_id"]
    assert invoke(f, "status", goal)["task_state"] in {"RUNNING", "VERIFYING"}  # As if it still ran.
    left = containers(f)
    assert len(left) == (phase in {"tool", "check"})
    before = events(f, goal, "lease.acquired")

    again = contract(f, document["autonomy_profile_ref"])
    assert submit(f, again)["task_state"] == "WAITING_APPROVAL"
    if phase == "create under way":
        time.sleep(4)  # Without the waiting, the container would be there now.
    assert containers(f) == {}
    event = is_interrupted(f, goal)
    launched = phase in {"tool", "check", "launch recorded", "create under way"}
    assert len(event["containers"]) == launched
    if left:
        assert [(c["status"], c["container_id"]) for c in event["containers"]] == [("REMOVED", *left)]
    assert events(f, goal, "lease.acquired") == before  # What had been recorded is still there.
    assert [entry["running_tasks"] for entry in invoke(f, "goals")["goals"] if entry["goal_id"] == goal] == [0]
    # The same request does not start again, and says why.
    replay = submit(f, document)
    assert (replay["replayed"], replay["reason"]) == (True, "build_interrupted")
    assert "reason" not in invoke(f, "status", again["goal_id"])
    is_interrupted(f, goal)  # Once, however often a Build starts.


def test_a_build_that_is_killed_before_its_claim_can_be_sent_again(build):
    f = build
    document = killed(f, "before the claim")
    assert rows(f, document["goal_id"]) == []
    result = submit(f, document)
    assert result["task_state"] == "WAITING_APPROVAL" and "replayed" not in result


def test_the_unfinished_work_stays_until_another_build_is_done(build):
    f = build
    document = killed(f, "tool")
    end_interrupted(f)
    is_interrupted(f, document["goal_id"])
    [work] = f.root.glob("workspaces/*/work/calculator.py")
    assert work.read_text() == "value = 43\n"
    submit(f, contract(f, document["autonomy_profile_ref"]))
    assert list((f.root / "workspaces").iterdir()) == []


@pytest.mark.parametrize("stopped", [False, True], ids=["running", "stopped"])
def test_a_build_that_another_process_runs_is_not_touched(build, stopped):
    """Not when its process does nothing at all, and its lease has expired."""
    f = build
    document = contract(f, prepare(f))
    child, _ = start(f, "tool", document=document)
    if stopped:
        child.send_signal(signal.SIGSTOP)
        with psycopg.connect(f.dsn) as c:
            c.execute("UPDATE panestria.task_attempt SET lease_expires_at=clock_timestamp() WHERE status='RUNNING'")
    before = rows(f, document["goal_id"]), containers(f)
    end_interrupted(f, patience=0.5)
    assert (rows(f, document["goal_id"]), containers(f)) == before and len(before[1]) == 1
    kill(child)
    end_interrupted(f)
    is_interrupted(f, document["goal_id"])
    assert containers(f) == {}


def test_a_native_worker_that_outlives_its_controller_is_not_taken_for_ended(build):
    f = build
    document = contract(f, prepare(f))
    child, ready = start(f, "native process", document=document)
    outlives(f, child, ready, document["goal_id"], 1)
    is_interrupted(f, document["goal_id"])


def outlives(f, child, ready, goal, count):
    """The native processes of a Build still work when its controller has been killed."""
    workers = native_processes(ready, count)
    try:
        kill(child)
        before = rows(f, goal)
        end_interrupted(f, patience=0.5)
        assert rows(f, goal) == before
    finally:
        for worker in workers:
            os.kill(worker, signal.SIGKILL)
    end_interrupted(f, patience=5)


def native_processes(ready, count):
    until = time.monotonic() + 30
    while len(found := [int(path.name.rpartition("-")[2]) for path in ready.parent.glob(ready.name + "-*")]) < count:
        assert time.monotonic() < until
        time.sleep(0.05)
    return found


def test_a_build_of_another_folder_or_project_is_not_touched(build, tmp_path):
    f = build
    document = killed(f, "tool")
    before = rows(f, document["goal_id"]), containers(f)
    other = tmp_path / "other"
    (other / "workspaces" / str(uuid4())).mkdir(parents=True, mode=0o700)
    end_interrupted(f, root=other)
    end_interrupted(f, project_id=uuid4())
    assert (rows(f, document["goal_id"]), containers(f)) == before
    assert list(f.root.glob("workspaces/*/not-ended")) == []  # It was not even tried.
    end_interrupted(f)
    is_interrupted(f, document["goal_id"])


NAMESPACE = ("unshare", "--user", "--map-current-user", "--pid", "--fork", "--kill-child", "--mount-proc")


def controller_of(f, goal) -> Path:
    return f.root / "workspaces" / rows(f, goal)[0][2] / "controller"


def pretend(f, goal, **changed):
    """That the process of the Build ran elsewhere, or before the computer was restarted."""
    record = controller_of(f, goal)
    record.write_text(json.dumps({**json.loads(record.read_text()), **changed}))


def is_left_alone(f, goal, reason, **settings):
    before = rows(f, goal), containers(f)
    end_interrupted(f, **settings)
    assert (rows(f, goal), containers(f)) == before and events(f, goal) == []
    assert invoke(f, "status", goal)["reason"] == reason


@pytest.mark.skipif(
    subprocess.run([*NAMESPACE, "true"], capture_output=True).returncode != 0, reason="no user namespaces here"
)
def test_a_process_in_another_pid_namespace_is_never_taken_for_ended(build):
    """As in a development container that uses the Docker of the computer."""
    f = build
    document = contract(f, prepare(f))
    child, _ = start(f, "tool", document=document, within=NAMESPACE)
    before = rows(f, document["goal_id"]), containers(f)
    end_interrupted(f, patience=0.5)  # It runs, and has the lock.
    assert (rows(f, document["goal_id"]), containers(f)) == before and len(before[1]) == 1
    kill(child)
    is_left_alone(f, document["goal_id"], "controller_in_another_pid_namespace", patience=5)


ELSEWHERE = {"boot_id": str(uuid4()), "computer": "ab" * 16}


@pytest.mark.parametrize(
    "changed,reason",
    [
        ({"pid_namespace": "pid:[1]"}, "controller_in_another_pid_namespace"),
        (ELSEWHERE, "controller_on_another_computer"),
        ({"boot_id": str(uuid4())}, "container_still_runs"),
        ({"docker": ["unix:///elsewhere.sock", None]}, "controller_used_another_docker"),
        ({"lock": [1, 1]}, "controller_used_another_folder"),
        ({"boot_id": str(uuid4()), "lock": [1, 1]}, "controller_on_another_computer"),
        (None, "controller_not_recorded"),
    ],
)
def test_without_proof_that_the_process_has_ended_everything_stays(build, changed, reason):
    f = build
    goal = killed(f, "tool")["goal_id"]
    record = controller_of(f, goal)
    original = record.read_text()
    if changed is None:
        record.unlink()
    else:
        pretend(f, goal, **changed)
    is_left_alone(f, goal, reason)
    assert [state for state, _ in containers(f).values()] == ["running"]
    record.write_text(original)
    end_interrupted(f)
    is_interrupted(f, goal)


@pytest.mark.parametrize("phase", ["tool", "check", "between two tools"])
def test_after_a_restart_of_the_computer_a_build_is_ended(build, phase):
    f = build
    goal = killed(f, phase)["goal_id"]
    pretend(f, goal, boot_id=str(uuid4()))
    for identity in containers(f):
        docker("kill", identity)
    end_interrupted(f)
    is_interrupted(f, goal)
    assert containers(f) == {}


def test_a_copy_of_the_folder_does_not_end_a_build_that_runs(build, tmp_path):
    f = build
    document = contract(f, prepare(f))
    start(f, "tool", document=document)
    shutil.copytree(f.root, copy := tmp_path / "copy")
    before = rows(f, document["goal_id"]), containers(f)
    end_interrupted(f, root=copy)
    assert (rows(f, document["goal_id"]), containers(f)) == before and len(before[1]) == 1
    [note] = copy.glob("workspaces/*/not-ended")
    assert json.loads(note.read_text()) == "controller_used_another_folder"


@contextmanager
def look_alikes(f, attempt):
    """Containers as of a worker of the same attempt, and as one that an old version has left."""
    launch = str(uuid4())
    labels = {"purpose": "worker", "attempt": attempt, "launch": launch}
    options = [part for name, value in labels.items() for part in ("--label", f"panestria.{name}={value}")]
    made = []
    try:
        for arguments in (options, ["--label", "panestria.purpose=worker"]):
            name = "panestria-worker-" + uuid4().hex
            made.append(docker("create", "--network=none", "--name", name, *arguments, DEFAULT_IMAGE, "true").strip())
        yield launch, made
        assert docker("inspect", "--format", "{{.State.Status}}", *made).split() == ["created", "created"]
    finally:
        for identity in made:
            docker("rm", "--force", "--volumes", identity)


def test_only_the_recorded_container_is_looked_at_and_removed(build, monkeypatch):
    f = build
    document = killed(f, "tool")
    [recorded], attempt = containers(f), rows(f, document["goal_id"])[0][2]
    asked, run = [], DockerSandbox._docker

    def note(self, args, **options):
        asked.append(args)
        return run(self, args, **options)

    with look_alikes(f, attempt) as (launch, others):
        # A worker can write such a file, but not where the records of the final checks are.
        for name in ("work", "verified"):
            planted = f.root / "workspaces" / attempt / name / "launches" / launch
            planted.parent.mkdir(parents=True)
            body = {"attempt_id": attempt, "launch_id": launch, "profile_sha256": "ab" * 32}
            planted.write_text(json.dumps({**body, "image_id": "sha256:" + "ab" * 32}))
        monkeypatch.setattr(DockerSandbox, "_docker", note)
        end_interrupted(f)
        is_interrupted(f, document["goal_id"])
        assert recorded not in containers(f)
    used = {argument for args in asked for argument in args}
    assert recorded in used and not used & {*others, launch, "label=panestria.launch=" + launch}
    assert all("filter" in args[-2] for args in asked if args[0] == "ps")


@pytest.mark.parametrize("phase", ["tool", "check"])
@pytest.mark.parametrize("cancelled", [False, True], ids=["killed", "cancelled and killed"])
def test_what_docker_does_not_confirm_waits_for_the_next_start(build, monkeypatch, phase, cancelled):
    f = build
    document = contract(f, prepare(f))
    child, _ = start(f, phase, document=document)
    goal = document["goal_id"]
    if cancelled:
        child.send_signal(signal.SIGSTOP)  # Otherwise it stops by itself.
        invoke(f, "cancel", goal, str(rows(f, goal)[0][1]))
    kill(child)
    before = rows(f, goal)[0][:6]

    def gone(*_args, **_options):
        raise SandboxRejected("container_runtime_unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(DockerSandbox, "_docker", gone)
        end_interrupted(f)
    assert rows(f, goal)[0][:6] == before and events(f, goal) == [] and len(containers(f)) == 1
    assert invoke(f, "status", goal)["reason"] == "container_unconfirmed"
    end_interrupted(f)
    assert containers(f) == {} and len(events(f, goal)) == 1
    if cancelled:
        assert invoke(f, "status", goal)["task_state"] == "CANCELLED"
    else:
        is_interrupted(f, goal)
    end_interrupted(f)
    assert len(events(f, goal)) == 1


def test_a_clean_up_that_is_killed_is_done_by_the_next_one(build):
    f = build
    document = killed(f, "check")
    child, _ = start(f, "cleaning up", document=contract(f, document["autonomy_profile_ref"]))
    assert containers(f) == {} and invoke(f, "status", document["goal_id"])["task_state"] == "RUNNING"
    kill(child)
    end_interrupted(f)
    is_interrupted(f, document["goal_id"])


@pytest.mark.parametrize(
    "task,attempt,approval,expected",
    [
        ("RUNNING", "RUNNING", False, True),
        ("VERIFYING", "RUNNING", False, True),
        ("VERIFYING", "SUCCEEDED", False, True),
        ("VERIFYING", "SUCCEEDED", True, False),  # The owner has approved, and the merge is under way.
        ("WAITING_APPROVAL", "SUCCEEDED", True, False),
        ("RECONCILING", "RUNNING", False, False),  # A conflict, which the owner has to look at.
        ("COMPLETED", "SUCCEEDED", True, False),
        ("FAILED", "FAILED", False, False),
        ("CANCELLED", "CANCELLED", False, False),
    ],
)
def test_which_builds_look_interrupted(build, monkeypatch, task, attempt, approval, expected):
    f = build
    monkeypatch.setattr(build_files, "_delete_unused", lambda *_: None)
    document = contract(f, prepare(f))
    submit(f, document)
    owner, identity = owner_of(f), rows(f, document["goal_id"])[0][2]
    with owner.connect() as c:
        c.execute("SET LOCAL session_replication_role=replica")
        c.execute("UPDATE panestria.task SET state=%s WHERE goal_id=%s", (task, document["goal_id"]))
        c.execute("UPDATE panestria.task_attempt SET status=%s WHERE id=%s", (attempt, identity))
        if not approval:
            c.execute("DELETE FROM panestria.approval_request WHERE goal_id=%s", (document["goal_id"],))
        found = interrupted_attempts(UnitOfWork(c), owner.actor, [identity], [], [])
        assert found == ([identity] if expected else [])
        assert interrupted_attempts(UnitOfWork(c), owner.actor, [], [], []) == []
        c.rollback()


def another_plan(f, owner, plan):
    """The same work once more, with a new goal."""
    with owner.connect() as c:
        policy = c.execute("SELECT body FROM panestria.goal_contract WHERE goal_id=%s", (plan.goal_id,)).fetchone()[0]
        inventory = PlanStore().get(UnitOfWork(c), owner.actor, plan.plan_id).inventory
    document = {**policy, "goal_id": str(uuid4())}
    ids = {node.task_id: str(uuid4()) for node in plan.nodes}
    again = plan.model_copy(
        update={
            "plan_id": str(uuid4()),
            "goal_id": document["goal_id"],
            "contract_sha256": contract_sha256(load_contract(document)),
            "nodes": tuple(
                node.model_copy(
                    update={"task_id": ids[node.task_id], "depends_on": tuple(ids[task] for task in node.depends_on)}
                )
                for node in plan.nodes
            ),
        }
    )
    with owner.connect() as c:
        staged = PlanSubmissionService().stage(UnitOfWork(c), owner.actor, document, again, inventory, again.plan_id)
    with owner.connect() as c:
        PlanStore().accept(UnitOfWork(c), owner.actor, again.plan_id, staged.effect_digest, accept_plan=True)
    return again


def held(f, plan):
    with psycopg.connect(f.dsn) as c:
        return c.execute(
            "SELECT count(*) FROM panestria.build_active_worker_claim WHERE plan_id=%s", (plan.plan_id,)
        ).fetchone()[0]


@pytest.fixture
def planned(build, prepared_plan):  # noqa: F811
    f, owner, _, plan = prepared_plan
    return f, owner, plan


@pytest.mark.parametrize("phase,claims", [("tool", 2), ("before the handoff", 2), ("checks recorded", 1)])
def test_a_killed_plan_gives_its_places_back(planned, phase, claims):
    f, owner, plan = planned
    child, _ = start(f, phase, "plan", plan_id=plan.plan_id)
    time.sleep(1)  # For the other worker.
    kill(child)
    assert held(f, plan) == claims
    end_interrupted(f)
    assert held(f, plan) == 0 and containers(f) == {}
    progress = owner.progress(plan.goal_id)
    assert progress["attention_reason"] == "BUILD_INTERRUPTED", progress
    assert owner.status(plan.goal_id)["reason"] == "build_interrupted"
    assert len(events(f, plan.goal_id)) == claims
    again = another_plan(f, owner, plan)
    child, _ = start(f, None, "plan", plan_id=again.plan_id)
    assert child.wait(60) == 0, child.communicate()
    assert owner.status(again.goal_id)["task_state"] == "WAITING_APPROVAL"


def go_on(ready):
    Path(f"{ready}-go").touch()


def test_a_replaced_lock_file_ends_no_build_that_runs(planned):
    """Someone deletes ``files.lock`` of a plan that runs, and another start makes a new one."""
    f, owner, plan = planned
    child, ready = start(f, "before the last claim", "plan", plan_id=plan.plan_id)
    (f.root / "files.lock").unlink()
    end_interrupted(f)
    go_on(ready)
    reach_or_end(f, child)
    end_interrupted(f)
    assert events(f, plan.goal_id) == []
    # The plan has claimed nothing more, and can be run again.
    assert child.wait(60) == 0 and held(f, plan) == 0
    child, _ = start(f, None, "plan", plan_id=plan.plan_id)
    assert child.wait(120) == 0 and owner.status(plan.goal_id)["task_state"] == "WAITING_APPROVAL"


def reach_or_end(f, child):
    """Wait for the final check of a plan, or for the end of its process."""
    until = time.monotonic() + 60
    while child.poll() is None and "final" not in [folder for _, folder in containers(f).values()]:
        assert time.monotonic() < until
        time.sleep(0.05)


def test_a_start_that_waited_for_a_replaced_lock_ends_nothing(build, monkeypatch):
    """It gets a lock that nobody else holds, but the Build that runs holds the new file at the same path."""
    f = build
    document = contract(f, prepare(f))
    with waiting_lock(f.root / "files.lock") as old:
        (f.root / "files.lock").unlink()
        start(f, "tool", document=document)
        before = rows(f, document["goal_id"]), containers(f)
        monkeypatch.setattr(interrupted_builds, "waiting_lock", lambda *_, **options: nullcontext(old))
        end_interrupted(f)
    assert (rows(f, document["goal_id"]), containers(f)) == before and len(before[1]) == 1
    assert invoke(f, "status", document["goal_id"])["reason"] == "controller_used_another_folder"


@pytest.mark.parametrize("replaced", [False, True], ids=["deleted", "replaced"])
def test_no_claim_without_the_lock_that_others_see(build, replaced):
    f = build
    identity = str(uuid4())
    with waiting_lock(f.root / "files.lock", shared=True) as lock:
        (f.root / "files.lock").unlink()
        if replaced:
            (f.root / "files.lock").touch()
        with pytest.raises(KernelDenied, match="build_lock_replaced"):
            build_files.begin_attempt(f.root, identity, lock)
        with pytest.raises(KernelDenied, match="build_lock_replaced"):
            interrupted_builds.run_record(f.root, identity, lock)
    assert not (f.root / "workspaces" / identity).exists() and not (f.root / "runs" / identity).exists()


def test_a_build_whose_lock_was_replaced_deletes_nothing(build):
    """It cannot see who else uses the files. The next Build deletes them."""
    f = build
    owner = owner_of(f)
    (old := build_files.base_copies(f.root) / ("0" * 40)).mkdir()
    with build_files.build_files(owner.settings, owner.connect):
        (f.root / "files.lock").unlink()
    assert old.exists()
    with build_files.build_files(owner.settings, owner.connect):
        pass
    assert not old.exists()


def cancel_plan(owner, plan):
    with owner.connect() as c:
        return PlanLifecycle().cancel(UnitOfWork(c), owner.actor, plan.plan_id, plan.sha256())


def is_withdrawn(f, owner, plan):
    """The owner's cancellation is complete: every place is free, and another plan can work."""
    assert held(f, plan) == 0 and containers(f) == {}
    assert {row[0] for row in rows(f, plan.goal_id)} <= {"CANCELLED", "COMPLETED"}
    again = another_plan(f, owner, plan)
    child, _ = start(f, None, "plan", plan_id=again.plan_id)
    assert child.wait(60) == 0 and owner.status(again.goal_id)["task_state"] == "WAITING_APPROVAL"


@pytest.mark.parametrize("phase", ["tool", "between two tools", "before the handoff"])
def test_a_plan_that_was_cancelled_and_then_killed_gives_its_places_back(planned, phase):
    f, owner, plan = planned
    child, _ = start(f, phase, "plan", plan_id=plan.plan_id)
    time.sleep(3)  # For the other worker.
    child.send_signal(signal.SIGSTOP)  # Otherwise it stops by itself.
    assert cancel_plan(owner, plan).held_claims == 2
    end_interrupted(f)
    assert held(f, plan) == 2 and events(f, plan.goal_id) == []  # It still has a process.
    kill(child)
    end_interrupted(f)
    assert len(events(f, plan.goal_id)) == 2
    is_withdrawn(f, owner, plan)


def test_a_plan_that_was_stopped_with_ctrl_c_gives_its_places_back(planned):
    """Nobody kills it. It stops its workers, but it does not know how their tools have ended."""
    f, owner, plan = planned
    child, _ = start(f, "tool", "plan", plan_id=plan.plan_id)
    time.sleep(1)
    child.send_signal(signal.SIGINT)
    assert child.wait(90) != 0 and held(f, plan) == 2
    end_interrupted(f)
    is_withdrawn(f, owner, plan)


@pytest.mark.parametrize("stop", [signal.SIGINT, signal.SIGTERM])
def test_a_server_that_was_stopped_during_a_run_leaves_no_places_taken(planned, stop):
    f, owner, plan = planned
    route = f"/v1/mission/build/plans/{plan.plan_id}/run"
    with server(f, owner, "tool") as (child, client, headers):
        assert client.post(route, json=intent(plan), headers=headers).status_code == 200
        reach(f, child, "tool")
        time.sleep(1)
        child.send_signal(stop)
        child.wait(60)
    end_interrupted(f, patience=5)
    is_withdrawn(f, owner, plan)


def test_the_native_workers_of_a_plan_that_outlive_it_are_not_taken_for_ended(planned):
    f, _, plan = planned
    child, ready = start(f, "native process", "plan", plan_id=plan.plan_id)
    outlives(f, child, ready, plan.goal_id, 2)
    assert held(f, plan) == 0 and len(events(f, plan.goal_id)) == 2


@pytest.mark.parametrize("run", ["plan", "integrate"])
def test_a_plan_that_is_killed_during_its_final_check(planned, run):
    f, _, plan = planned
    child, _ = start(f, "final check", run, plan_id=plan.plan_id)
    kill(child)
    [container] = containers(f)
    assert held(f, plan) == 1
    end_interrupted(f)
    [event] = events(f, plan.goal_id)
    assert [(c["status"], c["container_id"]) for c in event["containers"]] == [("REMOVED", container)]
    assert held(f, plan) == 0 and containers(f) == {}


def test_a_background_run_that_is_killed_gives_its_place_back(planned, prepared_plan, native_plan, monkeypatch):  # noqa: F811
    f, owner, plan = planned
    request = background_setup(prepared_plan, native_plan, monkeypatch)[4]
    child, _ = start(f, "tool", "background", item=request.item_id)
    kill(child)
    assert held(f, plan) == 1 and len(containers(f)) == 1
    end_interrupted(f)
    assert held(f, plan) == 0 and containers(f) == {} and len(events(f, plan.goal_id)) == 1
    assert owner.status(plan.goal_id)["reason"] == "build_interrupted"


@contextmanager
def another_build_runs(f):
    """So nothing is deleted when a Build is done."""
    with waiting_lock(f.root / "files.lock", shared=True):
        yield


def docker_fails(patch, step, when=lambda args: True):
    """Docker refuses ``step`` for the containers of final checks."""
    run, checks = DockerSandbox._docker, []

    def docker_(self, args, **options):
        if args[0] == "create" and any("/runtime/verify-launch.py" in part for part in args):
            checks.append(args)
        if args[0] == step and checks and when(args):
            raise SandboxRejected("container_operation_failed")
        return run(self, args, **options)

    patch.setattr(DockerSandbox, "_docker", docker_)


def test_a_build_that_failed_by_itself_is_not_called_interrupted(build, monkeypatch):
    f = build
    document = contract(f, prepare(f))
    with another_build_runs(f), monkeypatch.context() as patch:
        docker_fails(patch, "create")
        assert submit(f, document, expected=1)["task_state"] == "FAILED"
    before = rows(f, document["goal_id"])
    assert [path.parent.name for path in f.root.glob("workspaces/*/launches/*")] == ["launches"]
    end_interrupted(f)
    assert rows(f, document["goal_id"]) == before and events(f, document["goal_id"]) == []
    assert "reason" not in invoke(f, "status", document["goal_id"])
    assert list(f.root.glob("workspaces/*/launches/*")) == []


def test_a_check_container_that_docker_did_not_remove_keeps_its_record(build, monkeypatch):
    f = build
    document = contract(f, prepare(f))
    with monkeypatch.context() as patch:
        docker_fails(patch, "rm")
        assert submit(f, document, expected=1)["task_state"] == "FAILED"
    [record] = f.root.glob("workspaces/*/launches/*")
    [container] = containers(f)
    again = submit(f, contract(f, document["autonomy_profile_ref"]))
    assert again["task_state"] == "WAITING_APPROVAL" and container not in containers(f)
    assert not record.exists() and list((f.root / "workspaces").iterdir()) == []
    assert events(f, document["goal_id"]) == []


def test_a_verified_node_whose_handoff_failed_is_left_to_the_owner(planned, native_plan, monkeypatch):  # noqa: F811
    """Its process was never killed: one transaction failed, and ``plan run`` returned."""
    f, owner, plan = planned
    runner, handoff, failed = native_plan[1], PlanStore.handoff, []

    def fails_once(self, *args, **options):
        if not failed:
            failed.append(args)
            raise psycopg.errors.LockNotAvailable("lock timeout")
        return handoff(self, *args, **options)

    with another_build_runs(f), monkeypatch.context() as patch:
        patch.setattr(PlanStore, "handoff", fails_once)
        assert runner.run(plan.plan_id, public_subscription_run=True)["status"] == "STOPPED"
    end_interrupted(f)
    assert events(f, plan.goal_id) == [] and held(f, plan) == 1
    assert "reason" not in owner.status(plan.goal_id)
    with owner.connect() as c:
        [(task, version, digest)] = c.execute(
            "SELECT t.id::text,t.row_version,e.sha256 FROM panestria.task t "
            "JOIN panestria.build_evidence e ON e.task_id=t.id WHERE t.goal_id=%s AND t.state='VERIFYING'",
            (plan.goal_id,),
        ).fetchall()
        submission = HandoffSubmission(
            handoff_id=str(uuid4()),
            plan_id=plan.plan_id,
            task_id=task,
            expected_task_version=version,
            evidence_sha256=digest.strip(),
        )
        PlanStore().handoff(UnitOfWork(c), owner.actor, submission, runner.evidence)
        # Or the owner withdraws the plan. Then the next start frees the place.
        c.rollback()
    cancel_plan(owner, plan)
    end_interrupted(f)
    is_withdrawn(f, owner, plan)


def claimed_run(f, owner, plan):
    """What a server has recorded when it is killed after the claim of the run, and before one of a worker."""
    store, body = PlanRunStore(), PlanRunIntent.model_validate(intent(plan))
    with owner.connect() as c:
        store.request(UnitOfWork(c), owner.actor, plan.plan_id, body, "ab" * 32)
    with waiting_lock(f.root / "files.lock", shared=True) as lock:
        record = interrupted_builds.run_record(f.root, plan.plan_id, lock)
    with owner.connect() as c:
        store.claim(UnitOfWork(c), owner.actor, plan.plan_id, body.request_id, "ab" * 32)
    return record


def run_state(owner, plan):
    with owner.connect() as c:
        return PlanRunStore().inspect(UnitOfWork(c), owner.actor, plan.plan_id, "ab" * 32).state


@pytest.mark.parametrize("damage", ["{}", "[]", "", "folder", "lock"])
def test_a_damaged_record_of_a_run_does_not_block_the_others(planned, damage):
    f, owner, plan = planned
    record = json.loads(claimed_run(f, owner, plan).read_text())
    other = f.root / "runs" / "00000000-0000-4000-8000-000000000000"  # Before the good one.
    if damage == "folder":
        other.mkdir()
    elif damage == "lock":
        other.write_text(json.dumps({**record, "boot_id": str(uuid4()), "lock": None}))
    else:
        other.write_text(damage)
    end_interrupted(f)
    if damage != "lock":
        note = other.with_name(other.name + ".not-ended")
        assert json.loads(note.read_text()) == "controller_not_recorded"
    assert run_state(owner, plan) == "RETURN_RECORDED"


def test_a_run_that_is_left_alone_says_why(planned):
    f, owner, plan = planned
    record = claimed_run(f, owner, plan)
    original = record.read_text()
    record.write_text(json.dumps({**json.loads(original), "pid_namespace": "pid:[1]"}))
    end_interrupted(f)
    assert run_state(owner, plan) == "CLAIMED_UNCONFIRMED"
    assert owner.status(plan.goal_id)["reason"] == "controller_in_another_pid_namespace"
    record.write_text(original)
    end_interrupted(f)
    assert run_state(owner, plan) == "RETURN_RECORDED" and "reason" not in owner.status(plan.goal_id)
    assert list((f.root / "runs").iterdir()) == []


def test_a_folder_that_cannot_be_read_stops_no_new_build(build):
    f = build
    (runs := f.root / "runs").mkdir(mode=0o000)
    try:
        assert submit(f, contract(f, prepare(f)))["task_state"] == "WAITING_APPROVAL"
    finally:
        runs.chmod(0o700)


def reasons(f, plan):
    notes = [f.root / "workspaces" / row[2] / "not-ended" for row in rows(f, plan.goal_id) if row[2]]
    return sorted(json.loads(note.read_text()) for note in notes if note.exists())


def test_docker_that_does_not_answer_is_asked_once(planned, monkeypatch):
    """Each question takes 30 seconds then, and a new Build waits for 60."""
    f, owner, plan = planned
    child, _ = start(f, "tool", "plan", plan_id=plan.plan_id)
    time.sleep(1)
    kill(child)
    asked = []

    def silent(_self, args, **_options):
        asked.append(args)
        raise SandboxRejected("container_runtime_unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(DockerSandbox, "_docker", silent)
        end_interrupted(f)
    assert len(asked) == 1 and held(f, plan) == 2
    assert reasons(f, plan) == ["another_container_unconfirmed", "container_unconfirmed"]
    end_interrupted(f)
    assert reasons(f, plan) == [] and held(f, plan) == 0 and containers(f) == {}


def test_a_container_that_cannot_be_removed_does_not_block_the_others_for_ever(planned, monkeypatch):
    f, owner, plan = planned
    child, _ = start(f, "tool", "plan", plan_id=plan.plan_id)
    time.sleep(1)
    kill(child)
    run, stuck = DockerSandbox._docker, []

    def docker_(self, args, **options):
        if args[0] == "rm" and (not stuck or args[-1] in stuck):
            stuck.append(args[-1])
            raise SandboxRejected("container_operation_failed")
        return run(self, args, **options)

    with monkeypatch.context() as patch:
        patch.setattr(DockerSandbox, "_docker", docker_)
        end_interrupted(f)
        assert held(f, plan) == 2
        end_interrupted(f)
    assert held(f, plan) == 1 and [*containers(f)] == stuck[:1]
    end_interrupted(f)
    assert held(f, plan) == 0


def both_work(f, plan):
    child, _ = start(f, "tool", "plan", plan_id=plan.plan_id)
    until = time.monotonic() + 30
    while len(containers(f)) < 2:
        assert time.monotonic() < until
        time.sleep(0.1)
    time.sleep(1)
    kill(child)


def test_one_that_can_be_removed_again_does_not_wait_for_one_that_cannot(planned, monkeypatch):
    """Docker was away for two starts. Then it works, but does not remove the first container."""
    f, owner, plan = planned
    both_work(f, plan)
    run, away, stuck = DockerSandbox._docker, True, []

    def docker_(self, args, **options):
        if away:
            raise SandboxRejected("container_operation_failed")
        if args[0] == "rm" and (not stuck or args[-1] in stuck):
            stuck.append(args[-1])
            raise SandboxRejected("container_operation_failed")
        return run(self, args, **options)

    with monkeypatch.context() as patch:
        patch.setattr(DockerSandbox, "_docker", docker_)
        end_interrupted(f)
        end_interrupted(f)
        notes = [json.loads(note.read_bytes()) for note in f.root.glob(f"workspaces/*/{interrupted_builds.NOTE}")]
        assert held(f, plan) == 2 and notes == ["container_unconfirmed"] * 2
        away = False
        end_interrupted(f)
        end_interrupted(f)
        assert held(f, plan) == 1 and [*containers(f)] == stuck[:1]
    end_interrupted(f)
    assert held(f, plan) == 0 and containers(f) == {}


def test_a_worker_of_a_plan_that_failed_by_itself_gives_its_place_back(planned):
    """Killed after the end of the worker was recorded, and before the end of its tool was."""
    f, owner, plan = planned
    both_work(f, plan)
    attempts = "attempt_id IN (SELECT a.id FROM panestria.task_attempt a JOIN panestria.task t ON t.id=a.task_id "
    attempts += "WHERE t.goal_id=%s)"
    with psycopg.connect(f.dsn) as c:
        c.execute(
            "UPDATE panestria.worker_invocation SET state='UNKNOWN',finished_at=clock_timestamp() "
            "WHERE binding->>'kind'='native-proposal' AND " + attempts,
            (plan.goal_id,),
        )
        c.execute(
            "UPDATE panestria.task_attempt SET status='FAILED',finished_at=clock_timestamp(),"
            "error_code='non_retryable' WHERE " + attempts.replace("attempt_id", "id", 1),
            (plan.goal_id,),
        )
        c.execute(
            "UPDATE panestria.task SET state='FAILED',lease_epoch=lease_epoch+1,row_version=row_version+1 "
            "WHERE id IN (SELECT task_id FROM panestria.task_attempt WHERE error_code='non_retryable') AND goal_id=%s",
            (plan.goal_id,),
        )
    assert held(f, plan) == 2
    end_interrupted(f)
    assert held(f, plan) == 0 and containers(f) == {}
    ended = [row for row in rows(f, plan.goal_id) if row[2] is not None]
    assert [(row[0], row[3], row[4]) for row in ended] == [("FAILED", "FAILED", "non_retryable")] * 2


def test_the_native_process_locks_the_file_that_is_really_held(tmp_path):
    path = tmp_path / "files.lock"
    with waiting_lock(path, shared=True) as lock:
        path.unlink()
        path.touch()
        own = claude_check._lock_of_its_own(lock)
        held = os.fstat(lock.fileno())
    try:
        assert os.path.samestat(os.fstat(own), held) and not os.path.samestat(os.fstat(own), path.stat())
    finally:
        os.close(own)


def test_two_containers_that_cannot_be_removed_do_not_take_turns(build, monkeypatch):
    f = build
    first, second, third = sorted(str(uuid4()) for _ in range(3))
    for attempt in (first, second, third):
        build_files.attempt_folder(f.root, attempt)
    ended = []

    def end(_root, _connect, _actor, attempt, _lock):
        if attempt != third:
            return "container_unconfirmed"
        ended.append(attempt)

    monkeypatch.setattr(interrupted_builds, "interrupted_attempts", lambda *_: [first, second, third])
    monkeypatch.setattr(interrupted_builds, "_end", end)
    for _ in range(3):
        end_interrupted(f)
    assert ended == [third]


def test_a_wrong_attempt_number_for_integrate_does_not_touch_a_worker(planned):
    f, owner, plan = planned
    child, _ = start(f, "tool", "plan", plan_id=plan.plan_id)
    time.sleep(1)
    before = {path: path.read_text() for path in f.root.glob("workspaces/*/controller")}
    assert len(before) == 2
    for path in before:
        arguments = ["plan", "integrate", "--config", str(f.config), plan.plan_id, path.parent.name, "1"]
        assert CliRunner().invoke(app, arguments).exit_code == 1
    assert {path: path.read_text() for path in f.root.glob("workspaces/*/controller")} == before
    kill(child)
    end_interrupted(f)
    assert held(f, plan) == 0


def test_the_record_does_not_name_the_computer(build, monkeypatch, tmp_path):
    """The folder can be copied or backed up. ``machine-id`` asks for a keyed hash, and can be a placeholder."""
    f = build
    goal = killed(f, "between two tools")["goal_id"]
    identity = Path("/etc/machine-id").read_text().strip()
    assert identity not in controller_of(f, goal).read_text()
    pretend(f, goal, boot_id=str(uuid4()))
    (placeholder := tmp_path / "machine-id").write_text("uninitialized\n")
    monkeypatch.setattr(interrupted_builds, "MACHINE_ID", placeholder)
    with waiting_lock(f.root / "files.lock") as lock:
        interrupted_builds.record_controller(tmp_path / "here", lock)
    pretend(f, goal, computer=json.loads((tmp_path / "here").read_text())["computer"])
    is_left_alone(f, goal, "controller_on_another_computer")


def test_a_new_server_ends_the_builds_of_a_killed_process(planned):
    f, owner, plan = planned
    child, _ = start(f, "tool", "plan", plan_id=plan.plan_id)
    with server(f, owner, None):
        time.sleep(6)  # Longer than the server waits for the lock.
        assert events(f, plan.goal_id) == [] and containers(f)
    kill(child)
    with server(f, owner, None):
        until = time.monotonic() + 30
        while len(events(f, plan.goal_id)) < 2:
            assert time.monotonic() < until
            time.sleep(0.1)
    assert held(f, plan) == 0 and containers(f) == {}


@contextmanager
def server(f, owner, phase):
    folder = f.root.parent / uuid4().hex
    folder.mkdir()
    path, config, token = configure({"owner": owner.actor.owner_id, "project": owner.actor.project_id}, folder)
    (assets := folder / "assets").mkdir()
    for name, text in (("index.html", '<div id="root"></div>'), ("mission.js", ";"), ("mission.css", "*{}")):
        (assets / name).write_text(text)
    child, _ = start(f, phase, "server", activity=str(path), assets=str(assets))
    with httpx.Client(base_url=config.origin, timeout=10) as client:
        until = time.monotonic() + 30
        while True:
            try:
                client.get("/v1/health/live")
                break
            except httpx.TransportError:
                assert child.poll() is None, child.communicate()[1].decode()
                assert time.monotonic() < until
                time.sleep(0.05)
        yield child, client, pair(client, token, config.origin)


def test_a_new_server_returns_the_run_of_a_killed_one(planned):
    f, owner, plan = planned
    route = "/v1/mission/build/plans/{}/run"
    with server(f, owner, "tool") as (child, client, headers):
        assert client.post(route.format(plan.plan_id), json=intent(plan), headers=headers).status_code == 200
        reach(f, child, "tool")
        # A second server beside it leaves the run alone.
        with server(f, owner, None) as (other, beside, _):
            time.sleep(6)
            assert beside.get(route.format(plan.plan_id)).status_code in {200, 401}
            assert events(f, plan.goal_id) == [] and len(containers(f)) >= 1
            kill(other)
        kill(child)
    # Without proof that all its workers and the server itself have ended, the run gets no return.
    for records, places in ((list(f.root.glob("workspaces/*/controller")), 2), ([f.root / "runs" / plan.plan_id], 0)):
        original = records[0].read_text()
        for record in records:
            record.write_text(json.dumps({**json.loads(original), "pid_namespace": "pid:[1]"}))
        end_interrupted(f, patience=5)
        assert held(f, plan) == places and events(f, plan.goal_id, "mission.build_run.returned") == []
        for record in records:
            record.write_text(original)
    again = another_plan(f, owner, plan)
    with server(f, owner, None) as (_, client, headers):
        view = wait_return(client, route.format(plan.plan_id), seconds=60, pause=0.5)
        assert (view["result"]["outcome"], view["result"]["runner_status"]) == ("CONTROLLER_ERROR", "INTERRUPTED")
        assert held(f, plan) == 0 and containers(f) == {}
        assert owner.progress(plan.goal_id)["attention_reason"] == "BUILD_INTERRUPTED"
        assert client.post(route.format(again.plan_id), json=intent(again), headers=headers).status_code == 200
        view = wait_return(client, route.format(again.plan_id), seconds=60, pause=0.5)
        assert view["result"]["runner_status"] == "WAITING_APPROVAL"
    assert list((f.root / "runs").iterdir()) == []
