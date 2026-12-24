"""Docker's own interface on its local socket. It saves starting the ``docker`` program for every step.

``DockerSocket.run`` takes the arguments of the program, so the runner describes each step once for both ways. It knows
only the steps that the runner needs, and refuses any other option.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import re
import socket
import stat
import subprocess
import threading
import time
from collections.abc import Callable
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from panestria.sandbox.native_tool_input import MAX_FRAME_BYTES

VERSION = "1.44"  # Of the interface. Docker 25 has it, the oldest that Panestria supports.
LARGEST_ANSWER = 16 * 1024 * 1024
_PROGRAM = "PANESTRIA_DOCKER_PROGRAM"
_SOCKET = "/var/run/docker.sock"


class DockerAnswerInvalid(OSError):
    """Docker's socket did not answer as agreed."""


def docker_socket() -> DockerSocket | None:
    """The socket that the ``docker`` program would use. None if the program has to be used.

    That is so if the owner asks for it (``PANESTRIA_DOCKER_PROGRAM=1``), for another computer's Docker, a chosen
    Docker context, or a version of Docker that does not know this interface.
    """
    if os.environ.get(_PROGRAM, "0") != "0" or os.environ.get("DOCKER_CONTEXT"):
        return None
    host = os.environ.get("DOCKER_HOST") or "unix://" + _SOCKET
    settings = Path(os.environ.get("DOCKER_CONFIG") or Path.home() / ".docker") / "config.json"
    try:
        chosen = json.loads(settings.read_bytes()).get("currentContext") if settings.exists() else None
        path = Path(host.removeprefix("unix://"))
        info = path.stat()
        if (
            not host.startswith("unix:///")
            or (chosen not in (None, "", "default") and not os.environ.get("DOCKER_HOST"))
            or not stat.S_ISSOCK(info.st_mode)
            or not _understands(path, info.st_ino, info.st_ctime_ns)
        ):
            return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException):
        return None
    return DockerSocket(path)


@lru_cache(maxsize=4)
def _understands(path: Path, _inode: int, _changed: int) -> bool:
    status, answer = DockerSocket(path).exchange("GET", "/version", timeout=5, versioned=False)
    offered = json.loads(answer)
    oldest, newest = (_numbers(offered[key]) for key in ("MinAPIVersion", "ApiVersion"))
    return status == 200 and oldest <= _numbers(VERSION) <= newest


