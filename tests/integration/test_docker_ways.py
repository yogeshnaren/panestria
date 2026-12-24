"""E13: both ways to Docker make the same container, and a failure over the socket is never taken for a success."""

from __future__ import annotations

import contextlib
import json
import socket
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from test_sandbox_framed_stdin import Observed, removed, setup

from panestria.sandbox.profiles import ReadOnlyMount, SandboxProfile
from panestria.sandbox.runner import DockerSandbox

pytestmark = [pytest.mark.docker_boundary, pytest.mark.usefixtures("docker_way")]

# Different for every container.
OWN = ("Id", "Created", "Name", "GraphDriver", "ResolvConfPath", "HostnamePath", "HostsPath", "State", "Storage")


def settings(actual: dict[str, Any]) -> dict[str, Any]:
    """Everything that Docker says about a container, without what differs each time."""
    found = json.loads(json.dumps({key: value for key, value in actual.items() if key not in OWN}))
    found["Config"].pop("Hostname")
    found["Config"]["Labels"] = sorted(found["Config"]["Labels"])
    found["HostConfig"]["Ulimits"].sort(key=lambda limit: limit["Name"])
    found["Config"]["Env"].sort()  # The program shuffles them, and Docker the mounts.
    found["Mounts"].sort(key=lambda mount: mount["Destination"])
    for part in (found, found["Config"], found["HostConfig"]):
        for key in [key for key, value in part.items() if value in (None, [], {})]:
            del part[key]  # The program sends an empty list for some options that nobody gave.
    return found


@pytest.mark.parametrize("docker_way", ["socket"], indirect=True)
@pytest.mark.parametrize("name", ["scoped-code-edit", "restricted-offline"])
@pytest.mark.parametrize("frame", [None, b"{}"], ids=["closed", "input"])
def test_the_container_is_the_same_as_the_programs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, frame: bytes | None
) -> None:
    root, workspace, profile = setup(tmp_path)
    profile = replace(profile, name=name, cpu_nanos=1_500_000_000, stdin_mode="native-frame-v1" if frame else "closed")
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    mounts = (ReadOnlyMount(inputs, "/runtime/inputs"),)
    seen = []
    for program in ("0", "1"):
        monkeypatch.setenv("PANESTRIA_DOCKER_PROGRAM", program)
        sandbox = Observed(root, runtime_mounts=mounts)
        assert (sandbox._socket is None) is (program == "1")
        receipt = sandbox.run(workspace, ("/usr/local/bin/python", "-c", "print(1)"), profile, input_frame=frame)
        assert receipt.reason == "completed" and receipt.output == b"1\n"
        removed(receipt)
        seen.append(settings(sandbox.actual))
    assert seen[0] == seen[1]
    assert seen[0]["HostConfig"]["NanoCpus"] == 1_500_000_000 and len(seen[0]["Mounts"]) >= 2


class Between:
    """Stands between the runner and the real Docker. It can refuse or delay a request, and drop all connections."""

    def __init__(self, folder: Path, *, refuse: str = "never", delay: str = "never", seconds: float = 0) -> None:
        self.path, self.refuse, self.delay, self.seconds = folder / "between.sock", refuse, delay, seconds
        self.connections: list[socket.socket] = []
        self.server = socket.socket(socket.AF_UNIX)
        self.server.bind(str(self.path))
        self.server.listen()
        threading.Thread(target=self._serve, daemon=True).start()

    def __enter__(self) -> Between:
        return self

    def __exit__(self, *_: object) -> None:
        self.server.close()
        self.drop()

    def drop(self) -> None:
        for connection in list(self.connections):
            with contextlib.suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)

    def _serve(self) -> None:
        with contextlib.suppress(OSError):
            while True:
                ours, docker = self.server.accept()[0], socket.socket(socket.AF_UNIX)
                docker.connect("/var/run/docker.sock")
                self.connections += [ours, docker]
                threading.Thread(target=self._pass_on, args=(ours, docker, True), daemon=True).start()
                threading.Thread(target=self._pass_on, args=(docker, ours, False), daemon=True).start()

    def _pass_on(self, source: socket.socket, target: socket.socket, asks: bool) -> None:
        with contextlib.suppress(OSError):
            while part := source.recv(65_536):
                request = part.partition(b"\r\n")[0].decode(errors="replace").partition(" HTTP/")[0]
                if asks and request.partition("?")[0].endswith(self.refuse):
                    source.sendall(b"HTTP/1.1 500 X\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    break
                if asks and request.partition("?")[0].endswith(self.delay):
                    time.sleep(self.seconds)
                target.sendall(part)
            target.shutdown(socket.SHUT_WR)


@pytest.fixture
def behind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., Between]]:
    with contextlib.ExitStack() as stack:

        def between(**options: Any) -> Between:
            made = stack.enter_context(Between(tmp_path, **options))
            monkeypatch.setenv("DOCKER_HOST", f"unix://{made.path}")
            return made

        yield between


