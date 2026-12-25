"""A Build is killed, and the next start ends it. Real SIGKILL, PostgreSQL, Git and Docker; the worker is synthetic."""

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import httpx2 as httpx
import psycopg
import pytest
from test_mission_build_run import intent, pair, wait_return
from test_mission_control_browser import configure
from test_native_plan_execution import prepared_plan as prepared_plan  # noqa: F401
from test_owner_build_cli import contract, invoke, prepare, submit
from test_owner_build_cli import owner_cli as owner_cli  # noqa: F401

from panestria.config_build import load_build_settings
from panestria.contracts.goal import contract_sha256, load_contract
from panestria.execution import build_files, interrupted_builds
from panestria.execution.owner_build import OwnerBuild
from panestria.kernel.interruptions import interrupted_attempts
from panestria.kernel.plan_store import PlanStore
from panestria.kernel.plan_submission import PlanSubmissionService
from panestria.kernel.uow import UnitOfWork
from panestria.sandbox.profiles import DEFAULT_IMAGE, SandboxRejected
from panestria.sandbox.runner import DockerSandbox
from sandbox_launch_support import docker

ROOT = Path(__file__).resolve().parents[2]
# With the file that a slow worker leaves, the final check takes so long that it can be killed.
CHECK = (
    "from pathlib import Path\nimport time\n"
    "if Path('/workspace/notes/slow').exists(): time.sleep(45)\n"
    "assert Path('/workspace/calculator.py').read_text() == 'value = 43\\n'\n"
)
THEN = {"tool": "; mkdir -p notes; touch notes/slow; sleep 25", "check": "; mkdir -p notes; touch notes/slow"}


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
    for identity in containers(f):
        docker("rm", "--force", "--volumes", identity)


def containers(f) -> dict[str, tuple[str, str]]:
    """The containers that have a folder of this test, with their state and that folder. No other one is looked at."""
    f.folders |= {folder for folder in f.root.glob("workspaces/*/*") if folder.is_dir()}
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
        if phase == "check" and set(running) & {"verified", "integration"}:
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
    worker = int(ready.read_text())
    try:
        kill(child)
        before = rows(f, document["goal_id"])
        end_interrupted(f, patience=0.5)
        assert rows(f, document["goal_id"]) == before
    finally:
        os.kill(worker, signal.SIGKILL)
    end_interrupted(f, patience=5)
    is_interrupted(f, document["goal_id"])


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
        found = interrupted_attempts(UnitOfWork(c), owner.actor, [identity], [])
        assert found == ([identity] if expected else [])
        assert interrupted_attempts(UnitOfWork(c), owner.actor, [], []) == []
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
def planned(prepared_plan):  # noqa: F811
    f, owner, _, plan = prepared_plan
    f.children, f.folders = [], set()
    yield f, owner, plan
    for child in f.children:
        child.kill()
        child.wait()
    for identity in containers(f):
        docker("rm", "--force", "--volumes", identity)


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
        view = wait_return(client, route.format(plan.plan_id))
        assert (view["result"]["outcome"], view["result"]["runner_status"]) == ("CONTROLLER_ERROR", "INTERRUPTED")
        assert held(f, plan) == 0 and containers(f) == {}
        assert owner.progress(plan.goal_id)["attention_reason"] == "BUILD_INTERRUPTED"
        assert client.post(route.format(again.plan_id), json=intent(again), headers=headers).status_code == 200
        view = wait_return(client, route.format(again.plan_id))
        assert view["result"]["runner_status"] == "WAITING_APPROVAL"
    assert list((f.root / "runs").iterdir()) == []
