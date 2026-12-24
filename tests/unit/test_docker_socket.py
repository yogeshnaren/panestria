"""E13: the direct way to Docker. Each test that imitates a failure of the ``docker`` program has its counterpart here.

The tests with real containers run both ways, see ``docker_way`` in ``tests/conftest.py``.
"""

from __future__ import annotations

import json
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

import panestria.sandbox.runner as runner
from docker_socket_support import CID, FakeDocker, Faults
from panestria.sandbox.docker_socket import DockerAnswerInvalid, DockerSocket, container, docker_socket
from panestria.sandbox.native_tool_input import MAX_FRAME_BYTES
from panestria.sandbox.profiles import SandboxProfile, SandboxRejected
from panestria.sandbox.runner import DockerSandbox


def execute(fake: FakeDocker, root: Path, *, kind: type[DockerSandbox] = DockerSandbox, **options):
    profile = {name: options.pop(name) for name in ("wall_seconds", "output_bytes") if name in options}
    sandbox = fake.sandbox(root, kind)
    return sandbox._execute(CID, SandboxProfile(**{"wall_seconds": 5, **profile}), "cd" * 32, **options)


# --- When it is used


@pytest.fixture
def home(tmp_path, monkeypatch):
    for name in ("PANESTRIA_DOCKER_PROGRAM", "DOCKER_CONTEXT", "DOCKER_CONFIG"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".docker").mkdir()
    return tmp_path


def test_it_is_used_where_the_program_would_use_the_same_socket(home, monkeypatch):
    with FakeDocker(home) as fake:
        monkeypatch.setattr("panestria.sandbox.docker_socket._SOCKET", str(fake.path))
        monkeypatch.delenv("DOCKER_HOST", raising=False)
        assert docker_socket().path == fake.path
        monkeypatch.setenv("DOCKER_HOST", f"unix://{fake.path}")
        assert docker_socket().path == fake.path
        (home / ".docker/config.json").write_text('{"currentContext": "default", "auths": {}}')
        assert docker_socket().path == fake.path
        assert fake.requests == ["GET /version"]  # Asked once for this socket.


@pytest.mark.parametrize(
    "variables",
    [
        {"PANESTRIA_DOCKER_PROGRAM": "1"},
        {"DOCKER_CONTEXT": "elsewhere"},
        {"DOCKER_HOST": "tcp://127.0.0.1:2375"},
        {"DOCKER_HOST": "ssh://elsewhere"},
        {"DOCKER_HOST": "unix:///nonexistent/docker.sock"},
        {"DOCKER_HOST": f"unix://{__file__}"},
    ],
)
def test_otherwise_the_program_is_used(home, monkeypatch, variables):
    with FakeDocker(home) as fake:
        monkeypatch.setenv("DOCKER_HOST", f"unix://{fake.path}")
        assert docker_socket() is not None
        for name, value in variables.items():
            monkeypatch.setenv(name, value)
        assert docker_socket() is None


def test_another_docker_context_needs_the_program(home, monkeypatch):
    with FakeDocker(home) as fake:
        monkeypatch.setattr("panestria.sandbox.docker_socket._SOCKET", str(fake.path))
        monkeypatch.delenv("DOCKER_HOST", raising=False)
        for settings, used in (('{"currentContext": "rootless"}', False), ("not json", False), ("{}", True)):
            (home / ".docker/config.json").write_text(settings)
            assert (docker_socket() is not None) is used


@pytest.mark.parametrize(
    "version",
    [
        {"MinAPIVersion": "1.24", "ApiVersion": "1.43"},
        {"MinAPIVersion": "1.45", "ApiVersion": "1.60"},
        {"MinAPIVersion": "2.0", "ApiVersion": "2.1"},
        {"ApiVersion": "x"},
    ],
)
def test_a_docker_that_does_not_know_the_interface_needs_the_program(home, monkeypatch, version):
    with FakeDocker(home, faults=Faults(version=version)) as fake:
        monkeypatch.setenv("DOCKER_HOST", f"unix://{fake.path}")
        assert docker_socket() is None