def _numbers(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


class _Connection(http.client.HTTPConnection):
    def __init__(self, path: Path, timeout: float) -> None:
        super().__init__("docker", timeout=timeout)
        self._path = path

    def connect(self) -> None:
        self.sock = _connected(self._path, self.timeout or 30)


def _connected(path: Path, timeout: float) -> socket.socket:
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        connection.settimeout(timeout)
        connection.connect(str(path))
    except BaseException:
        connection.close()
        raise
    return connection


class DockerSocket:
    def __init__(self, path: Path) -> None:
        self.path = path

    def exchange(
        self, method: str, target: str, body: object = None, *, timeout: float, versioned: bool = True
    ) -> tuple[int, bytes]:
        """One request and its whole answer, in ``timeout`` seconds."""
        deadline = time.monotonic() + timeout
        connection = _Connection(self.path, timeout)
        try:
            content = None if body is None else json.dumps(body).encode()
            headers = {} if content is None else {"Content-Type": "application/json"}
            connection.request(method, f"/v{VERSION}{target}" if versioned else target, body=content, headers=headers)
            answer = bytearray()
            response = connection.getresponse()
            while part := response.read1(65_536):
                answer += part
                if len(answer) > LARGEST_ANSWER or time.monotonic() > deadline:
                    raise DockerAnswerInvalid("docker_answer_limit")
            if response.length:
                raise DockerAnswerInvalid("docker_answer_incomplete")
            return response.status, bytes(answer)
        finally:
            connection.close()

    def run(self, args: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
        """Do what ``docker`` does with these arguments. Prints the same, and nothing about a failure."""
        method, target, body = _request(args)
        status, answer = self.exchange(method, target, body, timeout=timeout)
        # "docker rm --force" is content with a container that is gone. The runner looks for itself afterwards.
        if status >= 300 and not (args[0] == "rm" and status == 404):
            return subprocess.CompletedProcess(args, 1, "", "")
        return subprocess.CompletedProcess(args, 0, _printed(args[0], answer), "")


def _request(args: list[str]) -> tuple[str, str, object]:
    match args:
        case ["image", "inspect", reference]:
            return "GET", f"/images/{quote(reference, safe='/:@')}/json", None
        case ["inspect", identity]:
            return "GET", f"/containers/{quote(identity, safe='')}/json", None
        case ["kill", identity]:
            return "POST", f"/containers/{quote(identity, safe='')}/kill?signal=KILL", None
        case ["rm", "--force", "--volumes", identity]:
            return "DELETE", f"/containers/{quote(identity, safe='')}?force=1&v=1", None
        case ["ps", "--all", "--quiet", "--no-trunc", "--filter", wanted]:
            name, _, value = wanted.partition("=")
            return "GET", "/containers/json?" + urlencode({"all": 1, "filters": json.dumps({name: [value]})}), None
        case ["create", *options]:
            name, body = container(options)
            return "POST", "/containers/create?" + urlencode({"name": name}), body
    raise DockerAnswerInvalid("docker_step_unknown")


def _printed(step: str, answer: bytes) -> str:
    if step in {"image", "inspect"}:
        return f"[{answer.decode()}]"
    if step == "create":
        return str(json.loads(answer)["Id"]) + "\n"
    if step == "ps":
        return "".join(str(each["Id"]) + "\n" for each in json.loads(answer))
    return ""


def container(arguments: list[str]) -> tuple[str, dict[str, Any]]:
    """What ``docker create`` sends for these arguments: the container's name, and its description."""
    given: dict[str, list[str]] = {}
    rest = iter(arguments)
    image = ""
    for argument in rest:
        if not argument.startswith("--"):
            image = argument
            break
        given.setdefault(argument, []).append("" if argument in _SWITCHES else next(rest))
    if not image or set(given) - _SWITCHES - _LISTS - _ONCE or any(len(given.get(key, [])) > 1 for key in _ONCE):
        raise DockerAnswerInvalid("docker_option_unknown")
    if given["--pull"] != ["never"]:
        raise DockerAnswerInvalid("docker_option_unknown")

    def one(option: str) -> str:
        return given[option][0]

    attached = set(given.get("--attach", ["stdout", "stderr"]))
    mounts = []
    for mount in given.get("--mount", []):
        fields = dict(part.partition("=")[::2] for part in mount.split(","))
        if set(fields) - {"type", "src", "dst", "readonly"} or fields["type"] != "bind":
            raise DockerAnswerInvalid("docker_option_unknown")
        readonly = {"ReadOnly": True} if "readonly" in fields else {}
        mounts.append({"Type": "bind", "Source": fields["src"], "Target": fields["dst"], **readonly})
    limits = []
    for limit in given.get("--ulimit", []):
        found = re.fullmatch(r"([a-z]+)=(\d+):(\d+)", limit)
        if found is None:
            raise DockerAnswerInvalid("docker_option_unknown")
        limits.append({"Name": found[1], "Soft": int(found[2]), "Hard": int(found[3])})
    return one("--name"), {
        "Image": image,
        "Cmd": list(rest),
        "Entrypoint": [one("--entrypoint")],
        "User": one("--user"),
        "WorkingDir": one("--workdir"),
        "Env": given.get("--env", []),
        "Labels": dict(label.partition("=")[::2] for label in given.get("--label", [])),
        "Tty": "--tty" in given,
        "OpenStdin": "--interactive" in given,
        "StdinOnce": "--interactive" in given and "stdin" in attached,
        "AttachStdin": "stdin" in attached,
        "AttachStdout": "stdout" in attached,
        "AttachStderr": "stderr" in attached,
        "HostConfig": {
            "NetworkMode": one("--network"),
            "ReadonlyRootfs": "--read-only" in given,
            "Init": "--init" in given,
            "LogConfig": {"Type": one("--log-driver"), "Config": {}},
            "CapDrop": given.get("--cap-drop", []),
            "SecurityOpt": given.get("--security-opt", []),
            "Memory": int(one("--memory")),
            "MemorySwap": int(one("--memory-swap")),
            "NanoCpus": int(Decimal(one("--cpus")) * 10**9),
            "PidsLimit": int(one("--pids-limit")),
            "Ulimits": limits,
            "Tmpfs": dict(each.partition(":")[::2] for each in given.get("--tmpfs", [])),
            "Mounts": mounts,
            "RestartPolicy": {"Name": "no", "MaximumRetryCount": 0},
        },
    }


_SWITCHES = {"--read-only", "--init", "--interactive", "--tty"}
_LISTS = {"--label", "--cap-drop", "--security-opt", "--ulimit", "--tmpfs", "--mount", "--env", "--attach"}
_ONCE = {
    *("--name", "--pull", "--network", "--user", "--log-driver", "--memory", "--memory-swap", "--cpus"),
    *("--pids-limit", "--workdir", "--entrypoint"),
}


def discard(read: Callable[[], bytes]) -> threading.Thread | None:
    """Read the rest of a worker's output and throw it away. Docker cannot stop a worker while nobody takes it."""

    def read_all() -> None:
        with contextlib.suppress(OSError):
            while read():
                pass

    thread = threading.Thread(target=read_all, name="sandbox-output", daemon=True)
    try:
        thread.start()
    except RuntimeError:
        return None  # The computer has no thread left. Most workers stop without this too.
    return thread


class SocketAttachment:
    """Starts a container, and is connected to its output and, if it gets any, its input."""

    def __init__(self, docker: DockerSocket, container_id: str, *, with_input: bool) -> None:
        self._broken = False
        self._header, self._left = bytearray(), 0  # Of the current piece of output.
        self._draining: threading.Thread | None = None
        self.output = _connected(docker.path, 30)
        self.input: socket.socket | None = None
        try:
            streams = "stream=1&stdout=1&stderr=1" + ("&stdin=1" if with_input else "")
            self.output.sendall(
                f"POST /v{VERSION}/containers/{container_id}/attach?{streams} HTTP/1.1\r\n"
                "Host: docker\r\nConnection: Upgrade\r\nUpgrade: tcp\r\nContent-Length: 0\r\n\r\n".encode()
            )
            head = bytearray()
            while not head.endswith(b"\r\n\r\n"):  # Byte by byte: what follows is already output.
                if len(head) > 8192 or not (byte := self.output.recv(1)):
                    raise DockerAnswerInvalid("docker_attachment_refused")
                head += byte
            if not re.match(rb"HTTP/1\.1 (101|200) ", head):
                raise DockerAnswerInvalid("docker_attachment_refused")
            self.output.setblocking(False)
            if with_input:
                # Room for the largest input, as the program has. A worker that ends without reading it is no failure.
                self.output.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 2 * MAX_FRAME_BYTES)
                self.input = self.output.dup()
            # In the background, because the runner has to notice a cancellation meanwhile.
            self._starting = threading.Thread(
                target=self._start, args=(docker, container_id), name="sandbox-start", daemon=True
            )
            self._starting.start()
        except BaseException:
            self.close_input()
            self.output.close()
            raise

    def _start(self, docker: DockerSocket, container_id: str) -> None:
        try:
            status, _ = docker.exchange("POST", f"/containers/{container_id}/start", timeout=60)
        except (OSError, http.client.HTTPException):
            status = 0
        if status != 204:
            self._broken = True
            self.stop()

    def read(self) -> bytes | None:
        """The next output. Empty if there is none yet, and None at the end."""
        try:
            received = memoryview(self.output.recv(16_384))
        except BlockingIOError:
            return b""
        except OSError:
            self._broken, received = True, memoryview(b"")
        if not received:
            self._broken = self._broken or bool(self._header or self._left)
            return None
        output = bytearray()
        while received:
            if self._left:
                output += received[: self._left]
                received, self._left = received[self._left :], max(0, self._left - len(received))
                continue
            missing = 8 - len(self._header)
            self._header += received[:missing]
            received = received[missing:]
            if len(self._header) == 8:
                if self._header[0] not in (1, 2) or any(self._header[1:4]):  # Standard output or error.
                    self._broken = True
                    return None
                self._left = int.from_bytes(self._header[4:], "big")
                self._header.clear()
        return bytes(output)

    def drain(self) -> None:
        """From now on nobody reads here. See ``discard``."""
        self.output.setblocking(True)
        self._draining = discard(lambda: self.output.recv(65_536))

    def write(self, content: memoryview) -> int:
        assert self.input is not None
        return self.input.send(content)

    def close_input(self) -> None:
        if self.input is not None:
            try:
                self.input.shutdown(socket.SHUT_WR)
            except OSError:
                pass  # Docker has closed the connection.
            self.input.close()
            self.input = None

    def ended(self) -> bool:
        """True if no more can arrive although the worker runs. Its end alone says nothing: it may close its output."""
        return self._broken

    def stop(self) -> None:
        try:
            self.output.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def settled(self) -> bool:
        """Wait for the end of the start. True if the start worked and all output arrived."""
        self._starting.join(timeout=5)
        return not self._starting.is_alive() and not self._broken

    def close(self) -> None:
        self.close_input()
        self.stop()  # It ends the reading in the background, too.
        if self._draining is not None:
            self._draining.join(timeout=5)
        self.output.close()
        self._starting.join(timeout=5)
