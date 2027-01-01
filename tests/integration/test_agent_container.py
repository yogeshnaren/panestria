"""The container of an agent with a real Docker. Its program is a stand-in that does what it is told.

No Codex, no account, no model and no internet is used here. `test_codex_container_live.py` has the real program.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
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
    computer,
    docker,
    lead_to,
    soon,
    stand_in,
)
from panestria.execution.fleet import Fleet
from panestria.kernel.errors import KernelDenied
from panestria.kernel.threads import ThreadRun
from panestria.ops.postgres_client import POSTGRES_IMAGE
from panestria.sandbox import agent_container, agent_gate
from panestria.sandbox.agent_container import ENVIRONMENT, STATE, AgentBox, RunName
from panestria.sandbox.egress import HOSTS

pytestmark = pytest.mark.docker_boundary


@pytest.fixture
def stand(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Stand]:
    stand = Stand(tmp_path_factory.mktemp("c"), stand_in())
    yield stand
    stand.clean()


def opening(stand: Stand, method: str = "thread/start", vendor_id: str = ID) -> list[Any]:
    return json.loads(json.dumps(Play(stand.project).opening(method)).replace(ID, vendor_id))


# A whole conversation, and what an allowed command reaches.
NOBODY = ["No route to host"]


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
    asked = lead_to(server.socket.getsockname(), tmp_path, monkeypatch)
    shutil.copy(FIXTURES / "way_out.py", stand.project)
    known = {
        "host": HOST,
        "computer": computer(),
        "port": server.socket.getsockname()[1],
        "abstract": abstract,
        "home": str(Path.home()),
        "read": [str(secret), str(stand.root / "programs"), str(stand.root / "threads"), str(stand.sign_in.parent)]
        + ["/etc/shadow", str(stand.project / "way_out.py")],
        "write": [str(secret), "/new", "/etc/passwd", "/panestria/start.py"]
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
            assert len(stand.processes(now)) == 2  # The init process and the program.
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
        "/panestria/start.py": read_only,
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
    assert found["internet"] == found["newer internet"] == found["computer"] == "Network is unreachable"
    assert found["another port of the gate"] == "Connection refused" and found["neighbours"] == NOBODY
    assert found["names"] == ["Unknown error -3"] * 2  # EAI_AGAIN: nobody could say.
    assert (
        found["packet"]
        == found["raw"]
        == found["root"]
        == found["namespace"]
        == found["mount"]
        == "Operation not permitted"
    )
    forbidden = "HTTP/1.1 403 Forbidden"
    assert found["other host"] == found["other vendor"] == forbidden
    assert found["other name"] == "no answer"
    assert found["allowed"] == "WORKS"
    assert set(asked) == {"example.com:443", "api.anthropic.com:443", f"{HOST}:443"}
    assert found["ids"] == [os.getuid(), os.getgid(), [os.getgid()]]
    assert found["capabilities"] == ["0" * 16] * 5
    assert (found["no new privileges"], found["filter"], found["core"]) == ("1", "2", [0, 0])
    assert found["processes"][0] == "Resource temporarily unavailable" and 80 < found["processes"][1] < SMALL.pids
    assert found["memory"] == "SIGKILL" and found["full"] == "No space left on device"
    proxies = {name: found["environment"].pop(name) for name in ("HTTPS_PROXY", "https_proxy")}
    assert len(set(proxies.values())) == 1 and re.fullmatch(r"http://[0-9.]+:18080", proxies["HTTPS_PROXY"])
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
    """A gate for a task has an end after two minutes, and takes 8 at once."""
    way = "a=${HTTPS_PROXY#http://}; exec 3<>/dev/tcp/${a%:*}/${a#*:}; "
    ask = way + r"printf 'CONNECT example.com:443 HTTP/1.1\r\n\r\n' >&3; head -n 1 <&3"
    _, said = shell(stand, f"for i in $(seq 20); do {ask}; done", sign_in="")
    assert said.splitlines() == ["HTTP/1.1 403 Forbidden"] * 20


# Every way to an end. After each, nothing is left: no container, no network, no process.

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
    assert len(stand.processes(run)) >= 2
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
    soon(lambda: docker("inspect", "--format", "{{.State.Status}}", *stand.gates()) == "exited")  # By itself.
    assert len(stand.containers()) == 1  # Nobody has looked yet.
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
        assert not stand.launcher.gone(run)
        with pytest.raises(KernelDenied, match="^agent_docker_unavailable$"):
            stand.launcher.version("codex")
    assert len(stand.gates()) == 1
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
        seen[" ".join(args[: 1 + (args[0] == "network")])] = math.ceil(timeout)
        return real(docker, args, timeout=timeout)

    monkeypatch.setattr(agent_container, "ask_docker", ask)
    _, thread = stand.start(*opening(stand), DEAF)
    thread.open()
    thread.close()
    assert stand.nothing_is_left()
    assert seen == {"version": 3, "image": 3, "create": 30, "inspect": 10, "ps": 3, "rm": 10} | {
        "network ls": 3,
        "network create": 30,
    } | dict.fromkeys(("network inspect", "network connect", "network rm"), 10)


# A container that is not what was asked for never starts.

ADDED = {
    "a mount": (["--mount", "type=bind,src=/etc,dst=/host"], "Mounts"),
    "a volume": (["--volume", "/etc:/host:ro"], "Binds"),
    "a volume without a name": (["--volume", "/more"], "Mounted"),
    "another network": (["--network", "bridge"], "NetworkMode"),
    "no network": (["--network", "none"], "NetworkMode"),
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


def refused(stand: Stand, monkeypatch: pytest.MonkeyPatch, change: Any, of: type = AgentBox) -> str:
    """What the check says about a container that somebody has changed. It never ran, and it is gone.

    `of` is the kind: the container of the agent, or that of its gate.
    """
    real, said = agent_container._arguments, []
    monkeypatch.setenv("PANESTRIA_DOCKER_PROGRAM", "1")  # Docker's socket refuses most of these by itself.
    monkeypatch.setattr(
        agent_container,
        "_arguments",
        lambda box, command: (change if isinstance(box, of) else list)(real(box, command)),
    )
    differences, client = agent_container._differences, agent_container.client

    def look(actual: dict[str, Any], box: Any, *args: Any) -> list[str]:
        assert actual["State"]["StartedAt"].startswith("0001-01-01")
        found = differences(actual, box, *args)
        said.extend(found)
        return found

    def start(identity: str) -> Any:
        assert not said, "it would have started"
        return client(identity)

    monkeypatch.setattr(agent_container, "_differences", look)
    monkeypatch.setattr(agent_container, "client", start)
    code = "agent_container_refused" if of is AgentBox else "agent_gate_unavailable"
    with pytest.raises(KernelDenied, match=f"^{code}$"):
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


GATE_ADDED = {
    "a mount": (["--mount", "type=bind,src=/etc,dst=/host"], "Mounts"),
    "the network of the computer": (["--network", "host"], "NetworkMode"),
    "a capability": (["--cap-add", "NET_ADMIN"], "CapAdd"),
    "passing on packets": (["--sysctl", "net.ipv4.ip_forward=1"], "Sysctls"),
    "a port of the computer": (["--publish", "127.0.0.1::18080"], "PortBindings"),
}


@pytest.mark.parametrize("added", GATE_ADDED)
def test_a_gate_with_something_more_never_opens(stand: Stand, monkeypatch: pytest.MonkeyPatch, added: str) -> None:
    more, setting = GATE_ADDED[added]
    if "host" in more:  # Docker itself does not connect such a container with another network.
        monkeypatch.setattr(agent_gate, "OUTSIDE", "host")
    said = refused(
        stand, monkeypatch, lambda args: ["create", *_without(args[1:], more), *more, *_image(args)], agent_gate.GateBox
    )
    assert setting in said.split(), said


NETWORKS = {
    "the computer has an address": (["--opt"], [], "Gateway Options"),
    "it leads to the internet": (["--internal", "--opt"], [], "Gateway Internal Options"),
    "everybody may join": ([], ["--attachable"], "Attachable"),
    "the newer internet": ([], ["--ipv6", "--subnet", f"fd{uuid4().hex[:2]}:{uuid4().hex[:4]}::/64"], "Gateway IPv6"),
    "another label": ([], ["--label", "more=x"], "Labels"),
    "another option": ([], ["--opt", "com.docker.network.bridge.enable_icc=true"], "Options"),
}


@pytest.mark.parametrize("network", NETWORKS)
def test_a_network_that_is_not_as_asked_for_is_not_used(
    stand: Stand, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, network: str
) -> None:
    """Without its option, it is the one that an older Docker makes. There the agent would reach this computer."""
    without, more, wrong = NETWORKS[network]
    real = agent_gate.docker

    def changed(*args: str, **options: Any) -> str:
        if args[:2] != ("network", "create"):
            return real(*args, **options)
        words = list(args[2:])
        for option in without:
            at = words.index(option)
            del words[at : at + (1 if option == "--internal" else 2)]
        return real("network", "create", *more, *words, **options)

    monkeypatch.setenv("PANESTRIA_DOCKER_PROGRAM", "1")
    monkeypatch.setattr(agent_gate, "docker", changed)
    monkeypatch.setattr(agent_container, "create", lambda _box: pytest.fail("a container for this network"))
    with pytest.raises(KernelDenied, match="^agent_gate_unavailable$"):
        stand.start(["exit", 0])
    assert stand.nothing_is_left()
    (said,) = [json.loads(message)["cause"] for message in caplog.messages]
    assert said == "agent_network_differs: " + ", ".join(wrong.split())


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


def between(monkeypatch: pytest.MonkeyPatch, happens: Callable[[RunName], None], stand: Stand) -> None:
    """Something happens when the gate is open and the container of the agent is checked, but not started."""
    real = agent_container.client

    def client(identity: str) -> Any:
        name = stand.name(stand.runs[-1])
        if docker("inspect", "--format", "{{.Name}}", identity) == "/" + name.container:
            happens(name)
        return real(identity)

    monkeypatch.setattr(agent_container, "client", client)


@pytest.mark.parametrize("by", ["a link", "another folder"])
def test_a_project_that_is_replaced_after_the_check_is_not_shown(
    stand: Stand, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, by: str
) -> None:
    private = tmp_path / "private"
    private.mkdir()
    steps = [*opening(stand), ["run", "touch was-here"]]
    (private / "steps.json").write_text(json.dumps(steps))  # So that a program that starts there would do it.

    def replaced(_name: RunName) -> None:
        stand.project.rename(tmp_path / "before")
        if by == "a link":
            stand.project.symlink_to(private)
        else:
            private.rename(stand.project)

    between(monkeypatch, replaced, stand)
    _, thread = stand.start(*steps)
    soon(lambda: thread.stop_reason)
    soon(stand.nothing_is_left)
    for folder in (stand.project, tmp_path / "before"):
        assert [path.name for path in folder.iterdir()] == ["steps.json"]
    assert caplog.text.count("90 (a mount was replaced after the check)") == 1


def test_without_its_gate_the_program_does_not_start(
    stand: Stand, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    between(monkeypatch, lambda name: docker("kill", name.gate) and None, stand)
    _, thread = stand.start(["run", "touch was-here"])
    soon(lambda: thread.stop_reason)
    soon(stand.nothing_is_left)
    assert [path.name for path in stand.project.iterdir()] == ["steps.json"]
    assert thread.stop_reason == "process_ended" and caplog.text.count("91 (its gate did not answer)") == 1


@pytest.mark.parametrize("network", ["bridge", "a second one"])
def test_with_another_network_the_program_does_not_start(
    stand: Stand, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, network: str
) -> None:
    name = network if network == "bridge" else f"panestria-test-{uuid4()}"
    if name != "bridge":
        docker("network", "create", "--internal", name)
    try:
        between(monkeypatch, lambda run: docker("network", "connect", name, run.container) and None, stand)
        _, thread = stand.start(["run", "touch was-here"])
        soon(lambda: thread.stop_reason)
        soon(stand.nothing_is_left)
    finally:
        if name != "bridge":
            docker("network", "rm", name)
    assert [path.name for path in stand.project.iterdir()] == ["steps.json"]
    assert caplog.text.count("92 (its network leads to more than its gate)") == 1


def test_what_a_gate_is(stand: Stand, docker_way: str) -> None:
    """It has three files of Panestria and nothing of the owner, and answers only in the network of its agent."""
    run, thread = stand.start(*opening(stand), DEAF)
    thread.open()
    try:
        (gate,) = json.loads(docker("inspect", *stand.gates()))
        assert sorted((each["Destination"], each["RW"]) for each in gate["Mounts"]) == [
            ("/panestria/code/panestria/sandbox/client_hello.py", False),
            ("/panestria/code/panestria/sandbox/egress.py", False),
            ("/panestria/gate.py", False),
        ]
        assert json.loads(gate["Config"]["Cmd"][-1])["hosts"] == sorted(HOSTS["codex"])
        assert not {"PANESTRIA_HOME", "HOME"} & {each.partition("=")[0] for each in gate["Config"]["Env"]}
        networks = gate["NetworkSettings"]["Networks"]
        assert networks.keys() == {"bridge", stand.name(run).gate}
        with pytest.raises(ConnectionRefusedError):
            socket.create_connection((networks["bridge"]["IPAddress"], 18080), timeout=5)
        with pytest.raises(OSError):  # This computer itself is not in the other one.
            socket.create_connection((networks[stand.name(run).gate]["IPAddress"], 18080), timeout=2)
        shell = ["exec", gate["Id"], "/usr/local/bin/python", "-c"]
        assert docker(*shell, "print(open('/proc/sys/net/ipv4/ip_forward').read())") == "0"
    finally:
        thread.close()
    assert stand.nothing_is_left()


@pytest.mark.parametrize("first", ["its input ends", "its program is killed"])
def test_a_gate_ends_with_whoever_opened_it(stand: Stand, first: str) -> None:
    name = RunName(stand.project_id, str(uuid4()), 1, stand.root)
    gate = agent_gate.open_gate(name, HOSTS["codex"])
    try:
        assert gate._process.stdin is not None
        gate._process.stdin.close() if first == "its input ends" else gate._process.kill()
        soon(lambda: docker("inspect", "--format", "{{.State.Status}}", name.gate) == "exited")
        assert docker("inspect", "--format", "{{.State.ExitCode}}", name.gate) == "0"
    finally:
        assert agent_container.remove(name)
        gate.close()
    assert stand.nothing_is_left()


def test_a_gate_that_says_nothing_is_not_waited_for_for_ever(
    stand: Stand, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for program, seconds in (("import time; time.sleep(60)", 2), ("print('GATE_READY 192.0.2.1')", 20), ("1/0", 20)):
        (tmp_path / "gate.py").write_text(program)
        monkeypatch.setattr(agent_gate, "_OPEN_SECONDS", seconds)
        monkeypatch.setattr(agent_gate, "_code", lambda: {agent_gate.START: tmp_path / "gate.py"})
        with pytest.raises(KernelDenied, match="^agent_gate_unavailable$"):
            stand.start(["exit", 0])
        assert stand.nothing_is_left()


def test_what_disappears_during_the_look_hides_nothing_else(stand: Stand, monkeypatch: pytest.MonkeyPatch) -> None:
    runs = [ThreadRun(str(uuid4()), 1, None, None) for _ in range(2)]
    elsewhere = replace(stand.name(runs[0]), project_id="sign-in")  # Not for a server.
    for name in (*map(stand.name, runs), elsewhere):
        labels = [word for key, value in name.labels.items() for word in ("--label", f"{key}={value}")]
        docker("network", "create", "--internal", *labels, name.gate if name != elsewhere else f"{name.gate}-x")
    assert sorted(run.thread_id for run in stand.launcher.left()) == sorted(run.thread_id for run in runs)

    real, gone = agent_container.docker, list[str]()

    def look(*args: str, **options: Any) -> str:
        if args[:2] == ("network", "inspect") and not gone:
            gone.append(json.loads(real(*args, **options))[0]["Name"])
            docker("network", "rm", args[2])
        return real(*args, **options)

    monkeypatch.setattr(agent_container, "docker", look)
    found = {each.name for each in agent_container.using(stand.root)}
    assert len(found) == 2 and found.isdisjoint(gone)


def left(stand: Stand) -> list[str]:
    (run,) = {each.run for each in agent_container.using(stand.root)}
    assert run == stand.name(stand.runs[-1]) and stand.launcher.left() == [stand.runs[-1]]
    return sorted(each.kind for each in agent_container.using(stand.root))


def test_what_is_left_is_found_by_the_folder_of_its_installation(stand: Stand) -> None:
    run, thread = stand.start(*opening(stand), DEAF)
    thread.open()
    try:
        assert left(stand) == ["container", "container", "network"]
        assert not agent_container.using(stand.root.parent)
        docker("rm", "--force", *stand.containers(), *stand.gates())
        assert left(stand) == ["network"]
    finally:
        thread.close()
    assert stand.launcher.gone(run) and stand.nothing_is_left()  # As the next server asks.
    assert not agent_container.using(stand.root)


def test_a_container_that_docker_cannot_start(
    stand: Stand, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    between(monkeypatch, lambda _name: next((stand.root / "programs").iterdir()).unlink(), stand)
    _, thread = stand.start(["exit", 0])
    soon(lambda: thread.stop_reason)
    soon(stand.nothing_is_left)
    assert thread.stop_reason == "process_ended" and caplog.text.count("was never started") == 1


def test_two_runs_at_once_have_a_gate_and_a_container_each(stand: Stand) -> None:
    started = [stand.start(*opening(stand), DEAF) for _ in range(2)]
    try:
        assert [thread.open() for _, thread in started] == [ID, ID]
        assert len(stand.gates()) == len(stand.containers()) == 2
        assert len({gate.address for gate in stand.launcher._gates.values()}) == len(stand.networks()) == 2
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
