"""E13: both ways to Docker make the same container, and a failure over the socket is never taken for a success."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from test_sandbox_framed_stdin import Observed, removed, setup

from panestria.sandbox.docker_socket import DockerAnswerInvalid, DockerSocket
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


@pytest.mark.parametrize("docker_way", ["socket"], indirect=True)
def test_a_start_that_fails_is_no_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, workspace, profile = setup(tmp_path)
    exchange = DockerSocket.exchange

    def fail_start(self: DockerSocket, method: str, target: str, *args: Any, **options: Any) -> tuple[int, bytes]:
        if target.endswith("/start"):
            raise DockerAnswerInvalid("synthetic")
        return exchange(self, method, target, *args, **options)

    monkeypatch.setattr(DockerSocket, "exchange", fail_start)
    program = "open('/workspace/must-not-exist','w')"
    receipt = DockerSandbox(root).run(workspace, ("/usr/local/bin/python", "-c", program), profile, input_frame=b"x")
    assert receipt.reason in ("attachment_failed", "input_incomplete") and receipt.output == b""
    assert list(workspace.iterdir()) == []
    removed(receipt)


@pytest.mark.parametrize("docker_way", ["socket"], indirect=True)
def test_a_lost_connection_does_not_hide_a_running_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, workspace, profile = setup(tmp_path, seconds=2)
    attached: list[Any] = []
    attach = DockerSandbox._attach

    def cut(self: DockerSandbox, container_id: str, *, with_input: bool) -> Any:
        attached.append(attach(self, container_id, with_input=with_input))

        def when_running() -> None:
            while not json.loads(
                subprocess.run(["docker", "inspect", container_id], capture_output=True, check=True).stdout
            )[0]["State"]["Running"]:
                time.sleep(0.02)
            attached[0].stop()

        threading.Thread(target=when_running).start()
        return attached[0]

    monkeypatch.setattr(DockerSandbox, "_attach", cut)
    began = time.monotonic()
    receipt = DockerSandbox(root).run(
        workspace, ("/usr/local/bin/python", "-c", "import time;time.sleep(60)"), profile, input_frame=b"x"
    )
    assert receipt.reason == "deadline_exceeded" and receipt.exit_code == 137 and time.monotonic() - began < 6
    removed(receipt)


def test_the_profile_of_a_plain_command_works_both_ways(tmp_path: Path) -> None:
    root, workspace, profile = setup(tmp_path)
    plain = SandboxProfile(uid=profile.uid, gid=profile.gid)
    receipt = DockerSandbox(root).run(workspace, ("/usr/local/bin/python", "-c", "print('ü')"), plain)
    assert receipt.reason == "completed" and receipt.output == "ü\n".encode()
    removed(receipt)
