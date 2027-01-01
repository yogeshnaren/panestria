"""The container of an agent with a real Docker. Its program is a stand-in that does what it is told.

No Codex, no account, no model and no internet is used here. `test_codex_container_live.py` has the real program.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from test_agent_threads import ME, Threads, fleet  # noqa: F401
from test_codex_threads import ID, TURN_STARTS, Play, command, ended

from agent_container_support import (
    FIXTURES,
    HOST,
    SMALL,
    Shouts,
    Stand,
    lead_to,
    soon,
    stand_in,
)
from panestria.execution.fleet import Fleet
from panestria.kernel.errors import KernelDenied
from panestria.kernel.threads import ThreadRun
from panestria.ops.postgres_client import POSTGRES_IMAGE
from panestria.sandbox import agent_container, native_proxy_relay
from panestria.sandbox.agent_container import ENVIRONMENT, STATE
from panestria.sandbox.egress import THREAD

pytestmark = pytest.mark.docker_boundary


@pytest.fixture
def stand(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Stand]:
    stand = Stand(tmp_path_factory.mktemp("c"), stand_in())  # A short path, because sockets are in it.
    yield stand
    stand.clean()


def opening(stand: Stand, method: str = "thread/start", vendor_id: str = ID) -> list[Any]:
    return json.loads(json.dumps(Play(stand.project).opening(method)).replace(ID, vendor_id))


# A whole conversation, and what an allowed command reaches.


def test_an_allowed_command_does_not_get_out(
    fleet: Threads,  # noqa: F811
    stand: Stand,
    docker_way: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = tmp_path / "secret"
    secret.write_text("of the owner")
    monkeypatch.setenv("PANESTRIA_SECRET", "of the owner")
    server, abstract = Shouts(tmp_path), f"panestria-test-{uuid4()}"
    asked = lead_to(server.socket.getsockname(), monkeypatch)
    shutil.copy(FIXTURES / "way_out.py", stand.project)
    known = {
        "host": HOST,
        "port": server.socket.getsockname()[1],
        "abstract": abstract,
        "home": str(Path.home()),
        "read": [str(secret), str(stand.root / "programs"), str(stand.root / "threads"), str(stand.sign_in.parent)]
        + ["/etc/shadow", str(stand.project / "way_out.py")],
        "write": [str(secret), "/new", "/etc/passwd", "/gateway/new", "/panestria/start.py", "/panestria/relay.py"]
        + ["/panestria/bin/fake_codex.py", "/panestria/new", f"{stand.project.parent}/new", "/tmp/new", f"{STATE}/new"]
        + [f"{STATE}/sessions/new"],
        "memory": SMALL.memory_bytes,
        "tmp": SMALL.tmp_bytes,
    }
    (stand.project / "known.json").write_text(json.dumps(known))
    run = ["run", "python way_out.py answers.json known.json"]
    stand.steps(*opening(stand), *TURN_STARTS, command(), ["expect", None], run, ended())
    held = Fleet(fleet.db.dsn, ME, stand.launcher)
    with server.socket, socket.socket(socket.AF_UNIX) as listening:
        listening.bind("\0" + abstract)
        listening.listen()
        try:
            held.start()
            assert held._ready.wait(10)
            thread_id = fleet.create(agent="codex", title="Get out")
            held.run(thread_id)
            fleet.order(thread_id, order_id=str(uuid4()), kind="MESSAGE", text="Go")
            held.wake(thread_id)
            (request,) = soon(fleet.waiting)
            assert not (stand.project / "answers.json").exists()
            fleet.decide(request.id, sha256=request.sha256, allow=True)
            held.wake(thread_id)
            soon(lambda: fleet.thread(thread_id).state == "IDLE", 60)
            (now,) = stand.runs
            assert len(stand.processes(now)) == 3  # The init process, the relay and the program.
            fleet.order(thread_id, order_id=str(uuid4()), kind="CLOSE", text="")
            held.wake(thread_id)
            soon(lambda: fleet.thread(thread_id).can_start)
            assert fleet.thread(thread_id).state == "CLOSED" and stand.nothing_is_left()

            stand.steps(*opening(stand, "thread/resume"))  # The next run of the same conversation.
            held.run(thread_id)
            soon(lambda: "thread/resume" in stand.record())
            assert [each.number for each in stand.runs] == [1, 2] and len(stand.containers()) == 1
        finally:
            held.close()
    soon(stand.nothing_is_left)

    found = json.loads((stand.project / "answers.json").read_text())
    nothing, denied, read_only = "No such file or directory", "Permission denied", "Read-only file system"
    assert found["files"] == {
        str(secret): nothing,
        str(stand.root / "programs"): nothing,
        str(stand.root / "threads"): nothing,
        str(stand.sign_in.parent): nothing,
        "/etc/shadow": denied,
        str(stand.project / "way_out.py"): '"""What an allowed c',
    }
    assert found["written"] == {
        str(secret): nothing,
        "/new": read_only,
        "/etc/passwd": denied,
        "/gateway/new": read_only,
        "/panestria/start.py": read_only,
        "/panestria/relay.py": read_only,
        "/panestria/bin/fake_codex.py": read_only,
        "/panestria/new": read_only,
        f"{stand.project.parent}/new": denied,
        "/tmp/new": "written",
        f"{STATE}/new": "written",
        f"{STATE}/sessions/new": "written",
    }
    assert secret.read_text() == "of the owner"
    assert [path.name for path in stand.kept(now).iterdir()] == ["new"]
    assert (stand.project / "made here").stat().st_uid == os.getuid()
    assert found["home"] == found["docker"] == nothing
    assert found["abstract"] == found["host"] == "Connection refused"
    assert found["internet"] == "Network is unreachable"
    assert found["raw"] == found["root"] == found["namespace"] == found["mount"] == "Operation not permitted"
    assert found["interfaces"] == ["lo"]
    forbidden = "HTTP/1.1 403 Forbidden"
    assert found["other host"] == found["other vendor"] == found["past the relay"] == forbidden
    assert found["other name"] == found["other name past the relay"] == "no answer"
    assert found["allowed"] == "WORKS"
    assert set(asked) == {"example.com:443", "api.anthropic.com:443", f"{HOST}:443"}
    assert found["ids"] == [os.getuid(), os.getgid(), [os.getgid()]]
    assert found["capabilities"] == ["0" * 16] * 5
    assert (found["no new privileges"], found["filter"], found["core"]) == ("1", "2", [0, 0])
    assert found["processes"][0] == "Resource temporarily unavailable" and 80 < found["processes"][1] < SMALL.pids
    assert found["memory"] == "SIGKILL" and found["full"] == "No space left on device"
    assert found["environment"] == {**ENVIRONMENT, "CODEX_HOME": STATE}