# --- One step


OPTIONS = [
    *("--name", "n", "--pull", "never", "--network", "none", "--user", "1:1", "--log-driver", "none"),
    *("--memory", "1", "--memory-swap", "1", "--cpus", "0.5", "--pids-limit", "8", "--workdir", "/w"),
    *("--entrypoint", "/p"),
]


@pytest.mark.parametrize(
    "more",
    [
        ["--privileged"],
        ["--publish", "80:80"],
        ["--volume", "/:/host"],
        ["--network", "host"],  # A second value.
        ["--mount", "type=volume,src=x,dst=/x"],
        ["--mount", "type=bind,src=/x,dst=/x,bind-propagation=shared"],
        ["--ulimit", "nofile"],
    ],
)
def test_an_option_that_it_does_not_know_is_refused(more):
    assert container([*OPTIONS, "image", "a", "--b"])[1]["Cmd"] == ["a", "--b"]
    with pytest.raises(DockerAnswerInvalid):
        container([*OPTIONS, *more, "image"])


def test_an_image_is_never_fetched():
    changed = ["always" if value == "never" else value for value in OPTIONS]
    with pytest.raises(DockerAnswerInvalid):
        container([*changed, "image"])


@pytest.mark.parametrize("step", [["exec", CID, "sh"], ["rm", CID], ["start", CID], ["ps"], ["pull", "x"]])
def test_a_step_that_it_does_not_know_is_refused(tmp_path, step):
    with FakeDocker(tmp_path) as fake, pytest.raises(SandboxRejected, match="container_runtime_unavailable"):
        fake.sandbox(tmp_path)._docker(step)
    assert fake.requests == []


def test_a_refused_step_fails_without_the_words_of_docker(tmp_path):
    with FakeDocker(tmp_path) as fake:
        with pytest.raises(SandboxRejected, match="^container_operation_failed$"):
            fake.sandbox(tmp_path)._docker(["inspect", "cd" * 32])
        gone = fake.sandbox(tmp_path)._docker(["rm", "--force", "--volumes", "cd" * 32])  # The program agrees.
        assert gone.stdout == ""


def answers(folder: Path, reply: bytes | None) -> tuple[DockerSocket, socket.socket]:
    """A socket that answers each connection with these bytes, or never."""
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(folder / "s"))
    server.listen()
    held = []

    def serve() -> None:
        while True:
            try:
                connection, _ = server.accept()
            except OSError:
                return
            held.append(connection)
            connection.recv(65_536)
            if reply is not None:
                connection.sendall(reply)
                connection.close()

    threading.Thread(target=serve, daemon=True).start()
    return DockerSocket(folder / "s"), server


