"""E13: the direct way to Docker. Each test that imitates a failure of the ``docker`` program has its counterpart here.

The tests with real containers run both ways, see ``docker_way`` in ``tests/conftest.py``.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import socket
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs
from uuid import uuid4

import pytest

import panestria.sandbox.runner as runner
from docker_socket_support import CID, FakeDocker, Faults
from panestria.sandbox.docker_socket import (
    DockerAnswerInvalid,
    DockerSocket,
    SocketAttachment,
    _request,
    container,
    docker_socket,
)
from panestria.sandbox.native_tool_input import MAX_FRAME_BYTES
from panestria.sandbox.profiles import SandboxProfile, SandboxRejected
from panestria.sandbox.runner import DockerSandbox, SandboxLaunchReference, SandboxLaunchUncertain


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
        {"DOCKER_TLS_VERIFY": "1"},
        {"DOCKER_TLS": "1"},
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


def test_another_version_of_docker_behind_the_same_socket_is_noticed(home, monkeypatch):
    minute = 10_000 * 60.0
    monkeypatch.setattr("panestria.sandbox.docker_socket.time", SimpleNamespace(monotonic=lambda: minute))
    with FakeDocker(home) as fake:
        monkeypatch.setenv("DOCKER_HOST", f"unix://{fake.path}")
        assert docker_socket() is not None
        fake.faults.version = {"MinAPIVersion": "1.60", "ApiVersion": "1.70"}
        assert docker_socket() is not None
        minute += 60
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


def test_the_steps_for_networks():
    make = ("network", "create", "--internal", "--opt", "a.b=c", "--label", "x=y=z", "--label", "p=q", "name")
    body = {"Name": "name", "Internal": True, "Driver": "bridge", "Options": {"a.b": "c"}}
    asked = {
        make: ("POST", "/networks/create", body | {"Labels": {"x": "y=z", "p": "q"}}),
        ("network", "connect", "n/1", CID): ("POST", "/networks/n%2F1/connect", {"Container": CID}),
        ("network", "inspect", "n"): ("GET", "/networks/n", None),
        ("network", "rm", "--force", "n"): ("DELETE", "/networks/n", None),
        ("version", "--format", "{{.Server.APIVersion}}"): ("GET", "/version", None),
    }
    for args, request in asked.items():
        assert _request(list(args)) == request
    method, target, body = _request(["network", "ls", "--quiet", "--no-trunc", "--filter", "label=a=b"])
    assert (method, body) == ("GET", None)
    assert parse_qs(target.removeprefix("/networks?")) == {"filters": ['{"label": ["a=b"]}']}


@pytest.mark.parametrize(
    "args",
    [
        ["network", "create", "name"],  # It would lead to the internet.
        ["network", "create", "--internal", "--ipv6", "name"],
        ["network", "create", "--internal", "--opt", "a=b"],
        ["network", "create", "--internal", "--subnet", "10.0.0.0/8", "name"],
        ["network", "rm", "n"],
        ["network", "prune", "--force"],
        ["network", "connect", "--ip", "10.0.0.1", "n", CID],
    ],
)
def test_a_step_for_networks_that_it_does_not_know_is_refused(args):
    with pytest.raises((DockerAnswerInvalid, LookupError, ValueError)):  # `run` makes one of all.
        _request(args)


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
        ["--mount", "type=bind,src=/x,dst=/x,readonly=false"],
        ["--ulimit", "nofile"],
        ["--attach", "everything"],
        ["--security-opt", "seccomp=unconfined"],
        ["-v", "/:/host"],
        ["--detach-keys"],
    ],
)
def test_an_option_that_it_does_not_know_is_refused(more):
    known = ["--mount", "type=bind,src=/x,dst=/x,readonly", "--attach", "stdin", "--security-opt"]
    assert container([*OPTIONS, *known, "no-new-privileges=true", "image", "a", "--b"])[1]["Cmd"] == ["a", "--b"]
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


def answers(
    folder: Path, reply: bytes | None, *, drops: bytes = b"", pause: float = 0.02
) -> tuple[DockerSocket, socket.socket]:
    """A socket that answers each connection with these bytes, or never. ``drops`` follow one by one, slowly."""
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
                with contextlib.suppress(OSError):
                    for each in drops:
                        connection.sendall(bytes([each]))
                        time.sleep(pause)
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


@pytest.mark.parametrize("answer", [b"null", b"[]", b'"x"', b"5", b"{}", b"{"])
def test_a_container_is_looked_for_if_the_answer_about_it_makes_no_sense(tmp_path, answer):
    """It may exist all the same."""
    docker, server = answers(tmp_path, b"HTTP/1.1 201 X\r\nContent-Length: %d\r\n\r\n%s" % (len(answer), answer))
    sandbox = DockerSandbox(tmp_path)
    sandbox._socket = docker
    launch = SandboxLaunchReference(str(uuid4()), str(uuid4()), "a" * 64, "sha256:" + "b" * 64)
    with server, pytest.raises(SandboxLaunchUncertain):
        sandbox._launch(launch, ["create", *OPTIONS, "image"])


@pytest.mark.parametrize("status", [301, 304, 404, 500])
def test_only_an_answer_that_says_so_is_a_success(tmp_path, status):
    docker, server = answers(tmp_path, b"HTTP/1.1 %d X\r\nContent-Length: 0\r\n\r\n" % status)
    with server:
        assert docker.run(["kill", CID], timeout=5).returncode == 1


@pytest.mark.parametrize("beginning", [b"HTTP/1.1 200 OK\r\n", b"HTTP/1.1 200 OK\r\n\r\n"], ids=["head", "content"])
def test_an_answer_that_comes_in_drops_costs_only_the_time_allowed(tmp_path, beginning):
    docker, server = answers(tmp_path, beginning, drops=b"X-A: b\r\n" * 100)
    began = time.monotonic()
    with server, pytest.raises((OSError, http.client.HTTPException)):
        docker.run(["inspect", CID], timeout=0.3)
    assert 0.2 < time.monotonic() - began < 5


def test_the_time_allowed_is_for_the_whole_answer(tmp_path):
    docker, server = answers(tmp_path, b"HTTP/1.1 200 OK\r\n", drops=b"XY", pause=0.8)
    began = time.monotonic()
    with server, pytest.raises((OSError, http.client.HTTPException)):
        docker.run(["inspect", CID], timeout=1)
    assert 0.9 < time.monotonic() - began < 2.4  # And not another second after "Y".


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
    steps = [f"POST /v1.44/containers/{CID}/{step}" for step in ("attach", "wait", "start")]
    assert fake.requests[:3] == steps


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
    # The end of the output alone looks like a worker that closed it: it may go on.
    assert receipt.reason == ("deadline_exceeded" if cut_after == 0 else "attachment_failed")
    assert receipt.exit_code == 137 and receipt.output == b""


@pytest.mark.parametrize("cut_after", [3, 11])
def test_output_that_is_cut_off_is_no_success(tmp_path, cut_after):
    """The worker ended well, but some of its words are missing."""
    with FakeDocker(tmp_path, "import os;os.write(1,b'PUBLIC')", Faults(cut_after=cut_after, cut_at_end=True)) as fake:
        receipt = execute(fake, tmp_path)
    assert receipt.reason == "attachment_failed" and receipt.exit_code == 0 and receipt.output == b""


@pytest.mark.parametrize("seconds", [0.3, 30], ids=["ends", "runs on"])
def test_all_connections_lost_between_two_pieces_is_no_success(tmp_path, seconds):
    """As when Docker is restarted. The rest of the output is missing, although the worker itself ends well."""
    program = f"import os,time;os.write(1,b'FIRST');time.sleep(.2);os.write(1,b'FAILED');time.sleep({seconds})"
    with FakeDocker(tmp_path, program, Faults(cut_after=13, cut_all=True)) as fake:
        receipt = execute(fake, tmp_path)
        assert not fake.state()["Running"]
    assert receipt.reason == "attachment_failed" and receipt.output == b"" and receipt.elapsed_seconds < 3


@pytest.mark.parametrize(
    "faults",
    [
        {"wait": 404},
        {"wait": 500},
        {"word": {"Error": {"Message": "x"}}},
        {"word": {"StatusCode": 5}},  # Its other answer says 0.
        {"word": {"StatusCode": False}},
        {"word": {"StatusCode": "0"}},
    ],
)
def test_without_dockers_word_that_the_worker_ended_it_is_no_success(tmp_path, faults):
    with FakeDocker(tmp_path, "import os;os.write(1,b'PUBLIC')", Faults(**faults)) as fake:
        receipt = execute(fake, tmp_path)
        assert (fake.child is None) is ("wait" in faults)  # Then nothing is started.
    assert receipt.reason == "attachment_failed" and receipt.output == b""


def test_a_worker_that_docker_never_calls_ended_is_no_success(tmp_path, monkeypatch):
    monkeypatch.setattr("panestria.sandbox.docker_socket._END_SECONDS", 0.2)
    with FakeDocker(tmp_path, "import os;os.write(1,b'PUBLIC')", Faults(silent=True)) as fake:
        receipt = execute(fake, tmp_path)
    assert receipt.reason == "attachment_failed" and receipt.output == b""


def test_a_worker_may_run_longer_than_docker_may_take_for_an_answer(tmp_path, monkeypatch):
    monkeypatch.setattr("panestria.sandbox.docker_socket._ANSWER_SECONDS", 0.3)
    with FakeDocker(tmp_path, "import time;time.sleep(.8);print('DONE',flush=True)") as fake:
        receipt = execute(fake, tmp_path)
    assert receipt.reason == "completed" and receipt.output == b"DONE\n" and receipt.elapsed_seconds > 0.8


@pytest.mark.parametrize("step", ["/wait", "/start"])
def test_a_slow_docker_costs_time_and_not_the_run(tmp_path, monkeypatch, step):
    """As with the program. Only the run's own time limit ends it."""
    monkeypatch.setattr("panestria.sandbox.docker_socket._ANSWER_SECONDS", 0.3)
    answer = threading.Event()
    with FakeDocker(tmp_path, "print('DONE',flush=True)", Faults(hold=(step, answer))) as fake:
        threading.Timer(0.8, answer.set).start()
        receipt = execute(fake, tmp_path)
    assert receipt.reason == "completed" and receipt.output == b"DONE\n" and receipt.elapsed_seconds > 0.7