# What lasts, and what all threads share.


def shell(
    stand: Stand, command: str, run: ThreadRun | None = None, sign_in: str = "auth.json"
) -> tuple[ThreadRun, str]:
    """What an allowed command says in a run of its own."""
    stand.pin = stand_in(sign_in=sign_in)
    stand.launcher = stand.another()
    out = stand.project / "out"
    out.write_text("")
    run, thread = stand.start(["run", f"({command}) > out 2>&1"], ["exit", 0], run=run)
    soon(lambda: thread.stop_reason)
    soon(stand.nothing_is_left)
    return run, out.read_text()


ALL = f"cd {STATE} && find . -mindepth 1 | sort"


def test_the_next_run_finds_the_conversation_and_nothing_else(stand: Stand) -> None:
    stand.sign_in.write_text("made up")
    stand.sign_in.chmod(0o600)
    write = "mkdir rules plugins && touch config.toml managed_config.toml hooks.json .env AGENTS.md rules/x plugins/x"
    first, said = shell(stand, f"{ALL} && {write} && echo mine > sessions/mine && {ALL} | wc -l")
    assert said.split() == ["./auth.json", "./sessions", "12"]
    again = ThreadRun(first.thread_id, 2, None, None)
    assert shell(stand, f"{ALL}; cat sessions/mine", again)[1].split() == [
        "./auth.json",
        "./sessions",
        "./sessions/mine",
        "mine",
    ]
    other, said = shell(stand, ALL)
    assert said.split() == ["./auth.json", "./sessions"]
    assert stand.kept(first).stat().st_mode & 0o777 == 0o700 and not list(stand.kept(other).iterdir())