@pytest.mark.parametrize(
    "reply",
    [
        b"",
        b"garbage\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n{}",
        b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{{",
        b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\n[1, 2, 3]",
    ],
    ids=["nothing", "garbage", "cut off", "not json", "a list"],
)
def test_an_answer_that_makes_no_sense_is_refused(tmp_path, reply):
    docker, server = answers(tmp_path, reply)
    sandbox = DockerSandbox(tmp_path)
    sandbox._socket = docker
    with server, pytest.raises(SandboxRejected, match="container_runtime_unavailable|invalid_runtime_inspection"):
        sandbox._inspect(CID)


def test_a_silent_docker_costs_only_the_time_allowed(tmp_path):
    docker, server = answers(tmp_path, None)
    sandbox = DockerSandbox(tmp_path)
    sandbox._socket = docker
    began = time.monotonic()
    with server, pytest.raises(SandboxRejected, match="container_runtime_unavailable"):
        sandbox._docker(["inspect", CID], timeout=0.3)
    assert 0.2 < time.monotonic() - began < 2


def test_an_endless_answer_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr("panestria.sandbox.docker_socket.LARGEST_ANSWER", 1000)
    docker, server = answers(tmp_path, b"HTTP/1.1 200 OK\r\n\r\n" + b"x" * 5000)
    with server, pytest.raises(DockerAnswerInvalid):
        docker.run(["inspect", CID], timeout=5)


# --- The worker's output, input and end


def test_output_of_both_kinds_arrives_and_the_workers_own_end_decides(tmp_path):
    program = "import os,sys;os.write(1,b'a'*50_000);os.write(2,b'b'*50_000);sys.exit(7)"
    with FakeDocker(tmp_path, program) as fake:
        receipt = execute(fake, tmp_path, output_bytes=200_000)
    assert receipt.reason == "process_failed" and receipt.exit_code == 7
    assert receipt.output == b"a" * 50_000 + b"b" * 50_000
    assert fake.requests[:2] == [f"POST /v1.44/containers/{CID}/attach", f"POST /v1.44/containers/{CID}/start"]


def test_only_the_allowed_output_is_kept(tmp_path):
    with FakeDocker(tmp_path, "import os,time;os.write(1,b'a'*5000);time.sleep(60)") as fake:
        receipt = execute(fake, tmp_path, output_bytes=4096)
    assert receipt.reason == "output_limit" and receipt.output == b"a" * 4096 and receipt.exit_code == 137


def test_the_output_is_read_until_the_worker_has_stopped(tmp_path):
    """Docker confirms the end of a worker only when somebody has taken its output."""
    program = "import os\nfor _ in range(100): os.write(1, b'a' * 65536)"  # More than the connection can hold.
    with FakeDocker(tmp_path, program, Faults(needs_reader=True)) as fake:
        receipt = execute(fake, tmp_path, output_bytes=4096)
        assert fake.child.returncode == 0  # All its words are out.
    assert receipt.reason == "output_limit" and receipt.output == b"a" * 4096 and receipt.elapsed_seconds < 3
    assert "sandbox-output" not in {thread.name for thread in threading.enumerate()}


def test_reading_ends_with_the_connection_although_the_worker_cannot_be_stopped(tmp_path, monkeypatch):
    def fails(self, args, *, timeout=30):
        raise SandboxRejected("container_operation_failed")

    monkeypatch.setattr(DockerSandbox, "_docker", fails)
    monkeypatch.setattr(DockerSandbox, "_inspect", lambda _self, _id: {"State": {"Running": True}})
    with FakeDocker(tmp_path, "import time;time.sleep(60)") as fake:
        with pytest.raises(SandboxRejected, match="container_operation_failed"):
            execute(fake, tmp_path, wall_seconds=0.3)
        assert "sandbox-output" not in {thread.name for thread in threading.enumerate()}


@pytest.mark.parametrize("cut_after", [0, 3, 8, 11], ids=["at once", "in the header", "before the text", "in the text"])
def test_a_lost_connection_does_not_hide_a_running_worker(tmp_path, cut_after):
    faults = Faults(cut_after=cut_after)
    with FakeDocker(tmp_path, "import os,time;os.write(1,b'PUBLIC');time.sleep(60)", faults) as fake:
        receipt = execute(fake, tmp_path, wall_seconds=1)
        assert not fake.state()["Running"]
    # A connection that ends between two pieces of output looks like a worker that closed its output: it may go on.
    assert receipt.reason == ("deadline_exceeded" if cut_after == 0 else "attachment_failed")
    assert receipt.exit_code == 137 and receipt.output == b""


@pytest.mark.parametrize("cut_after", [3, 11])
def test_output_that_is_cut_off_is_no_success(tmp_path, cut_after):
    """The worker ended well, but some of its words are missing."""
    with FakeDocker(tmp_path, "import os;os.write(1,b'PUBLIC')", Faults(cut_after=cut_after, cut_at_end=True)) as fake:
        receipt = execute(fake, tmp_path)
    assert receipt.reason == "attachment_failed" and receipt.exit_code == 0 and receipt.output == b""


@pytest.mark.parametrize("kind", [0, 3, 9])
def test_words_that_are_not_the_workers_are_no_output(tmp_path, kind):
    with FakeDocker(tmp_path, "import os;os.write(1,b'/home/owner')", Faults(kind=kind)) as fake:
        receipt = execute(fake, tmp_path)
    assert receipt.reason == "attachment_failed" and receipt.output == b""


def test_a_refused_attachment_starts_nothing(tmp_path):
    with FakeDocker(tmp_path, "", Faults(attach=404)) as fake:
        with pytest.raises(SandboxRejected, match="container_runtime_unavailable"):
            execute(fake, tmp_path)
        assert fake.requests == [f"POST /v1.44/containers/{CID}/attach"] and fake.child is None


def test_without_a_thread_to_spare_nothing_starts_and_nothing_stays_open(tmp_path, monkeypatch):
    ours, dockers = socket.socketpair()
    dockers.sendall(b"HTTP/1.1 101 UPGRADED\r\n\r\n")
    monkeypatch.setattr("panestria.sandbox.docker_socket._connected", lambda *_: ours)

    def none_left(_self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", none_left)
    sandbox = DockerSandbox(tmp_path)
    sandbox._socket = DockerSocket(tmp_path / "unused")
    with dockers:
        with pytest.raises(SandboxRejected, match="container_runtime_unavailable"):
            sandbox._attach(CID, with_input=True)
        dockers.settimeout(2)
        assert b"/attach?" in dockers.recv(4096) and dockers.recv(1) == b""  # Closed, although it was open twice.


@pytest.mark.parametrize("status", [404, 409, 500, 304])
def test_a_worker_that_did_not_start_is_no_success(tmp_path, status):
    with FakeDocker(tmp_path, "", Faults(start=status)) as fake:
        receipt = execute(fake, tmp_path)
    assert receipt.reason == "attachment_failed" and receipt.output == b""


def test_a_worker_whose_start_is_not_confirmed_is_stopped(tmp_path):
    with FakeDocker(tmp_path, "import time;time.sleep(60)", Faults(lose_start=True)) as fake:
        receipt = execute(fake, tmp_path)
        assert not fake.state()["Running"]
    assert receipt.reason == "attachment_failed" and receipt.exit_code == 137


@pytest.mark.parametrize("why", ["cancelled", "deadline_exceeded"])
def test_a_docker_that_does_not_start_the_worker_holds_nobody_up(tmp_path, monkeypatch, why):
    join = threading.Thread.join
    monkeypatch.setattr(threading.Thread, "join", lambda self, timeout=None: join(self, 0.1))
    cancel = threading.Event()
    timer = threading.Timer(0.3, cancel.set)
    began = time.monotonic()
    with FakeDocker(tmp_path, "", Faults(hold_start=threading.Event())) as fake:
        if why == "cancelled":
            timer.start()
        receipt = execute(fake, tmp_path, wall_seconds=30 if why == "cancelled" else 0.5, cancel=cancel)
        assert receipt.reason == why and time.monotonic() - began < 3 and fake.child is None


@pytest.mark.parametrize(
    "case,expected",
    [
        ("blocked-closed-output", "deadline_exceeded"),
        ("blocked-cancel", "cancelled"),
        ("early-input-close", "input_incomplete"),
        ("duplex-pressure", "completed"),
    ],
)
def test_input_and_output_do_not_block_each_other(tmp_path, case, expected):
    programs = {
        "blocked-closed-output": "import os,time;os.close(1);os.close(2);time.sleep(60)",
        "blocked-cancel": "import time;time.sleep(60)",
        "early-input-close": "import os,sys,time;os.close(0);sys.exit(0)",
        "duplex-pressure": "import os,sys;os.write(1,b'p'*8192);data=sys.stdin.buffer.read();"
        "os.write(1,str(len(data)).encode())",
    }
    cancel = threading.Event()
    timer = threading.Timer(0.3, cancel.set)
    if case == "blocked-cancel":
        timer.start()
    # More than the connection can hold, except where all of it is read.
    size = MAX_FRAME_BYTES if case == "duplex-pressure" else 4 * MAX_FRAME_BYTES
    began = time.monotonic()
    with FakeDocker(tmp_path, programs[case]) as fake:
        receipt = execute(fake, tmp_path, wall_seconds=1, output_bytes=16_384, cancel=cancel, input_frame=b"x" * size)
    assert receipt.reason == expected and time.monotonic() - began < 4
    if case == "duplex-pressure":
        assert receipt.output == b"p" * 8192 + str(MAX_FRAME_BYTES).encode()


def test_a_worker_that_closed_its_output_may_go_on(tmp_path):
    program = "import os,time;os.write(1,b'PUBLIC');os.close(1);os.close(2);time.sleep(.4)"
    with FakeDocker(tmp_path, program) as fake:
        receipt = execute(fake, tmp_path)
    assert receipt.reason == "completed" and receipt.output == b"PUBLIC" and receipt.elapsed_seconds > 0.4


def test_output_that_comes_late_belongs_to_a_worker_that_ended_in_time(tmp_path, monkeypatch):
    with FakeDocker(tmp_path, "import os,sys;os.write(1,b'LATE');sys.exit(7)", Faults(late=1.0)) as fake:
        receipt = execute(fake, tmp_path, wall_seconds=0.6)
    assert receipt.reason == "process_failed" and receipt.output == b"LATE" and receipt.elapsed_seconds > 0.9
    monkeypatch.setattr(runner, "LATE_OUTPUT_SECONDS", 0.2)
    other = tmp_path / "other"
    other.mkdir()
    with FakeDocker(other, "import sys;sys.exit(7)", Faults(late=30)) as fake:
        assert execute(fake, tmp_path, wall_seconds=0.6).reason == "deadline_exceeded"


def test_a_kill_counts_as_too_much_memory_only_if_docker_says_so(tmp_path):
    with FakeDocker(tmp_path, "import os,signal;os.kill(os.getpid(),signal.SIGKILL)") as fake:
        receipt = execute(fake, tmp_path)
    assert receipt.reason == "process_failed" and receipt.exit_code == 137 and not receipt.oom_killed


def test_nothing_stays_open_when_the_runner_cannot_follow(tmp_path, monkeypatch):
    import selectors

    class Broken(selectors.DefaultSelector):
        def register(self, fileobj, events, data=None):
            if data == "input":
                raise OSError("synthetic_registration_failure")
            return super().register(fileobj, events, data)

    attached = []
    attach = DockerSandbox._attach
    monkeypatch.setattr(DockerSandbox, "_attach", lambda *a, **k: attached.append(attach(*a, **k)) or attached[0])
    monkeypatch.setattr(runner.selectors, "DefaultSelector", Broken)
    with FakeDocker(tmp_path, "import time;time.sleep(60)") as fake:
        with pytest.raises(OSError, match="synthetic_registration_failure"):
            execute(fake, tmp_path, input_frame=b"x")
    assert attached[0].output.fileno() == -1 and attached[0].input is None and not attached[0]._starting.is_alive()


def test_no_program_is_started(tmp_path, monkeypatch):
    real = subprocess.Popen

    def only_the_fake(args, *rest, **options):
        assert args[0] != "docker"
        return real(args, *rest, **options)

    monkeypatch.setattr(subprocess, "Popen", only_the_fake)
    with FakeDocker(tmp_path, "print('x')") as fake:
        assert execute(fake, tmp_path).reason == "completed"
    assert json.dumps(fake.requests).count("/start") == 1
