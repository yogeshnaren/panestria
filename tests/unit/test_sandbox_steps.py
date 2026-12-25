"""Each step of the sandbox runner in cases that real containers rarely reach. The state of the container is scripted.

A real process takes the place of the worker, and of ``docker start --attach``.
"""

from __future__ import annotations

import contextlib
import errno
import json
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from docker_socket_support import FakeDocker
from panestria.sandbox import runner
from panestria.sandbox.profiles import SandboxProfile, SandboxRejected
from panestria.sandbox.runner import DockerSandbox, SandboxReceipt

CID = "ab" * 32
RUNNING = {"Running": True, "Status": "running", "ExitCode": 0, "OOMKilled": False}
CREATED = {"Running": False, "Status": "created", "ExitCode": 0, "OOMKilled": False}
STOPPED = {"Running": False, "Status": "exited", "ExitCode": 0, "OOMKilled": False}
KILLED = {**STOPPED, "ExitCode": 137}


class Scripted(DockerSandbox):
    """Answers each look at the container with the next state. The last one stays."""

    def __init__(self, root: Path, *states: dict[str, Any], kill_fails: bool = False) -> None:
        super().__init__(root)
        self.states, self.kill_fails, self.steps = list(states), kill_fails, []

    def _inspect(self, identifier: str) -> dict[str, Any]:
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        self.steps.append("running" if state["Running"] else "stopped")
        return {"Id": identifier, "State": state}

    def _docker(self, args: list[str], *, timeout: float = 30) -> subprocess.CompletedProcess[str]:
        self.steps.append(args[0])
        if args[0] == "inspect":
            return subprocess.CompletedProcess(args, 0, json.dumps([self._inspect(args[1])]), "")
        if self.kill_fails:
            raise SandboxRejected("container_operation_failed")
        return subprocess.CompletedProcess(args, 0, "", "")


@pytest.fixture(params=["socket", "program"])
def attach(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[[str], list[subprocess.Popen[bytes]]]]:
    """Run the worker's program behind an imitation of Docker's socket, or as the program ``docker start --attach``."""
    real, children = subprocess.Popen, []

    def program(text: str) -> list[subprocess.Popen[bytes]]:
        def start(*_: Any, **pipes: Any) -> subprocess.Popen[bytes]:
            children.append(real([sys.executable, "-I", "-c", text], **pipes))
            return children[-1]

        monkeypatch.setattr(runner.subprocess, "Popen", start)
        return children

    if request.param == "program":
        monkeypatch.setenv("PANESTRIA_DOCKER_PROGRAM", "1")
        yield program
        left = [child for child in children if child.poll() is None]
        for child in left:
            child.kill()
            child.wait(timeout=5)
        assert not left, "the attach program outlived the run"
        return

    with contextlib.ExitStack() as fakes:

        def behind_a_socket(text: str) -> list[subprocess.Popen[bytes]]:
            fake = fakes.enter_context(FakeDocker(tmp_path_factory.mktemp("docker"), text))
            monkeypatch.setenv("PANESTRIA_DOCKER_PROGRAM", "0")
            monkeypatch.setenv("DOCKER_HOST", f"unix://{fake.path}")
            return fake.children

        yield behind_a_socket


# What such a test looks at belongs to the attach program. Counterparts for the socket are in test_docker_socket.py.
only_the_program = pytest.mark.parametrize("attach", ["program"], indirect=True)


def execute(sandbox: DockerSandbox, **options: Any) -> SandboxReceipt:
    frame = options.pop("input_frame", None)
    profile = SandboxProfile(**{"wall_seconds": 5, **options})
    return sandbox._execute(CID, profile, "cd" * 32, input_frame=frame)


LINGERS = "import time;time.sleep(60)"


@pytest.mark.parametrize("more,reason", [(0, "completed"), (1, "output_limit")])
def test_the_limit_of_output_is_exact(tmp_path: Path, attach: Any, more: int, reason: str) -> None:
    attach(f"import os;os.write(1,b'x'*{4096 + more})")
    receipt = execute(Scripted(tmp_path, STOPPED), output_bytes=4096)
    assert receipt.reason == reason and receipt.output == b"x" * 4096