def test_a_start_that_fails_is_no_success(tmp_path: Path, behind: Any, docker_way: str) -> None:
    root, workspace, profile = setup(tmp_path)
    profile = replace(profile, name="scoped-code-edit")  # It may write to its workspace.
    behind(refuse="/start")
    program = "open('/workspace/must-not-exist','w')"
    sandbox = DockerSandbox(root)
    assert (sandbox._socket is None) is (docker_way == "program")
    receipt = sandbox.run(workspace, ("/usr/local/bin/python", "-c", program), profile, input_frame=b"x")
    assert receipt.reason in ("attachment_failed", "input_incomplete") and receipt.output == b""
    assert list(workspace.iterdir()) == []
    removed(receipt)


@pytest.mark.parametrize("seconds", [0.5, 60], ids=["ends", "runs on"])
def test_a_worker_whose_connections_are_lost_is_no_success(tmp_path: Path, behind: Any, seconds: float) -> None:
    """As when Docker is restarted while the containers go on. The rest of the output is missing."""
    root, workspace, profile = setup(tmp_path, seconds=10)
    profile = replace(profile, name="scoped-code-edit", stdin_mode="closed")
    between = behind()
    program = (
        "import time;from pathlib import Path;print('FIRST',flush=True);Path('/workspace/first').touch()\n"
        "while not Path('/workspace/lost').exists(): time.sleep(.01)\n"
        f"print('SECOND: 1 test failed',flush=True);time.sleep({seconds})"
    )

    def drop() -> None:
        while not (workspace / "first").exists():
            time.sleep(0.01)
        time.sleep(0.1)
        between.drop()
        (workspace / "lost").touch()

    threading.Thread(target=drop, daemon=True).start()
    receipt = DockerSandbox(root).run(workspace, ("/usr/local/bin/python", "-c", program), profile)
    assert receipt.reason == "attachment_failed" and receipt.output == b"" and receipt.elapsed_seconds < 5
    removed(receipt)


@pytest.mark.parametrize("step", ["/attach", "/wait", "/start"])
@pytest.mark.parametrize("why", ["cancelled", "deadline_exceeded"])
def test_a_slow_docker_does_not_delay_the_end(tmp_path: Path, behind: Any, step: str, why: str) -> None:
    root, workspace, profile = setup(tmp_path, seconds=30 if why == "cancelled" else 1)
    behind(delay=step, seconds=3)
    cancel = threading.Event()
    if why == "cancelled":
        threading.Timer(1, cancel.set).start()
    program = "import time;time.sleep(60)"
    receipt = DockerSandbox(root).run(
        workspace, ("/usr/local/bin/python", "-c", program), replace(profile, stdin_mode="closed"), cancel=cancel
    )
    assert receipt.reason == why and receipt.elapsed_seconds < 2.5
    removed(receipt)


def test_the_profile_of_a_plain_command_works_both_ways(tmp_path: Path) -> None:
    root, workspace, profile = setup(tmp_path)
    plain = SandboxProfile(uid=profile.uid, gid=profile.gid)
    receipt = DockerSandbox(root).run(workspace, ("/usr/local/bin/python", "-c", "print('ü')"), plain)
    assert receipt.reason == "completed" and receipt.output == "ü\n".encode()
    removed(receipt)
