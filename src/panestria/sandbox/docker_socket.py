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
from collections.abc import Callable, Iterator
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from panestria.sandbox.native_tool_input import MAX_FRAME_BYTES

VERSION = "1.44"  # Of the interface. Docker 25 has it, the oldest that Panestria supports.
LARGEST_ANSWER = 16 * 1024 * 1024
_ANSWER_SECONDS, _END_SECONDS = 30, 5  # How long Docker may take for each of these.
_PROGRAM = "PANESTRIA_DOCKER_PROGRAM"
_ONLY_THE_PROGRAM = ("DOCKER_CONTEXT", "DOCKER_TLS", "DOCKER_TLS_VERIFY")
_SOCKET = "/var/run/docker.sock"


class DockerAnswerInvalid(OSError):
    """Docker's socket did not answer as agreed."""


def docker_socket(seconds: float = 5) -> DockerSocket | None:
    """The socket that the ``docker`` program would use. None if the program has to be used.

    That is so if the owner asks for it (``PANESTRIA_DOCKER_PROGRAM=1``), for another computer's Docker, a chosen
    Docker context, a connection with TLS, or a version of Docker that does not know this interface. It is also None if
    Docker does not say its version in so many ``seconds``.
    """
    if os.environ.get(_PROGRAM, "0") != "0" or any(os.environ.get(each) for each in _ONLY_THE_PROGRAM):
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
            or not _understands(path, info.st_ino, info.st_ctime_ns, int(time.monotonic() // 60), seconds)
        ):
            return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException):
        return None
    return DockerSocket(path)


@lru_cache(maxsize=4)
def _understands(path: Path, _inode: int, _changed: int, _minute: int, seconds: float) -> bool:
    """Asked again each minute: Docker can be replaced by another version while its socket stays."""
    status, answer = DockerSocket(path).exchange("GET", "/version", timeout=seconds, versioned=False)
    offered = json.loads(answer)
    oldest, newest = (_numbers(offered[key]) for key in ("MinAPIVersion", "ApiVersion"))
    return status == 200 and oldest <= _numbers(VERSION) <= newest