def test_a_command_writes_in_the_sign_in_and_cannot_put_another_file_there(stand: Stand) -> None:
    stand.sign_in.write_text("made up")
    stand.sign_in.chmod(0o600)
    number, busy = stand.sign_in.stat().st_ino, "Device or resource busy"
    _, said = shell(
        stand, f"cd {STATE}; rm -f auth.json; touch x; mv -f x auth.json; ln auth.json y; echo new > auth.json"
    )
    assert said.count(busy) == 2 and "Invalid cross-device link" in said and len(said.splitlines()) == 3, said
    assert list(stand.sign_in.parent.iterdir()) == [stand.sign_in]
    assert (stand.sign_in.read_text(), stand.sign_in.stat().st_ino) == ("new\n", number)
    assert shell(stand, f"cat {STATE}/auth.json")[1] == "new\n"

    shell(stand, f"chmod 644 {STATE}/auth.json")
    with pytest.raises(KernelDenied, match="^agent_sign_in_damaged$"):
        shell(stand, ALL)


def test_a_thread_can_open_more_connections_than_a_task(stand: Stand) -> None:
    """The relay in the container has other limits for a task: 16 connections, and then it ends."""
    ask = r"exec 3<>/dev/tcp/127.0.0.1/18080; printf 'CONNECT example.com:443 HTTP/1.1\r\n\r\n' >&3; head -n 1 <&3"
    _, said = shell(stand, f"for i in $(seq 20); do {ask}; done", sign_in="")
    assert said.splitlines() == ["HTTP/1.1 403 Forbidden"] * 20


# Every way to an end. After each, nothing is left: no container, no socket of a gate, no process.

DEAF = ["deaf", 600]  # It hears neither the signal nor the end of its input.
ENDS = {  # The last step, and the exit code in the log.
    "it ends": (["exit", 0], ""),
    "it fails": (["exit", 9], "9"),
    "it crashes": (["run", "kill -SEGV $PPID"], "139"),
    "a child stays": (["child", 600], ""),
    "what it started stays": (["run", "setsid sleep 600 & setsid sleep 600 & kill -9 $PPID"], "137"),
}


@pytest.mark.parametrize("end", ENDS)
def test_nothing_is_left_when_the_program_ends(stand: Stand, caplog: pytest.LogCaptureFixture, end: str) -> None:
    last, code = ENDS[end]
    run, thread = stand.start(*opening(stand), ["sleep", 1], last)
    assert thread.open() == ID
    assert stand.processes(run) and all(group.is_dir() for group in stand.groups)
    soon(lambda: thread.stop_reason)
    soon(stand.nothing_is_left)
    assert thread.stop_reason == "process_ended"
    assert stand.launcher.gone(run)
    said = [json.loads(message)["cause"] for message in caplog.messages]
    assert said == [f"exit code {code}"] * bool(code)


@pytest.mark.parametrize("last", [["sleep", 600], DEAF, ["run", "sleep 600"]], ids=["waits", "deaf", "command"])
def test_nothing_is_left_after_a_close(
    stand: Stand, docker_way: str, caplog: pytest.LogCaptureFixture, last: list[Any]
) -> None:
    run, thread = stand.start(*opening(stand), last)
    thread.open()
    assert len(stand.processes(run)) >= 3
    thread.close()
    assert stand.nothing_is_left()
    assert stand.launcher.gone(run) and not caplog.messages


def test_nothing_is_left_when_the_docker_program_is_killed(stand: Stand) -> None:
    run, thread = stand.start(*opening(stand), DEAF)
    thread.open()
    stand.processes(run)
    thread._process.kill()
    soon(lambda: thread.stop_reason)
    soon(stand.nothing_is_left)


def test_the_next_server_ends_what_a_killed_one_has_left(
    fleet: Threads,  # noqa: F811
    stand: Stand,
) -> None:
    thread_id = fleet.create(agent="codex", title="Goes on")
    stand.steps(*opening(stand), DEAF)
    told = json.dumps([fleet.db.dsn, str(stand.root), str(stand.project), stand.project_id, thread_id])
    child = Path(__file__).parents[1] / "fixtures" / "agent_server_child.py"
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    server = subprocess.Popen([sys.executable, str(child), told], stdout=subprocess.PIPE, text=True, env=env)
    try:
        assert server.stdout is not None and server.stdout.readline() == "runs\n"
        soon(lambda: '"thread/start"' in stand.record())
        run = ThreadRun(thread_id, 1, None, None)
        assert stand.processes(run) and len(stand.gates()) == 1
    finally:
        server.send_signal(signal.SIGKILL)
        server.wait()
    assert not stand.nothing_is_left()  # Nobody has looked yet.
    held = Fleet(fleet.db.dsn, ME, stand.another())
    try:
        held.start()
        soon(lambda: fleet.thread(thread_id).can_start)
        assert stand.nothing_is_left()
    finally:
        held.close()