def test_a_worker_that_left_input_unread_is_no_success(tmp_path: Path, attach: Any) -> None:
    attach("import os,time;os.close(1);os.close(2);time.sleep(60)")
    receipt = execute(Scripted(tmp_path, STOPPED), stdin_mode="native-frame-v1", input_frame=b"x" * 1_000_000)
    assert receipt.reason == "input_incomplete"


@only_the_program
def test_a_failure_of_the_attach_program_is_no_success_and_its_words_are_not_kept(tmp_path: Path, attach: Any) -> None:
    attach("import sys;print('/home/owner');sys.exit(3)")
    receipt = execute(Scripted(tmp_path, STOPPED))
    assert receipt.reason == "attachment_failed" and receipt.output == b"" and receipt.exit_code == 0


def test_the_attachment_ends_only_when_the_worker_has(
    tmp_path: Path, attach: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    children = attach(LINGERS)
    sandbox = Scripted(tmp_path, RUNNING, RUNNING, KILLED)
    way = runner._ProgramAttachment if sandbox._socket is None else runner.SocketAttachment
    stop = way.stop
    monkeypatch.setattr(way, "stop", lambda self: (sandbox.steps.append("stop"), stop(self)))
    receipt = execute(sandbox, wall_seconds=0.1)
    assert receipt.reason == "deadline_exceeded" and receipt.exit_code == 137
    assert sandbox.steps[:6] == ["running", "running", "kill", "stopped", "stop", "stopped"]
    assert sandbox._socket is not None or children[0].returncode == -9


def test_a_kill_that_fails_counts_only_if_the_worker_goes_on(tmp_path: Path, attach: Any) -> None:
    attach(LINGERS)
    with pytest.raises(SandboxRejected, match="container_operation_failed"):
        execute(Scripted(tmp_path, RUNNING, kill_fails=True), wall_seconds=0.1)
    ended_by_itself = Scripted(tmp_path, RUNNING, RUNNING, KILLED, kill_fails=True)
    assert execute(ended_by_itself, wall_seconds=0.1).reason == "deadline_exceeded"


def test_a_worker_that_docker_was_just_starting_is_stopped_with_its_own_reason(tmp_path: Path, attach: Any) -> None:
    attach(LINGERS)
    sandbox = Scripted(tmp_path, RUNNING, CREATED, RUNNING, RUNNING, KILLED)
    receipt = execute(sandbox, wall_seconds=0.1)
    assert receipt.reason == "deadline_exceeded" and receipt.exit_code == 137
    assert sandbox.steps.count("kill") == 1


@pytest.mark.parametrize(
    "states", [(RUNNING,), (RUNNING, RUNNING, KILLED, RUNNING)], ids=["after the kill", "at the end"]
)
def test_a_worker_that_still_runs_is_never_reported_as_ended(tmp_path: Path, attach: Any, states: Any) -> None:
    attach(LINGERS)
    with pytest.raises(SandboxRejected, match="termination_unconfirmed"):
        execute(Scripted(tmp_path, *states), wall_seconds=0.1)


@only_the_program
def test_the_attach_program_does_not_stay_if_nothing_can_follow_it(
    tmp_path: Path, attach: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    children = attach(LINGERS)

    def none_left() -> None:
        raise OSError(errno.EMFILE, "too many open files")

    monkeypatch.setattr(runner.selectors, "DefaultSelector", none_left)
    with pytest.raises(OSError, match="too many open files"):
        execute(Scripted(tmp_path, RUNNING))
    assert children[0].returncode == -9 and children[0].stdout.closed


@only_the_program
def test_the_output_is_read_until_the_worker_has_stopped(tmp_path: Path, attach: Any) -> None:
    """Docker confirms the end of a worker only when somebody has taken its output."""
    children = attach("import os\nfor _ in range(100): os.write(1, b'x' * 65536)")

    class WaitsForReader(Scripted):
        def _docker(self, args: list[str], *, timeout: float = 30) -> subprocess.CompletedProcess[str]:
            if args[0] == "kill":
                children[0].wait(timeout=5)  # Its last words are out.
                self.states = [KILLED]
            return super()._docker(args, timeout=timeout)

    before = threading.active_count()
    receipt = execute(WaitsForReader(tmp_path, RUNNING), output_bytes=4096)
    assert receipt.reason == "output_limit" and receipt.output == b"x" * 4096
    assert threading.active_count() == before and children[0].stdout.closed


def test_without_a_thread_to_spare_the_worker_is_still_stopped(
    tmp_path: Path, attach: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    children, start = attach(LINGERS), threading.Thread.start

    def none_left(self: threading.Thread) -> None:
        if self.name == "sandbox-output":
            raise RuntimeError("can't start new thread")
        start(self)

    monkeypatch.setattr(threading.Thread, "start", none_left)
    sandbox = Scripted(tmp_path, RUNNING, RUNNING, KILLED)
    assert execute(sandbox, wall_seconds=0.1).reason == "deadline_exceeded" and "kill" in sandbox.steps
    assert sandbox._socket is not None or (children[0].returncode == -9 and children[0].stdout.closed)


@only_the_program
def test_the_output_is_closed_after_its_reader_has_ended_and_even_if_the_program_does_not_end(
    tmp_path: Path, attach: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    children, steps, join = attach(LINGERS), [], threading.Thread.join

    def joined(self: threading.Thread, timeout: float | None = None) -> None:
        if self.name == "sandbox-output":
            steps.append((children[0].poll() is not None, children[0].stdout.closed))
        join(self, timeout)

    monkeypatch.setattr(threading.Thread, "join", joined)
    with pytest.raises(SandboxRejected, match="container_operation_failed"):  # So the program still runs at the end.
        execute(Scripted(tmp_path, RUNNING, kill_fails=True), wall_seconds=0.1)
    assert steps == [(True, False)] and children[0].stdout.closed

    def never(_self: object, timeout: float | None = None) -> int:
        raise subprocess.TimeoutExpired("docker", timeout or 0)

    with monkeypatch.context() as patch, pytest.raises(subprocess.TimeoutExpired):
        patch.setattr(type(children[0]), "wait", never)
        execute(Scripted(tmp_path, RUNNING, RUNNING, KILLED), wall_seconds=0.1)
    assert children[1].wait(timeout=5) == -9 and children[1].stdout.closed


def test_a_worker_may_use_its_whole_time(tmp_path: Path, attach: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    attach(LINGERS)
    asked = []
    monkeypatch.setattr(DockerSandbox, "_exited_within", lambda _self, _id, *span: asked.append(span) or False)
    began = time.time()
    execute(Scripted(tmp_path, KILLED), wall_seconds=0.25)
    (start, end) = asked[0]
    assert end - start == pytest.approx(0.25) and began <= start <= began + 1


def test_an_exit_counts_as_in_time_up_to_the_last_moment(tmp_path: Path) -> None:
    start, end = 1_700_000_000.0, 1_700_000_005.0
    for moment, in_time in ((start - 1, False), (start, True), (end, True), (end + 0.001, False)):
        finished = datetime.fromtimestamp(moment, UTC).isoformat()
        sandbox = Scripted(tmp_path, {**STOPPED, "FinishedAt": finished})
        assert sandbox._exited_within(CID, start, end) is in_time


@pytest.mark.parametrize("moment", ["image", "intent"])
def test_a_cancellation_before_the_container_exists_creates_none(tmp_path: Path, moment: str) -> None:
    cancel, steps = threading.Event(), []

    class Cancelled(DockerSandbox):
        def _docker(self, args: list[str], *, timeout: float = 30) -> subprocess.CompletedProcess[str]:
            steps.append(args[0])
            if moment == "image":
                cancel.set()
            return subprocess.CompletedProcess(args, 0, json.dumps([{"Id": "sha256:" + "ab" * 32}]), "")

    def intent(*_: Any) -> None:
        steps.append("intent")
        cancel.set()

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with pytest.raises(SandboxRejected, match="cancelled_before_start"):
        Cancelled(tmp_path, on_launch=intent).run(
            workspace, ("/usr/local/bin/python",), SandboxProfile(), cancel=cancel
        )
    assert steps == (["image"] if moment == "image" else ["image", "intent"])


def test_a_wrong_attempt_id_is_refused_before_docker_is_asked(tmp_path: Path) -> None:
    sandbox, workspace = Scripted(tmp_path, STOPPED), tmp_path / "workspace"
    workspace.mkdir()
    with pytest.raises(ValueError):
        sandbox.run(workspace, ("/usr/local/bin/python",), SandboxProfile(), attempt_id="not-a-uuid")
    assert sandbox.steps == []