def test_closing_waits_for_the_thread_that_starts(tmp_path):
    def slowly() -> bool:
        if threading.current_thread().name == "sandbox-start":
            time.sleep(0.3)
        return False

    with FakeDocker(tmp_path, "import time;time.sleep(60)") as fake:
        attached = SocketAttachment(DockerSocket(fake.path), CID, with_input=False, over=slowly)
        attached.close()
        assert not attached._starting.is_alive()


def test_a_read_that_fails_ends_the_other_requests(tmp_path):
    ours, dockers = socket.socketpair()
    waiting, other_end = socket.socketpair()
    attached = SocketAttachment.__new__(SocketAttachment)
    attached._broken = attached._stopped = False
    attached._code, attached._lock, attached._requests = 0, threading.Lock(), [waiting]
    attached.output = ours
    ours.close()
    with dockers, waiting, other_end:
        other_end.settimeout(5)
        assert attached.read() is None and attached.ended() and other_end.recv(1) == b""


def test_an_attachment_that_was_stopped_starts_nothing(tmp_path):
    """Between Docker's two answers there is no request that could be ended."""
    made, attached = threading.Event(), []

    def stopped_meanwhile() -> bool:
        if threading.current_thread().name == "sandbox-start" and made.wait(5):
            attached[0].stop()
        return False

    with FakeDocker(tmp_path) as fake:
        attached.append(SocketAttachment(DockerSocket(fake.path), CID, with_input=False, over=stopped_meanwhile))
        made.set()
        assert attached[0].exit_code() is None and attached[0].ended()
        attached[0].close()
    assert [each.rpartition("/")[2] for each in fake.requests] == ["attach", "wait"]