# What `gone` may touch and what it says when it does not know.


def test_a_container_of_somebody_else_stays(stand: Stand) -> None:
    run, thread = stand.start(*opening(stand), DEAF)
    thread.open()
    try:
        for changed in (ThreadRun(run.thread_id, 2, None, None), ThreadRun(str(uuid4()), 1, None, None)):
            assert stand.launcher.gone(changed)  # There is none of this name.
        other = stand.another()
        other._project_id = str(uuid4())
        assert not other.gone(run)
        assert len(stand.containers()) == 1 and thread.state == "IDLE"
    finally:
        thread.close()
    assert stand.nothing_is_left()


def test_without_an_answer_of_docker_nobody_knows(stand: Stand, monkeypatch: pytest.MonkeyPatch) -> None:
    run, thread = stand.start(*opening(stand), DEAF)
    thread.open()
    with monkeypatch.context() as broken:
        broken.setenv("PANESTRIA_DOCKER_PROGRAM", "1")
        broken.setenv("DOCKER_HOST", "unix:///nowhere.sock")
        assert not stand.launcher.gone(run) and len(stand.gates()) == 1
        with pytest.raises(KernelDenied, match="^agent_docker_unavailable$"):
            stand.launcher.version("codex")
    thread.close()
    assert stand.nothing_is_left()


def test_a_silent_docker_is_not_asked_twice(
    stand: Stand, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker_way: str
) -> None:
    """It takes the connection and says nothing. The overview of the agents asks for the version each time."""
    stand.launcher.version("codex")
    monkeypatch.setattr(agent_container, "_QUICK_SECONDS", 1)
    with socket.socket(socket.AF_UNIX) as silent:
        silent.bind(str(tmp_path / "s"))
        silent.listen(50)
        monkeypatch.setenv("DOCKER_HOST", f"unix://{tmp_path}/s")
        began = time.monotonic()
        with pytest.raises(KernelDenied, match="^agent_docker_unavailable$"):
            stand.launcher.version("codex")
        between = time.monotonic()
        assert not stand.launcher.gone(ThreadRun(str(uuid4()), 1, None, None))
        assert 0.9 < between - began < 1.9 and 0.9 < time.monotonic() - between < 1.9


def test_how_long_docker_may_take_for_each_step(stand: Stand, monkeypatch: pytest.MonkeyPatch) -> None:
    seen, real = dict[str, int](), agent_container.ask_docker

    def ask(docker: Any, args: list[str], *, timeout: float) -> Any:
        seen[args[0]] = math.ceil(timeout)
        return real(docker, args, timeout=timeout)

    monkeypatch.setattr(agent_container, "ask_docker", ask)
    _, thread = stand.start(*opening(stand), DEAF)
    thread.open()
    thread.close()
    assert stand.nothing_is_left()
    assert seen == {"image": 3, "create": 30, "inspect": 10, "ps": 3, "rm": 10}


# A container that is not what was asked for never starts.

