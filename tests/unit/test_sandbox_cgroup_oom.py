"""A memory-limit kill is classified from the kernel's own cgroup v2 count.

Docker can stop a memory-killed worker with OOMKilled false: containerd's OOM
event is lost when the cgroup is removed first. The runner reads the kernel's
oom_kill counter from the container's cgroup while it exists. These tests use a
real SIGKILLed child behind the attach seam and a synthetic cgroup tree; the
Docker state always reports OOMKilled false, as on the failing hosts.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time

import pytest

import panestria.sandbox.runner as runner
from panestria.sandbox.profiles import SandboxProfile
from panestria.sandbox.runner import DockerSandbox

# The attach process is imitated here. Its counterpart over the socket is in test_docker_socket.py.
pytestmark = pytest.mark.usefixtures("docker_program")

CID, OTHER = "ab" * 32, "cd" * 32
SELF_KILL = "import os,signal,time;time.sleep({delay});os.kill(os.getpid(),signal.SIGKILL)"
SLEEP = "import time;time.sleep(60)"
LAYOUTS = {
    "systemd": ("system.slice", f"docker-{CID}.scope"),
    "cgroupfs": ("docker", CID),
    # A "cgroup-parent" set for the whole daemon.
    "daemon-parent": ("actions_job", CID),
    "custom-slice": ("build.slice", "build-agents.slice", f"docker-{CID}.scope"),
    "rootless": ("user.slice", "user-1000.slice", "user@1000.service", "user.slice", f"docker-{CID}.scope"),
}


def events(oom_kill: int) -> str:
    # The other counters differ, so only oom_kill gives the right count.
    return f"low 0\nhigh 0\nmax 35\noom {oom_kill + 2}\noom_kill {oom_kill}\noom_group_kill {oom_kill + 3}\n"


def open_counts() -> list[str]:
    """The memory.events files that this process still has open."""
    names = []
    for descriptor in os.listdir("/proc/self/fd"):
        try:
            names.append(os.readlink(f"/proc/self/fd/{descriptor}"))
        except FileNotFoundError:
            continue  # The descriptor of this listing.
    return [name for name in names if name.endswith("memory.events")]


@pytest.fixture
def cgroup(tmp_path, monkeypatch):
    root = tmp_path / "cgroup"
    monkeypatch.setattr(runner, "CGROUP_ROOT", root)
    monkeypatch.setattr(runner._CgroupOomWatch, "_parents", runner._CgroupOomWatch._DEFAULT_PARENTS)
    monkeypatch.setattr(runner, "OOM_SETTLE_DELAYS", (0.01,))

    def create(oom_kill: int, layout: str = "systemd"):
        path = root.joinpath(*LAYOUTS[layout], "memory.events")
        path.parent.mkdir(parents=True)
        path.write_text(events(oom_kill))
        return path

    return create


def run(tmp_path, monkeypatch, program: str, *, wall_seconds: float = 5, cancel_after: float | None = None, **options):
    """Run a real child as the attach process; Docker never reports an OOM."""
    real_popen = subprocess.Popen
    children: list[subprocess.Popen[bytes]] = []

    def attach(*args, **kwargs):
        child = real_popen([sys.executable, "-I", "-c", program], stdin=kwargs["stdin"], stdout=kwargs["stdout"])
        children.append(child)
        return child

    def state() -> dict:
        code = children[0].poll()
        return {
            "Running": code is None,
            "Status": "running" if code is None else "exited",
            "ExitCode": 0 if code is None else (128 - code if code < 0 else code),
            "OOMKilled": False,
        }

    class Unreported(DockerSandbox):
        def _inspect(self, identifier):
            return {"Id": identifier, "State": state()}

        def _docker(self, args, **kwargs):
            if args == ["kill", CID]:  # The runner's own deadline/cancel kill.
                children[0].kill()
                children[0].wait(timeout=3)
                return subprocess.CompletedProcess(args, 0, "", "")
            assert args == ["inspect", CID]  # Bounded settlement rereads only.
            return subprocess.CompletedProcess(args, 0, json.dumps([{"Id": CID, "State": state()}]), "")

    monkeypatch.setattr("panestria.sandbox.runner.subprocess.Popen", attach)
    cancel = threading.Event()
    timer = threading.Timer(cancel_after, cancel.set) if cancel_after is not None else None
    if timer:
        timer.start()
    try:
        profile = SandboxProfile(wall_seconds=wall_seconds)
        return Unreported(tmp_path)._execute(CID, profile, "cd" * 32, cancel=cancel, **options)
    finally:
        if timer:
            timer.cancel()
        running = [child for child in children if child.poll() is None]
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=3)
        assert not running, "the attach client outlived the run"


@pytest.mark.parametrize("layout", sorted(LAYOUTS))
def test_lost_docker_oom_event_is_classified_from_the_cgroup_count(tmp_path, monkeypatch, cgroup, layout):
    cgroup(1, layout)
    receipt = run(tmp_path, monkeypatch, SELF_KILL.format(delay=0.2))
    assert receipt.exit_code == 137 and receipt.oom_killed is False  # Docker's own report is kept.
    assert receipt.cgroup_oom_kills == 1 and receipt.reason == "memory_limit"


def test_a_found_parent_is_tried_first_for_the_next_container(tmp_path, monkeypatch, cgroup):
    cgroup(1, "daemon-parent")
    assert run(tmp_path, monkeypatch, SELF_KILL.format(delay=0.2)).cgroup_oom_kills == 1
    monkeypatch.setattr(runner._CgroupOomWatch, "_search", lambda self: pytest.fail("searched again"))
    assert run(tmp_path, monkeypatch, SELF_KILL.format(delay=0.2)).cgroup_oom_kills == 1


@pytest.mark.parametrize(
    "place",
    [
        ("system.slice", f"docker-{OTHER}.scope"),
        ("docker", OTHER),
        ("actions_job", CID[:63]),
        # Our container's name, but inside another container or a unit that is no Docker parent.
        ("docker", OTHER, CID),
        ("system.slice", f"docker-{OTHER}.scope", CID),
        ("system.slice", "app.service", CID),
    ],
)
def test_another_cgroups_count_is_never_used(tmp_path, monkeypatch, cgroup, place):
    path = runner.CGROUP_ROOT.joinpath(*place, "memory.events")
    path.parent.mkdir(parents=True)
    path.write_text(events(1))
    receipt = run(tmp_path, monkeypatch, SELF_KILL.format(delay=0.2))
    assert receipt.cgroup_oom_kills is None and receipt.reason == "process_failed"


@pytest.mark.skipif(os.geteuid() == 0, reason="root makes every cgroup here")
@pytest.mark.parametrize("layout", ["systemd", "daemon-parent", "rootless"])
def test_a_cgroup_that_another_user_made_is_never_used(tmp_path, monkeypatch, cgroup, layout):
    """Any local user can make a directory with the container's name in their own slice."""
    cgroup(1, layout)
    me = os.geteuid()
    monkeypatch.setattr(runner.os, "geteuid", lambda: me + 1)
    receipt = run(tmp_path, monkeypatch, "import time; time.sleep(0.2)")
    assert receipt.cgroup_oom_kills is None and receipt.reason == "completed"
    assert runner._CgroupOomWatch._parents == runner._CgroupOomWatch._DEFAULT_PARENTS and open_counts() == []