def test_a_header_that_makes_no_sense_ends_the_output(tmp_path):
    ours, dockers = socket.socketpair()
    attached = SocketAttachment.__new__(SocketAttachment)
    attached._broken = attached._stopped = False
    attached._header, attached._left, attached._lock, attached._requests = bytearray(), 0, threading.Lock(), []
    attached.output = ours
    with ours, dockers:
        dockers.sendall(b"\1\0\0\0\0\0\0\1a\1\0\1\0\0\0\0\1b")
        assert attached.read() is None and attached.ended()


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
            sandbox._attach(CID, with_input=True, over=lambda: False)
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
@pytest.mark.parametrize("step", ["/attach", "/wait", "/start"])
@pytest.mark.parametrize("frame", [None, b"x"], ids=["closed", "input"])
def test_a_docker_that_does_not_answer_holds_nobody_up(tmp_path, why, step, frame):
    cancel = threading.Event()
    timer = threading.Timer(0.3, cancel.set)
    began = time.monotonic()
    with FakeDocker(tmp_path, "", Faults(hold=(step, threading.Event()))) as fake:
        if why == "cancelled":
            timer.start()
        seconds = 30 if why == "cancelled" else 0.5
        receipt = execute(fake, tmp_path, wall_seconds=seconds, cancel=cancel, input_frame=frame)
        assert receipt.reason == why and time.monotonic() - began < 4 and fake.child is None
        assert "sandbox-start" not in {thread.name for thread in threading.enumerate()}
        asked = [each.rpartition("/")[2] for each in fake.requests if each.startswith("POST")]
        assert asked == {"/attach": ["attach"], "/wait": ["attach", "wait"]}.get(step, ["attach", "wait", "start"])


@pytest.mark.parametrize("step", ["/attach", "/wait"])
def test_nothing_is_started_after_a_cancellation(tmp_path, step):
    cancel, answer = threading.Event(), threading.Event()
    with FakeDocker(tmp_path, "", Faults(hold=(step, answer))) as fake:

        def cancel_and_answer() -> None:
            cancel.set()
            answer.set()

        threading.Timer(0.3, cancel_and_answer).start()
        receipt = execute(fake, tmp_path, cancel=cancel)
        assert receipt.reason == "cancelled" and fake.child is None
        assert f"POST /v1.44/containers/{CID}/start" not in fake.requests


def test_a_worker_that_starts_after_the_cancellation_is_stopped(tmp_path, monkeypatch):
    """Docker had the request to start before the cancellation, and answers it after the runner has looked."""
    cancel, answer = threading.Event(), threading.Event()
    stop = SocketAttachment.stop

    def stop_late(self):
        answer.set()
        assert fake.started.wait(5) and fake._running.wait(5)
        stop(self)

    monkeypatch.setattr(SocketAttachment, "stop", stop_late)
    with FakeDocker(tmp_path, "import time;time.sleep(60)", Faults(hold=("/start", answer))) as fake:
        threading.Timer(0.3, cancel.set).start()
        receipt = execute(fake, tmp_path, cancel=cancel)
        assert receipt.reason == "cancelled" and receipt.exit_code == 137 and receipt.elapsed_seconds < 4
        assert not fake.state()["Running"]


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