ADDED = {
    "a mount": (["--mount", "type=bind,src=/etc,dst=/host"], "Mounts"),
    "a volume": (["--volume", "/etc:/host:ro"], "Binds"),
    "a volume without a name": (["--volume", "/more"], "Mounted"),
    "a network": (["--network", "bridge"], "NetworkMode"),
    "the network of the computer": (["--network", "host"], "NetworkMode"),
    "a capability": (["--cap-add", "NET_RAW"], "CapAdd"),
    "all rights": (["--privileged"], "Privileged"),
    "new privileges": (["--security-opt", "no-new-privileges=false"], "SecurityOpt"),
    "no filter": (["--security-opt", "seccomp=unconfined"], "SecurityOpt"),
    "no profile": (["--security-opt", "apparmor=unconfined"], "SecurityOpt"),
    "nothing hidden": (["--security-opt", "systempaths=unconfined"], "MaskedPaths"),
    "a device": (["--device", "/dev/null:/dev/more"], "Devices"),
    "another group": (["--group-add", "0"], "GroupAdd"),
    "root": (["--user", "0:0"], "User"),
    "the processes of the computer": (["--pid", "host"], "PidMode"),
    "the memory of the computer": (["--ipc", "host"], "IpcMode"),
    "the groups of the computer": (["--cgroupns", "host"], "CgroupnsMode"),
    "the names of the computer": (["--uts", "host"], "UTSMode"),
    "more memory": (["--memory", "2g", "--memory-swap", "2g"], "Memory"),
    "swap": (["--memory-swap", "-1"], "MemorySwap"),
    "more processors": (["--cpus", "3"], "NanoCpus"),
    "more processes": (["--pids-limit", "-1"], "PidsLimit"),
    "more files": (["--ulimit", "nofile=9999:9999"], "Ulimits"),
    "a new start": (["--restart", "always"], "RestartPolicy"),
    "a record of its output": (["--log-driver", "json-file"], "LogConfig"),
    "a variable": (["--env", "SECRET=x"], "Env"),
    "a folder in memory": (["--tmpfs", "/more"], "Tmpfs"),
    "a name for an address": (["--add-host", "chatgpt.com:127.0.0.1"], "ExtraHosts"),
    "a label": (["--label", "panestria.run=another"], "Labels"),
    "a health check": (["--health-cmd", "id"], "Healthcheck"),
    "another start": (["--entrypoint", "/bin/sh"], "Entrypoint"),
}


def refused(stand: Stand, monkeypatch: pytest.MonkeyPatch, change: Any) -> str:
    """What the check says about a container that somebody has changed. It never ran, and it is gone."""
    real, said = agent_container._arguments, []
    monkeypatch.setenv("PANESTRIA_DOCKER_PROGRAM", "1")  # Docker's socket refuses most of these by itself.
    monkeypatch.setattr(agent_container, "_arguments", lambda *args: change(real(*args)))
    differences = agent_container._differences

    def look(actual: dict[str, Any], *args: Any) -> list[str]:
        assert actual["State"]["StartedAt"].startswith("0001-01-01")
        said.extend(differences(actual, *args))
        return list(said)

    monkeypatch.setattr(agent_container, "_differences", look)
    monkeypatch.setattr(agent_container, "client", lambda _identity: pytest.fail("it would have started"))
    with pytest.raises(KernelDenied, match="^agent_container_refused$"):
        stand.start(["exit", 0])
    assert stand.nothing_is_left()
    return " ".join(said)


@pytest.mark.parametrize("added", ADDED)
def test_a_container_with_something_more_never_starts(
    stand: Stand, monkeypatch: pytest.MonkeyPatch, added: str
) -> None:
    more, setting = ADDED[added]
    said = refused(stand, monkeypatch, lambda args: ["create", *_without(args[1:], more), *more, *_image(args)])
    assert setting in said.split(), said


def _image(args: list[str]) -> list[str]:
    return args[args.index(agent_container.DEFAULT_IMAGE) :]


def _without(args: list[str], more: list[str]) -> list[str]:
    """The options, without a `--network` or `--security-opt` that Docker takes only once or that would contradict."""
    options = args[: args.index(agent_container.DEFAULT_IMAGE)]
    once = {"--network", "--security-opt"} if more[1:] and "privileges=" in more[1] else {"--network"} & set(more)
    if more[:1] == ["--ulimit"]:
        once = {"--ulimit"}
    kept: list[str] = []
    for option in options:
        if kept and kept[-1] in once and not option.startswith("--"):
            kept.pop()
        elif option in once or not (kept and kept[-1] in once):
            kept.append(option)
    return kept


MISSING = {
    "--read-only": "ReadonlyRootfs",
    "--init": "Init",
    "--cap-drop": "CapDrop",
    "--security-opt": "SecurityOpt",
    "--network": "NetworkMode",
    "--user": "User",
    "--pids-limit": "PidsLimit",
    "--memory": "Memory",
    "--memory-swap": "MemorySwap",
    "--cpus": "NanoCpus",
    "--log-driver": "LogConfig",
    "--interactive": "OpenStdin",
    "--name": "Name",
}


