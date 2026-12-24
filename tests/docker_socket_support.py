"""An imitation of Docker behind a real Unix socket. A local process takes the place of the container.

It can fail at every step where Docker can: see ``Faults``.
"""

from __future__ import annotations

import contextlib
import json
import socket
import socketserver
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from panestria.sandbox.docker_socket import DockerSocket
from panestria.sandbox.runner import DockerSandbox

CID = "ab" * 32


@dataclass
class Faults:
    attach: int = 101  # What Docker answers.
    start: int = 204
    wait: int = 200
    word: dict[str, Any] = field(default_factory=dict)  # What it says at the end of the worker, besides the exit code.
    silent: bool = False  # It does not say when the worker has ended.
    lose_start: bool = False  # It starts the container, but its answer is lost.
    hold: tuple[str, threading.Event] | None = None  # Requests that end like this are answered only when this is set.
    cut_after: int | None = None  # It drops the connection after so many bytes, in the middle of the output.
    cut_at_end: bool = False  # It drops it when the worker has ended.
    cut_all: bool = False  # It drops all others too, as when Docker is restarted. The container goes on.
    kind: int = 1  # The kind of each piece of output: 1 and 2 are the worker's.
    late: float = 0.0  # So many seconds after the worker's end, its output ends.
    needs_reader: bool = False  # A worker ends only when somebody has taken all its output, as with the real one.
    version: dict[str, str] = field(default_factory=lambda: {"MinAPIVersion": "1.44", "ApiVersion": "1.52"})


class FakeDocker:
    def __init__(self, folder: Path, program: str = "", faults: Faults | None = None) -> None:
        self.path, self.program, self.faults = folder / "docker.sock", program, faults or Faults()
        self.child: subprocess.Popen[bytes] | None = None
        self.children: list[subprocess.Popen[bytes]] = []
        self.started, self.requests = threading.Event(), []
        self.connections: list[socket.socket] = []
        self.finished_at = "0001-01-01T00:00:00Z"
        fake = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                fake._answer(self.connection, self.rfile)

        class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True
            block_on_close = False

        self._server = Server(str(self.path), Handler)
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def __enter__(self) -> FakeDocker:
        return self

    def __exit__(self, *_: object) -> None:
        if self.faults.hold is not None:
            self.faults.hold[1].set()
        self._server.shutdown()
        self._server.server_close()
        if self.child is not None:
            self.child.kill()
            self.child.wait(timeout=5)

    def sandbox(self, root: Path, kind: type[DockerSandbox] = DockerSandbox) -> DockerSandbox:
        sandbox = kind(root)
        sandbox._socket = DockerSocket(self.path)
        return sandbox

    def state(self) -> dict[str, Any]:
        code = None if self.child is None else self.child.poll()
        return {
            "Running": self.child is not None and code is None,
            "Status": "created" if self.child is None else "running" if code is None else "exited",
            "ExitCode": 0 if code is None else 128 - code if code < 0 else code,
            "OOMKilled": False,
            "FinishedAt": self.finished_at,
        }

    def _answer(self, connection: socket.socket, stream: Any) -> None:
        line = stream.readline().decode()
        while stream.readline() not in (b"\r\n", b""):
            pass
        if not line:
            return
        method, target, _ = line.split()
        path = target.partition("?")[0]
        self.requests.append(f"{method} {path}")
        self.connections.append(connection)
        if self.faults.hold is not None and path.endswith(self.faults.hold[0]):
            self.faults.hold[1].wait(30)
        status, body = 200, b""
        if target == "/version":
            body = json.dumps(self.faults.version).encode()
        elif target.endswith(f"/containers/{CID}/json"):
            body = json.dumps({"Id": CID, "State": self.state()}).encode()
        elif "/attach?" in target:
            return self._attach(connection, stream, "stdin=1" in target)
        elif target.endswith("/wait?condition=next-exit"):
            return self._wait(connection)
        elif target.endswith("/start"):
            status = self.faults.start
            if status == 204:
                self.started.set()
                self._running.wait(5)
            if self.faults.lose_start:
                return
        elif "/kill?" in target:
            status = 204 if self.state()["Running"] else 409
            if self.child is not None:
                if not self.faults.needs_reader:
                    self.child.kill()
                self.child.wait(timeout=5)
        else:
            status = 404
        with contextlib.suppress(OSError):  # The runner has hung up.
            connection.sendall(f"HTTP/1.1 {status} X\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)

    def _wait(self, connection: socket.socket) -> None:
        """The beginning of the answer comes at once, and its content when the worker has ended."""
        head = b"Transfer-Encoding: chunked\r\n" if self.faults.wait == 200 else b"Content-Length: 0\r\n"
        with contextlib.suppress(OSError):
            connection.sendall(b"HTTP/1.1 %d X\r\n%s\r\n" % (self.faults.wait, head))
        while self.faults.wait == 200 and self._server.fileno() != -1:
            if self.state()["Status"] == "exited" and not self.faults.silent:
                body = json.dumps({"StatusCode": self.state()["ExitCode"], **self.faults.word}).encode()
                with contextlib.suppress(OSError):
                    connection.sendall(b"%x\r\n%s\r\n0\r\n\r\n" % (len(body), body))
                return
            threading.Event().wait(0.002)

    _running: threading.Event

    def _attach(self, connection: socket.socket, stream: Any, with_input: bool) -> None:
        self._running = threading.Event()
        connection.sendall(f"HTTP/1.1 {self.faults.attach} X\r\nUpgrade: tcp\r\n\r\n".encode())
        if self.faults.attach != 101:
            return
        while not self.started.wait(0.01):
            if self._server.fileno() == -1:
                return
        child = self.child = subprocess.Popen(
            [sys.executable, "-I", "-c", self.program],
            stdin=subprocess.PIPE if with_input else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            pipesize=4096,
        )
        self.children.append(child)
        self._running.set()
        if with_input:
            threading.Thread(target=self._input, args=(stream, child), daemon=True).start()
        sent = 0
        try:
            while part := child.stdout.read1(4096):
                frame = bytes([self.faults.kind, 0, 0, 0]) + len(part).to_bytes(4, "big") + part
                if self.faults.cut_after is not None and sent + len(frame) > self.faults.cut_after:
                    connection.sendall(frame[: self.faults.cut_after - sent])
                    for each in self.connections if self.faults.cut_all else ():
                        with contextlib.suppress(OSError):
                            each.shutdown(socket.SHUT_RDWR)
                    if self.faults.cut_at_end:
                        child.wait(timeout=30)
                    return
                connection.sendall(frame)
                sent += len(frame)
            if self.faults.late:
                child.wait(timeout=30)
                self.finished_at = f"{datetime.now(UTC):%Y-%m-%dT%H:%M:%S.%f}000Z"
                threading.Event().wait(self.faults.late)
            connection.shutdown(socket.SHUT_WR)  # The worker may go on, and still take input.
            child.wait(timeout=60)
        except OSError:
            pass  # The runner has hung up.
        finally:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    @staticmethod
    def _input(stream: Any, child: subprocess.Popen[bytes]) -> None:
        assert child.stdin is not None
        try:
            while part := stream.read1(4096):
                child.stdin.write(part)
                child.stdin.flush()
            child.stdin.close()
        except (OSError, ValueError):
            pass
