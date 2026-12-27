"""The container around one run of an agent's program.

The agent can run any command that the owner allows, and nobody can foresee what a command does. So this container is
the boundary, not the program in it. It is made for one run, checked as a whole before it starts, and then removed.

An own network does not exist in it. The one way out is the socket of the gate (`egress.py`), and the relay in the
container only makes a proxy of it, because the programs of the vendors know proxies and no such sockets.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

from panestria import failure_log
from panestria.sandbox import agent_start, native_proxy_relay
from panestria.sandbox.docker_socket import docker_socket
from panestria.sandbox.profiles import DEFAULT_IMAGE, SandboxRejected
from panestria.sandbox.runner import ask_docker

INSIDE = "/panestria"  # Everything that is not the project.
PROGRAMS, STATE, HOME = f"{INSIDE}/bin", f"{INSIDE}/state", f"{INSIDE}/home"
_RELAY, _START, _PYTHON = f"{INSIDE}/relay.py", f"{INSIDE}/start.py", "/usr/local/bin/python"
_GATE = str(native_proxy_relay.ENDPOINT.parent)
_PROXY = "http://{}:{}".format(*native_proxy_relay.LISTEN)
# All that every program finds in its environment.
ENVIRONMENT: Mapping[str, str] = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "LANG": "C.UTF-8",
    "HOME": HOME,
    "TMPDIR": "/tmp",
    "HTTPS_PROXY": _PROXY,
    "https_proxy": _PROXY,
    "NO_PROXY": "localhost,127.0.0.1",
}
# A project there would hide what the container needs, or show what belongs to the computer.
TAKEN = tuple(map(Path, (INSIDE, _GATE, "/proc", "/sys", "/dev", "/run", "/usr", "/etc")))
# What Docker hides from every container, unless somebody asks it not to.
_HIDDEN = {"/proc/kcore", "/proc/keys", "/proc/timer_list", "/sys/firmware"}
_FIXED = {"/proc/bus", "/proc/fs", "/proc/irq", "/proc/sys", "/proc/sysrq-trigger"}
_DOCKER_SECONDS = 10  # For one step.
_QUICK_SECONDS = 3  # For a question that is asked often. Docker needs some milliseconds.
_CREATE_SECONDS = 30  # A container that comes after that is never started, but nobody removes it.
_AS_TOLD = (0, 128 + signal.SIGTERM)  # How a program ends that was told to.
_WHY = {
    agent_start.MOUNT_CHANGED: " (a mount was replaced after the check)",
    agent_start.RELAY_UNAVAILABLE: " (the relay did not start)",
}
# What the `docker` program needs to find the same Docker as Panestria does.
_DOCKER_SETTINGS = """PATH HOME XDG_RUNTIME_DIR DOCKER_HOST DOCKER_CONFIG DOCKER_CONTEXT DOCKER_TLS DOCKER_TLS_VERIFY
DOCKER_CERT_PATH""".split()


@dataclass(frozen=True)
class AgentLimits:
    memory_bytes: int = 4 * 1024**3  # The program takes some hundred megabytes, a compiler or a test suite far more.
    cpu_nanos: int = 2 * 10**9  # Two processor threads: a build goes on, and the owner can still work.
    pids: int = 512  # Threads count too, and a program or a build can have a hundred.
    tmp_bytes: int = 256 * 1024**2  # For /tmp, and as much for the home folder and for `STATE`. It counts as memory.
    files: int = 4096


LIMITS = AgentLimits()


@dataclass(frozen=True)
class RunName:
    """Which run a container belongs to. Any server of the same project finds it again with this."""

    project_id: str
    thread_id: str
    number: int

    @property
    def container(self) -> str:
        return f"panestria-agent-{UUID(self.thread_id).hex}-{self.number}"

    @property
    def run(self) -> str:
        return f"{UUID(self.thread_id)}.{self.number}"

    @property
    def labels(self) -> dict[str, str]:
        return {"panestria.purpose": "agent", "panestria.project": self.project_id, "panestria.run": self.run}


@dataclass(frozen=True)
class AgentBox:
    """What one run gets. Nothing else gets in."""

    name: RunName
    argv: tuple[str, ...]
    env: Mapping[str, str]  # Besides `ENVIRONMENT`.
    programs: Mapping[str, Path]  # The files of the vendor, by the names that they have in `PROGRAMS`.
    kept: Mapping[str, Path]  # What lasts of `STATE`, by its name there. All the rest is new in every run.
    project: Path  # The same path inside, because the program names files by it.
    gate: Path  # The folder with the socket.
    hosts: frozenset[str]  # What the gate lets through. It only stands on the container, for whoever looks at it.
    limits: AgentLimits = LIMITS

    @property
    def mounts(self) -> tuple[tuple[Path, str, bool], ...]:
        """From where, to where, and whether it can be written."""
        relay, start = (Path(str(module.__file__)).resolve() for module in (native_proxy_relay, agent_start))
        return (
            *((path, f"{PROGRAMS}/{name}", False) for name, path in self.programs.items()),
            (relay, _RELAY, False),
            (start, _START, False),
            (self.gate, _GATE, False),
            *((path, f"{STATE}/{name}", True) for name, path in self.kept.items()),
            (self.project, str(self.project), True),
        )

    @property
    def labels(self) -> dict[str, str]:
        return self.name.labels | {"panestria.hosts": ",".join(sorted(self.hosts))}


def image_is_here() -> bool:
    """`SandboxRejected` if Docker does not answer."""
    try:
        _image()
        return True
    except SandboxRejected as error:
        if str(error) == "container_runtime_unavailable":
            raise
        _listed("id=none")  # Is it the image, or Docker?
        return False


def create(box: AgentBox) -> str:
    """Create the container and compare it with what was asked for. Nothing runs yet. Returns its id.

    A wrong one is removed by its id, because its name and labels can be wrong too. Without an id, `remove` finds it.
    """
    image, command, identity = _image(), _command(box), ""
    try:
        identity = _docker(*_arguments(box, command), timeout=_CREATE_SECONDS).strip()
        if wrong := _differences(_inspect(identity), box, command, image):
            raise SandboxRejected("agent_container_differs: " + ", ".join(wrong))
        return identity
    except BaseException:
        if identity:
            with contextlib.suppress(SandboxRejected):
                _docker("rm", "--force", "--volumes", identity)
        raise


def client(identity: str) -> tuple[tuple[str, ...], dict[str, str]]:
    """The command that starts the container and connects this computer to its input and output, and its environment."""
    docker = shutil.which("docker")
    if docker is None or not os.path.isabs(docker):  # It is started in the folder of the project.
        raise SandboxRejected("container_runtime_unavailable")
    env = {name: os.environ[name] for name in _DOCKER_SETTINGS if name in os.environ}
    return (docker, "start", "--attach", "--interactive", identity), env


def remove(name: RunName) -> bool:
    """End and remove the container of this run, and no other one. True only when Docker says that there is none."""
    try:
        for identity in _found(name):
            actual = _inspect(identity)
            labels = actual["Config"]["Labels"]
            if actual["Name"] != "/" + name.container or any(labels.get(k) != v for k, v in name.labels.items()):
                return False
            _docker("rm", "--force", "--volumes", identity)
            if fault := _fault(actual["State"]):  # Said once: a removal that failed is tried again and again.
                failure_log.say("agent_container_ended", run=name.run, cause=fault)
        return not _found(name)
    except SandboxRejected:
        return False


def using(folder: Path) -> dict[str, str]:
    """The containers of agents and sign-ins that have something of this folder, by their ids.

    It has to be the one for the agents of an installation. All of them also have two files of Panestria's own program,
    and several installations can use the same one.
    """
    found = {}
    for identity in _listed("label=panestria.purpose=agent"):
        actual = _inspect(identity)
        if any(Path(mount.get("Source", "")).is_relative_to(folder) for mount in actual["Mounts"]):
            found[identity] = str(actual["Name"]).removeprefix("/")
    return found


def end(identity: str) -> None:
    _docker("rm", "--force", "--volumes", identity)


def _fault(state: dict[str, Any]) -> str:
    """What went wrong with a container that is removed now. Nobody can ask for it later."""
    code = state["ExitCode"]
    if state["Status"] == "created":
        return "it was never started"
    if code in _AS_TOLD or state["Status"] == "removing":  # Then the code comes from the removal.
        return ""
    return f"exit code {code}{_WHY.get(code, '')}"


def _docker(*args: str, timeout: float = _DOCKER_SECONDS) -> str:
    until = time.monotonic() + timeout
    docker = docker_socket(_QUICK_SECONDS)
    if docker is None:
        timeout = until - time.monotonic()
        if timeout <= 0:  # Docker was silent. Its program would ask it once more.
            raise SandboxRejected("container_runtime_unavailable")
    return ask_docker(docker, list(args), timeout=timeout).stdout  # A slow Docker that answers has all of it.


def _listed(wanted: str) -> list[str]:
    return _docker("ps", "--all", "--quiet", "--no-trunc", "--filter", wanted, timeout=_QUICK_SECONDS).split()


def _found(name: RunName) -> list[str]:
    return _listed(f"label=panestria.run={name.run}")


def _inspect(identity: str) -> dict[str, Any]:
    return dict(json.loads(_docker("inspect", identity))[0])


def _image() -> dict[str, Any]:
    return dict(json.loads(_docker("image", "inspect", DEFAULT_IMAGE, timeout=_QUICK_SECONDS))[0])


def _command(box: AgentBox) -> list[str]:
    socket = (box.gate / native_proxy_relay.ENDPOINT.name).stat()
    plan = {
        "mounted": [[target, *_identity(source)] for source, target, _ in box.mounts],
        "relay": [_RELAY, str(socket.st_dev), str(socket.st_ino), native_proxy_relay.THREAD],
        "folder": str(box.project),
        "argv": box.argv,
        "env": {**ENVIRONMENT, **box.env},
    }
    return ["-I", _START, json.dumps(plan)]


def _identity(path: Path) -> tuple[int, int]:
    """The device and the number of what is there now. Refused if a link leads to it."""
    try:
        descriptor = os.open(path, os.O_PATH)
    except OSError:
        raise SandboxRejected("agent_mount_unavailable") from None
    try:
        info = os.fstat(descriptor)
        if os.readlink(f"/proc/self/fd/{descriptor}") != str(path):
            raise SandboxRejected("agent_mount_has_a_link")
        return info.st_dev, info.st_ino
    finally:
        os.close(descriptor)


def _user() -> str:
    if os.getuid() == 0 or os.getgid() == 0:
        raise SandboxRejected("root_user_denied")
    return f"{os.getuid()}:{os.getgid()}"


def _folders(limits: AgentLimits) -> dict[str, str]:
    """Those that exist in memory only."""
    size, (uid, gid) = f"rw,nosuid,nodev,size={limits.tmp_bytes}", _user().split(":")
    private = f"{size},mode=0700,uid={uid},gid={gid}"
    return {"/tmp": f"{size},mode=1777", HOME: private, STATE: private}


def _arguments(box: AgentBox, command: list[str]) -> list[str]:
    limits = box.limits
    args = ["create", "--name", box.name.container, "--pull", "never", "--network", "none", "--user", _user()]
    args += ["--read-only", "--log-driver", "none", "--cap-drop", "ALL", "--security-opt", "no-new-privileges=true"]
    args += ["--memory", str(limits.memory_bytes), "--memory-swap", str(limits.memory_bytes)]
    args += ["--cpus", str(limits.cpu_nanos / 10**9), "--pids-limit", str(limits.pids)]
    args += ["--ulimit", "core=0:0", "--ulimit", f"nofile={limits.files}:{limits.files}", "--init"]
    args += ["--interactive", "--attach", "stdin", "--attach", "stdout", "--attach", "stderr"]
    args += ["--workdir", "/", "--entrypoint", _PYTHON]
    for key, value in box.labels.items():
        args += ["--label", f"{key}={value}"]
    for folder, options in _folders(limits).items():
        args += ["--tmpfs", f"{folder}:{options}"]
    for source, target, writable in box.mounts:
        if "," in str(source):
            raise SandboxRejected("agent_mount_has_a_comma")  # Docker would read an option after it.
        args += ["--mount", f"type=bind,src={source},dst={target}" + ("" if writable else ",readonly")]
    return [*args, DEFAULT_IMAGE, *command]


def _differences(actual: dict[str, Any], box: AgentBox, command: list[str], image: dict[str, Any]) -> list[str]:
    """Where the container is not what was asked for. A setting that this list does not know has to be empty."""
    limits, given = box.limits, image["Config"]
    mounts = [
        {"Type": "bind", "Source": str(source), "Target": target} | ({} if writable else {"ReadOnly": True})
        for source, target, writable in box.mounts
    ]
    host = {
        "NetworkMode": "none",
        "ReadonlyRootfs": True,
        "Init": True,
        "LogConfig": {"Type": "none", "Config": {}},
        "RestartPolicy": {"Name": "no", "MaximumRetryCount": 0},
        "CapDrop": ["ALL"],
        "SecurityOpt": ["no-new-privileges=true"],
        "Memory": limits.memory_bytes,
        "MemorySwap": limits.memory_bytes,
        "NanoCpus": limits.cpu_nanos,
        "PidsLimit": limits.pids,
        "Ulimits": [
            {"Name": "core", "Hard": 0, "Soft": 0},
            {"Name": "nofile", "Hard": limits.files, "Soft": limits.files},
        ],
        "Tmpfs": _folders(limits),
        "Mounts": mounts,
        # What Docker sets by itself.
        "IpcMode": "private",
        "CgroupnsMode": "private",
        "ShmSize": 64 * 1024**2,
        "Runtime": "runc",
    }
    config = {
        "Hostname": actual["Id"][:12],
        "User": _user(),
        "AttachStdin": True,
        "AttachStdout": True,
        "AttachStderr": True,
        "OpenStdin": True,
        "StdinOnce": True,
        "Env": given["Env"],
        "Cmd": command,
        "Image": DEFAULT_IMAGE,
        "WorkingDir": "/",
        "Entrypoint": [_PYTHON],
        "Labels": (given.get("Labels") or {}) | box.labels,
    }
    found = dict(actual["HostConfig"])
    hidden, fixed = (set(found.pop(key, None) or ()) for key in ("MaskedPaths", "ReadonlyPaths"))
    seen = sorted((each["Type"], each["Source"], each["Destination"], each["RW"]) for each in actual["Mounts"])
    checks = {
        "Name": actual["Name"] == "/" + box.name.container,
        "Image": actual["Image"] == image["Id"],
        "Status": actual["State"]["Status"] == "created",
        "Mounted": seen == sorted(("bind", str(source), target, writable) for source, target, writable in box.mounts),
        "Networks": set(actual["NetworkSettings"]["Networks"]) == {"none"},
        "MaskedPaths": hidden >= _HIDDEN and fixed >= _FIXED,
    }
    wrong = [name for name, right in checks.items() if not right]
    for settings, wanted in ((found, host), (actual["Config"], config)):
        for key in settings.keys() | wanted.keys():
            value = settings.get(key)
            if key in wanted and value != wanted[key] or key not in wanted and not _is_empty(value):
                wrong.append(key)
    return sorted(wrong)


def _is_empty(value: object) -> bool:
    """Docker writes "nothing" in many ways: an empty text, a zero, a list of zeros."""
    return all(map(_is_empty, value)) if isinstance(value, list) else not value