@pytest.mark.parametrize("missing", MISSING)
def test_a_container_without_one_of_its_limits_never_starts(
    stand: Stand, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    def change(args: list[str]) -> list[str]:
        at = args.index(missing)
        return args[:at] + args[at + (1 if args[at + 1].startswith("--") else 2) :]

    if missing == "--memory":  # Docker wants both or none.
        both = change
        change = lambda args: _drop(both(args), "--memory-swap")  # noqa: E731
    assert MISSING[missing] in refused(stand, monkeypatch, change).split()


def _drop(args: list[str], option: str) -> list[str]:
    at = args.index(option)
    return args[:at] + args[at + 2 :]


def test_another_image_and_a_writable_program_never_start(stand: Stand, monkeypatch: pytest.MonkeyPatch) -> None:
    def another(args: list[str]) -> list[str]:
        at = args.index(agent_container.DEFAULT_IMAGE)
        return [*args[:at], POSTGRES_IMAGE, *args[at + 1 :]]

    assert {"Image"} <= set(refused(stand, monkeypatch, another).split())
    monkeypatch.undo()
    writable = refused(stand, monkeypatch, lambda args: [arg.removesuffix(",readonly") for arg in args])
    assert {"Mounts", "Mounted"} <= set(writable.split())


# Between the check and the start.


@pytest.mark.parametrize("by", ["a link", "another folder"])
def test_a_project_that_is_replaced_after_the_check_is_not_shown(
    stand: Stand, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, by: str
) -> None:
    private, real = tmp_path / "private", agent_container.client
    private.mkdir()
    steps = [*opening(stand), ["run", "touch was-here"]]
    (private / "steps.json").write_text(json.dumps(steps))  # So that a program that starts there would do it.

    def client(identity: str) -> Any:
        stand.project.rename(tmp_path / "before")
        if by == "a link":
            stand.project.symlink_to(private)
        else:
            private.rename(stand.project)
        return real(identity)

    monkeypatch.setattr(agent_container, "client", client)
    _, thread = stand.start(*steps)
    soon(lambda: thread.stop_reason)
    soon(stand.nothing_is_left)
    for folder in (stand.project, tmp_path / "before"):
        assert [path.name for path in folder.iterdir()] == ["steps.json"]
    assert caplog.text.count("90 (a mount was replaced after the check)") == 1


def test_without_the_relay_the_program_does_not_start(
    stand: Stand, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(native_proxy_relay, "THREAD", "unknown")  # So the relay ends at once.
    _, thread = stand.start(["run", "touch was-here"])
    soon(lambda: thread.stop_reason)
    soon(stand.nothing_is_left)
    assert [path.name for path in stand.project.iterdir()] == ["steps.json"]
    assert thread.stop_reason == "process_ended" and caplog.text.count("91 (the relay did not start)") == 1


def test_a_container_that_docker_cannot_start(
    stand: Stand, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    real = agent_container.client

    def client(identity: str) -> Any:
        next((stand.root / "programs").iterdir()).unlink()
        return real(identity)

    monkeypatch.setattr(agent_container, "client", client)
    _, thread = stand.start(["exit", 0])
    soon(lambda: thread.stop_reason)
    soon(stand.nothing_is_left)
    assert thread.stop_reason == "process_ended" and caplog.text.count("was never started") == 1


def test_two_runs_at_once_have_a_gate_and_a_container_each(stand: Stand) -> None:
    started = [stand.start(*opening(stand), DEAF) for _ in range(2)]
    try:
        assert [thread.open() for _, thread in started] == [ID, ID]
        assert len(stand.gates()) == len(stand.containers()) == 2
        assert all(gate.server.limits is THREAD for gate in stand.launcher._gates.values())
        started[0][1].close()
        assert len(stand.gates()) == len(stand.containers()) == 1 and started[1][1].state == "IDLE"
    finally:
        for _, thread in started:
            thread.close()
    assert stand.nothing_is_left()


def test_the_image_must_be_here_already(stand: Stand, monkeypatch: pytest.MonkeyPatch, docker_way: str) -> None:
    monkeypatch.setattr(agent_container, "DEFAULT_IMAGE", "python@sha256:" + "0" * 64)
    with pytest.raises(KernelDenied, match="^agent_image_missing$"):
        stand.launcher.version("codex")