def _numbers(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


class _Connection(socket.socket):
    """A connection whose answer has to be complete at a deadline, however slowly the bytes come."""

    deadline: float | None = None

    def recv_into(self, *args: Any) -> int:
        left = None if self.deadline is None else self.deadline - time.monotonic()
        if left is not None and left <= 0:
            raise TimeoutError("docker_answer_late")
        self.settimeout(left)
        return super().recv_into(*args)


def _connected(path: Path, timeout: float | None) -> _Connection:
    """Without a ``timeout``, only the answer may take any time. Whoever asks has to be able to end that."""
    connection = _Connection(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        connection.settimeout(_ANSWER_SECONDS if timeout is None else timeout)
        connection.connect(str(path))
    except BaseException:
        connection.close()
        raise
    connection.deadline = None if timeout is None else time.monotonic() + timeout
    return connection


def _content(response: http.client.HTTPResponse) -> bytes:
    answer = bytearray()
    while part := response.read1(65_536):
        answer += part
        if len(answer) > LARGEST_ANSWER:
            raise DockerAnswerInvalid("docker_answer_limit")
    if response.length:
        raise DockerAnswerInvalid("docker_answer_incomplete")
    return bytes(answer)


class DockerSocket:
    def __init__(self, path: Path) -> None:
        self.path = path

    @contextlib.contextmanager
    def asked(
        self,
        method: str,
        target: str,
        body: object = None,
        *,
        timeout: float | None,
        versioned: bool = True,
        opened: Callable[[_Connection], None] | None = None,
    ) -> Iterator[tuple[http.client.HTTPResponse, _Connection]]:
        """Send one request. Gives the beginning of the answer, and its connection. ``opened`` gets that before."""
        request = http.client.HTTPConnection("docker")
        request.sock = connection = _connected(self.path, timeout)
        try:
            if opened is not None:
                opened(connection)
            content = None if body is None else json.dumps(body).encode()
            headers = {} if content is None else {"Content-Type": "application/json"}
            request.request(method, f"/v{VERSION}{target}" if versioned else target, body=content, headers=headers)
            with request.getresponse() as response:
                yield response, connection
        finally:
            request.close()
            connection.close()

    def exchange(self, method: str, target: str, body: object = None, **options: Any) -> tuple[int, bytes]:
        """One request and its whole answer, in ``timeout`` seconds."""
        with self.asked(method, target, body, **options) as (response, _):
            return response.status, _content(response)

    def run(self, args: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
        """Do what ``docker`` does with these arguments. Prints the same, and nothing about a failure."""
        try:
            method, target, body = _request(args)
            status, answer = self.exchange(method, target, body, timeout=timeout)
            # With "--force", "rm" is content with what is gone. Whoever asks looks for themselves afterwards.
            if status >= 300 and not (status == 404 and "rm" in args[:2] and "--force" in args):
                return subprocess.CompletedProcess(args, 1, "", "")
            step = " ".join(args[:2]) if args[0] == "network" else args[0]
            return subprocess.CompletedProcess(args, 0, _printed(step, answer), "")
        except _NONSENSE:
            raise DockerAnswerInvalid("docker_answer_invalid") from None


_NONSENSE = (http.client.HTTPException, LookupError, TypeError, ValueError)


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
        case ["version", "--format", "{{.Server.APIVersion}}"]:
            return "GET", "/version", None
        case ["network", "create", "--internal", *options, name] if not name.startswith("-"):
            return "POST", "/networks/create", {"Name": name, "Internal": True, **_network(options)}
        case ["network", "connect", network, identity]:
            return "POST", f"/networks/{quote(network, safe='')}/connect", {"Container": identity}
        case ["network", "inspect", network]:
            return "GET", f"/networks/{quote(network, safe='')}", None
        case ["network", "rm", "--force", network]:
            return "DELETE", f"/networks/{quote(network, safe='')}", None
        case ["network", "ls", "--quiet", "--no-trunc", "--filter", wanted]:
            name, _, value = wanted.partition("=")
            return "GET", "/networks?" + urlencode({"filters": json.dumps({name: [value]})}), None
        case ["create", *options]:
            name, body = container(options)
            return "POST", "/containers/create?" + urlencode({"name": name}), body
    raise DockerAnswerInvalid("docker_step_unknown")


def _printed(step: str, answer: bytes) -> str:
    if step in {"image", "inspect", "network inspect"}:
        return f"[{answer.decode()}]"
    if step in {"create", "network create"}:
        return str(json.loads(answer)["Id"]) + "\n"
    if step == "version":
        return str(json.loads(answer)["ApiVersion"]) + "\n"
    if step in {"ps", "network ls"}:
        return "".join(str(each["Id"]) + "\n" for each in json.loads(answer))
    return ""


def _network(options: list[str]) -> dict[str, Any]:
    given: dict[str, dict[str, str]] = {"--opt": {}, "--label": {}}
    for option, pair in zip(options[::2], options[1::2], strict=True):
        name, _, value = pair.partition("=")
        given[option][name] = value
    return {"Driver": "bridge", "Options": given["--opt"], "Labels": given["--label"]}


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
    if (
        not image
        or image.startswith("-")
        or set(given) - _SWITCHES - _LISTS - _ONCE
        or any(len(given.get(key, [])) > 1 for key in _ONCE)
    ):
        raise DockerAnswerInvalid("docker_option_unknown")
    attached = set(given.get("--attach", ["stdout", "stderr"]))
    if (  # Values that the runner never uses would otherwise get lost unnoticed.
        given["--pull"] != ["never"]
        or attached - {"stdin", "stdout", "stderr"}
        or set(given.get("--security-opt", [])) - {"no-new-privileges=true"}
    ):
        raise DockerAnswerInvalid("docker_option_unknown")

    def one(option: str) -> str:
        return given[option][0]

    mounts = []
    for mount in given.get("--mount", []):
        fields = dict(part.partition("=")[::2] for part in mount.split(","))
        if set(fields) - {"type", "src", "dst", "readonly"} or fields["type"] != "bind" or fields.get("readonly"):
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
            "Sysctls": dict(each.partition("=")[::2] for each in given.get("--sysctl", [])),
            "Tmpfs": dict(each.partition(":")[::2] for each in given.get("--tmpfs", [])),
            "Mounts": mounts,
            "RestartPolicy": {"Name": "no", "MaximumRetryCount": 0},
        },
    }


_SWITCHES = {"--read-only", "--init", "--interactive", "--tty"}
_LISTS = {"--label", "--cap-drop", "--security-opt", "--ulimit", "--tmpfs", "--mount", "--env", "--attach"}
_LISTS |= {"--sysctl"}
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

    def __init__(
        self, docker: DockerSocket, container_id: str, *, with_input: bool, over: Callable[[], bool] = lambda: False
    ) -> None:
        """Nothing is started if the run is ``over`` before Docker has made the connection. The runner notices that."""
        self._broken = self._stopped = False
        self._code: int | None = None
        self._header, self._left = bytearray(), 0  # Of the current piece of output.
        self._draining: threading.Thread | None = None
        self._lock, self._requests = threading.Lock(), list[socket.socket]()
        self.output: socket.socket = _connected(docker.path, _ANSWER_SECONDS)
        self.input: socket.socket | None = None
        self._starting = threading.Thread(
            target=self._start, args=(docker, container_id, over), name="sandbox-start", daemon=True
        )
        try:
            streams = "stream=1&stdout=1&stderr=1" + ("&stdin=1" if with_input else "")
            self.output.sendall(
                f"POST /v{VERSION}/containers/{container_id}/attach?{streams} HTTP/1.1\r\n"
                "Host: docker\r\nConnection: Upgrade\r\nUpgrade: tcp\r\nContent-Length: 0\r\n\r\n".encode()
            )
            attached = self._attached(over)
            self.output.setblocking(False)
            if with_input:
                # Room for the largest input, as the program has. A worker that ends without reading it is no failure.
                self.output.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 2 * MAX_FRAME_BYTES)
                self.input = self.output.dup()
            if attached:
                self._starting.start()  # In the background, because the runner has to notice a cancellation meanwhile.
        except BaseException:
            self.close_input()
            self.output.close()
            raise

    def _attached(self, over: Callable[[], bool]) -> bool:
        """Wait for Docker's answer. False if the run is over before."""
        self.output.settimeout(0.05)
        head = bytearray()
        while not head.endswith(b"\r\n\r\n"):
            if over():
                return False
            try:
                byte = self.output.recv(1)  # Byte by byte: what follows is already output.
            except TimeoutError:
                continue
            if not byte or len(head) > 8192:
                raise DockerAnswerInvalid("docker_attachment_refused")
            head += byte
        if not re.match(rb"HTTP/1\.1 (101|200) ", head):
            raise DockerAnswerInvalid("docker_attachment_refused")
        return True

    def _start(self, docker: DockerSocket, container_id: str, over: Callable[[], bool]) -> None:
        """Start the worker, and wait for Docker's word that it has ended, as the program does.

        The end of the output does not tell whether the worker closed it or the connections to Docker were lost. Both
        requests may take as long as Docker needs. The runner knows how long the run may take, and then calls ``stop``.
        """
        container = f"/containers/{container_id}"
        with contextlib.suppress(OSError, *_NONSENSE):
            # Docker answers at once that it waits. Its word follows when the worker has ended.
            target = container + "/wait?condition=next-exit"
            waiting = docker.asked("POST", target, timeout=None, opened=self._hold)
            with waiting as (word, _):
                if word.status == 200 and not over():
                    target = container + "/start"
                    status, _ = docker.exchange("POST", target, timeout=None, opened=self._hold)
                    if status == 204:
                        ended = json.loads(_content(word))
                        if type(ended["StatusCode"]) is int and not ended.get("Error"):
                            self._code = ended["StatusCode"]
        if self._code is None and not over():
            self._fail()

    def _hold(self, connection: socket.socket) -> None:
        """From now on ``stop`` ends this request."""
        with self._lock:
            if self._stopped:
                raise DockerAnswerInvalid("docker_attachment_stopped")
            self._requests.append(connection)

    def _fail(self) -> None:
        self._broken = True
        self.stop()

    def read(self) -> bytes | None:
        """The next output. Empty if there is none yet, and None at the end."""
        try:
            received = memoryview(self.output.recv(16_384))
        except BlockingIOError:
            return b""
        except OSError:
            self._fail()
            return None
        if not received:
            if self._header or self._left:
                self._fail()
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
                    self._fail()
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
        """End the output, and a start that Docker has not answered. The worker may still start, or run."""
        with self._lock:
            self._stopped = True
            for connection in (self.output, *self._requests):
                with contextlib.suppress(OSError):
                    connection.shutdown(socket.SHUT_RDWR)

    def exit_code(self) -> int | None:
        """Wait for Docker's word: the worker's exit code. None without it, or if output is missing."""
        if self._starting.ident is not None:
            self._starting.join(timeout=_END_SECONDS)
        return None if self._broken else self._code

    def close(self) -> None:
        self.close_input()
        self.stop()  # It ends the reading and the start in the background, too.
        if self._draining is not None:
            self._draining.join(timeout=_END_SECONDS)
        if self._starting.ident is not None:
            self._starting.join(timeout=_END_SECONDS)
        self.output.close()