def test_count_is_read_while_the_worker_runs(tmp_path, monkeypatch, cgroup):
    path = cgroup(0)
    timer = threading.Timer(0.2, path.write_text, (events(1),))
    timer.start()
    try:
        receipt = run(tmp_path, monkeypatch, SELF_KILL.format(delay=0.5))
    finally:
        timer.cancel()
    assert receipt.oom_killed is False and receipt.cgroup_oom_kills == 1 and receipt.reason == "memory_limit"


@pytest.mark.parametrize("count", [0, None])
def test_sigkill_without_a_counted_oom_kill_stays_process_failed(tmp_path, monkeypatch, cgroup, count):
    if count is not None:
        cgroup(count)
    receipt = run(tmp_path, monkeypatch, SELF_KILL.format(delay=0.1))
    assert receipt.exit_code == 137 and receipt.oom_killed is False
    assert receipt.cgroup_oom_kills == count and receipt.reason == "process_failed"


@pytest.mark.parametrize("count", [0, None])
@pytest.mark.parametrize("stop,expected", [("deadline", "deadline_exceeded"), ("cancel", "cancelled")])
def test_runner_kills_keep_their_reasons(tmp_path, monkeypatch, cgroup, count, stop, expected):
    if count is not None:
        cgroup(count)
    started = time.monotonic()
    if stop == "deadline":
        receipt = run(tmp_path, monkeypatch, SLEEP, wall_seconds=0.5)
    else:
        receipt = run(tmp_path, monkeypatch, SLEEP, cancel_after=0.3)
    assert receipt.exit_code == 137 and receipt.cgroup_oom_kills == count and receipt.reason == expected
    assert time.monotonic() - started < 3


@pytest.mark.parametrize("found", [True, False])
def test_watch_leaves_no_thread_and_no_open_file(tmp_path, monkeypatch, cgroup, found):
    if found:
        cgroup(1)
    before = {thread.ident for thread in threading.enumerate()}
    run(tmp_path, monkeypatch, SELF_KILL.format(delay=0.1))
    assert {thread.ident for thread in threading.enumerate()} <= before and open_counts() == []


@pytest.mark.parametrize("watch", ["_CgroupOomWatch", "_WorkspaceWatch"])
def test_a_watch_that_cannot_start_leaves_nothing_running(tmp_path, monkeypatch, cgroup, watch):
    def refuse(*_):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(runner, watch, refuse)
    with pytest.raises(RuntimeError, match="can't start new thread"):
        run(tmp_path, monkeypatch, SLEEP, workspace=tmp_path)
    left = {thread.name for thread in threading.enumerate()}
    assert not left & {"panestria-workspace-watch", "panestria-oom-watch"}


@pytest.fixture
def children():
    started = [subprocess.Popen([sys.executable, "-c", SLEEP]) for _ in range(3)]
    yield started
    for child in started:
        child.kill()
        child.wait(timeout=5)


def watch_of(path, processes: str) -> runner._CgroupOomWatch:
    """A watch that has found the cgroup, in which these processes are."""
    watch = runner._CgroupOomWatch(CID)
    watch.kill()  # There is no list of processes yet.
    path.with_name("cgroup.procs").write_text(processes)
    deadline = time.monotonic() + 5
    while watch._folder is None and time.monotonic() < deadline:
        time.sleep(0.01)
    watch.stop()
    return watch


def test_kill_ends_the_processes_of_this_cgroup_and_no_others(cgroup, children):
    inside, outside, ended = children
    ended.kill()
    ended.wait(timeout=5)
    watch_of(cgroup(0), f"0\n{ended.pid}\n{inside.pid}\n").kill()
    assert inside.wait(timeout=5) == -9 and outside.poll() is None


def test_kill_looks_again_whether_the_number_still_belongs_to_this_cgroup(monkeypatch, cgroup, children):
    path = cgroup(0)
    other, inside, _ = children
    watch = watch_of(path, f"{other.pid}\n{inside.pid}\n")
    real = runner._system_call

    def call_later(*arguments):
        path.with_name("cgroup.procs").write_text(f"{inside.pid}\n")
        return real(*arguments)

    monkeypatch.setattr(runner, "_system_call", call_later)
    before = len(os.listdir("/proc/self/fd"))
    watch.kill()
    assert inside.wait(timeout=5) == -9 and other.poll() is None
    assert len(os.listdir("/proc/self/fd")) == before


def test_kill_goes_on_after_a_process_that_it_may_not_stop(monkeypatch, cgroup, children):
    foreign, inside, _ = children
    watch = watch_of(cgroup(0), f"{foreign.pid}\n{inside.pid}\n")
    real, refused = runner._system_call, []

    def call(number, *arguments):
        if number == runner.PIDFD_SEND_SIGNAL and not refused:
            refused.append(arguments)
            raise PermissionError
        return real(number, *arguments)

    monkeypatch.setattr(runner, "_system_call", call)
    watch.kill()
    assert inside.wait(timeout=5) == -9 and foreign.poll() is None


@pytest.mark.parametrize("seen", ["completed", "input_incomplete", "attachment_failed", "output_limit", "cancelled"])
def test_a_worker_ended_by_the_workspace_watch_is_reported_as_such(tmp_path, monkeypatch, cgroup, seen):
    """The output loop may see the end of the worker first. Only a cancellation says more than the watch."""
    processes = cgroup(0).with_name("cgroup.procs")
    program = (
        "import os,time\n"
        f"with open({str(processes)!r}, 'w') as stream: stream.write(str(os.getpid()))\n"
        f"with open({str(tmp_path / 'large')!r}, 'wb') as stream: stream.truncate(2 * 1024**3)\n"
        "time.sleep(60)"
    )

    def follow(self, *_, watch, **__):
        watch._thread.join(timeout=10)
        return seen, b""

    monkeypatch.setattr(DockerSandbox, "_follow", follow)
    receipt = run(tmp_path, monkeypatch, program, workspace=tmp_path)
    assert receipt.reason == ("cancelled" if seen == "cancelled" else "workspace_quota_exceeded")
    assert receipt.exit_code == 137


def test_a_worker_that_only_docker_can_stop_does_not_go_on_until_its_deadline(tmp_path, monkeypatch, cgroup):
    # There is no cgroup here, so the watch cannot stop the worker directly.
    program = f"with open({str(tmp_path / 'large')!r}, 'wb') as stream: stream.truncate(2 * 1024**3)\n{SLEEP}"
    started = time.monotonic()
    receipt = run(tmp_path, monkeypatch, program, wall_seconds=30, workspace=tmp_path)
    assert receipt.reason == "workspace_quota_exceeded" and receipt.exit_code == 137
    assert time.monotonic() - started < 15


@pytest.mark.parametrize("gib,reason", [(1, "completed"), (2, "workspace_quota_exceeded")])
def test_the_last_measurement_decides_about_a_worker_that_ended_by_itself(tmp_path, monkeypatch, cgroup, gib, reason):
    # The watch sees nothing here, as when a worker writes its last file just before its end.
    monkeypatch.setattr(runner._WorkspaceWatch, "_look", lambda _: None)
    program = f"with open({str(tmp_path / 'large')!r}, 'wb') as stream: stream.truncate({gib} * 1024**3)"
    receipt = run(tmp_path, monkeypatch, program, workspace=tmp_path)
    assert (receipt.reason, receipt.exit_code) == (reason, 0)


def test_a_failure_after_the_watches_started_leaves_nothing_running(tmp_path, monkeypatch, cgroup):
    def refuse(descriptor, blocking):
        raise OSError("no blocking mode")

    cgroup(0)
    monkeypatch.setattr(runner.os, "set_blocking", refuse)
    with pytest.raises(OSError, match="no blocking mode"):
        run(tmp_path, monkeypatch, SLEEP, workspace=tmp_path)
    left = {thread.name for thread in threading.enumerate()}
    assert not left & {"panestria-workspace-watch", "panestria-oom-watch"} and open_counts() == []
