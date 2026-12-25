"""Starts the owner app in a private folder and talks to it, the way the dashboard and the command line do."""

from __future__ import annotations

import http.client
import itertools
import json
import os
import random
import re
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
from common import CannotMeasure, process_cpu_seconds, processes

from panestria.config_local import create_local_token
from panestria.contracts.memory import MemorySubmission
from panestria.kernel.goals import Actor
from panestria.kernel.local_setup import LocalSetupIntent, LocalSetupService
from panestria.kernel.uow import UnitOfWork
from panestria.memory.service import MemoryService

Headers = dict[str, str]


def new_owner(url: str) -> Actor:
    """An owner and a project, set up as ``panestria setup`` does it."""
    intent = LocalSetupIntent(owner_id=uuid4(), project_id=uuid4(), intent="OFFLINE_ASK")
    with psycopg.connect(url) as connection:
        LocalSetupService().initialize(UnitOfWork(connection), intent)
    return intent.actor()


def save_memories(url: str, actor: Actor, bodies: list[str]) -> None:
    """Memories that a question can find. The search leaves out PRIVATE ones (migration 0041)."""
    with psycopg.connect(url) as connection:
        for body in bodies:
            MemoryService().add(UnitOfWork(connection), actor, MemorySubmission(body=body, label="INTERNAL"))
        connection.execute("ANALYZE")


@dataclass
class OwnerApp:
    """One running owner app. ``ready_ms`` is the time from its start to its first reply."""

    actor: Actor
    port: int
    token: str = field(repr=False)
    process: subprocess.Popen[bytes]
    folder: Path
    ready_ms: float = 0.0

    @property
    def bearer(self) -> Headers:
        return {"Authorization": f"Bearer {self.token}"}

    @property
    def model_socket(self) -> Path:
        return self.folder / "runtime/model/model.sock"

    def cpu_seconds(self) -> float:
        return process_cpu_seconds(self.process.pid)

    def children(self) -> list[int]:
        """The processes that the server keeps running, such as its readiness helper."""
        found = []
        for pid in processes():
            try:
                parent = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1]
            except OSError:
                continue
            if int(parent) == self.process.pid:
                found.append(pid)
        return found

    def memory_mb(self) -> float:
        """Memory of the server and its children that does not depend on what else runs.

        Pages that they share are counted once, and the libraries as far as the server has them in memory.
        """

        def kilobytes(pid: int, file: str, key: str) -> int:
            found = re.search(rf"^{key}:\s+(\d+)", Path(f"/proc/{pid}/{file}").read_text(), re.M)
            assert found is not None
            return int(found[1])

        own = [self.process.pid, *self.children()]
        heap = sum(kilobytes(pid, "smaps_rollup", "Pss_Anon") for pid in own)
        return (heap + kilobytes(self.process.pid, "status", "RssFile")) / 1024


class Client:
    """Keeps its connection open, as browsers do.

    It changes its loopback address every 100 requests, because the server limits the requests of each client.
    """

    def __init__(self, app: OwnerApp) -> None:
        network = random.randrange(1, 250)
        self.app, self.count = app, 0
        self.addresses = (f"127.{network}.{a}.{b}" for a, b in itertools.product(range(1, 250), repeat=2))
        self.connection: http.client.HTTPConnection | None = None

    def connect(self) -> http.client.HTTPConnection:
        source = (next(self.addresses), 0)
        return http.client.HTTPConnection("127.0.0.1", self.app.port, source_address=source, timeout=90)

    def send(self, method: str, path: str, body: object, headers: Headers | None) -> http.client.HTTPResponse:
        if self.count % 100 == 0:
            self.close()
        if self.connection is None:
            self.connection = self.connect()
        self.count += 1
        sent = {"Host": f"127.0.0.1:{self.app.port}", **(headers or {})}
        if body is not None:
            sent["Content-Type"] = "application/json"
        self.connection.request(method, path, body=None if body is None else json.dumps(body), headers=sent)
        return self.connection.getresponse()

    def request(
        self, method: str, path: str, body: object = None, headers: Headers | None = None
    ) -> tuple[Any, http.client.HTTPResponse]:
        response = self.send(method, path, body, headers)
        content = response.read()
        if response.status != 200:
            raise CannotMeasure(f"{method} {path.split('?')[0]} answered {response.status}: {content[:200]!r}")
        return json.loads(content), response

    def pair(self, scope: str) -> Headers:
        """A browser session for ``scope``."""
        code, _ = self.request("POST", f"/v1/session/{scope}/code", {}, self.app.bearer)
        origin = {"Origin": f"http://127.0.0.1:{self.app.port}"}
        _, response = self.request("POST", f"/v1/session/{scope}/pair", {"code": code["code"]}, origin)
        cookies = [value.split(";", 1)[0] for value in response.msg.get_all("set-cookie") or []]
        return {"Cookie": next(cookie for cookie in cookies if cookie.split("=", 1)[1] not in ("", '""'))}

    def ask(self, question: str, **settings: float) -> dict[str, Any]:
        """One Ask, with the product's default settings unless ``settings`` changes them."""
        body = {"request_id": str(uuid4()), "project_id": self.app.actor.project_id, "question": question, **settings}
        answer, _ = self.request("POST", "/v1/ask", body, self.app.bearer)
        assert isinstance(answer, dict)
        return answer

    def ask_live(self, question: str, **settings: float) -> tuple[dict[str, Any], float]:
        """One Ask whose text comes while the model writes, and the seconds until the first text was here.

        A server that sends the whole answer at the end shows its first text only then.
        """
        body = {"request_id": str(uuid4()), "project_id": self.app.actor.project_id, "question": question, **settings}
        began = time.monotonic()
        response = self.send("POST", "/v1/ask", body, {**self.app.bearer, "Accept": "text/event-stream"})
        if not response.headers.get("content-type", "").startswith("text/event-stream"):
            content = response.read()
            if response.status != 200:
                raise CannotMeasure(f"Ask answered {response.status}: {content[:200]!r}")
            return json.loads(content), time.monotonic() - began
        first = None
        while True:
            name, data, _ = (response.readline() for _ in range(3))
            first = first or time.monotonic() - began
            if name != b"event: text\n":
                break
        response.read()
        if name != b"event: answer\n":
            raise CannotMeasure(f"Ask ended with {data[:200]!r}")
        return json.loads(data.removeprefix(b"data: ")), first

    def close(self) -> None:
        if self.connection is not None:
            self.connection.close()
        self.connection = None


@contextmanager
def owner_app(
    folder: Path, url: str, actor: Actor, *, models: Path | None = None, instant: Path | None = None
) -> Iterator[OwnerApp]:
    """The owner app with the local model in ``models``, or with the model behind the socket ``instant``."""
    folder.mkdir(mode=0o700)
    if models is None:
        models = folder / "no-models"
        for name in ("blobs", "manifests"):
            (models / name).mkdir(parents=True)
    # The page itself is not measured here, so the dashboard need not be built.
    assets = folder / "assets"
    assets.mkdir()
    for name, content in (("index.html", '<div id="root"></div>'), ("mission.js", ";"), ("mission.css", "*{}")):
        (assets / name).write_text(content)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = int(probe.getsockname()[1])
    token_file = folder / "token"
    create_local_token(token_file)
    configuration = folder / "local.json"
    configuration.touch(mode=0o600)
    configuration.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "owner_id": actor.owner_id,
                "project_id": actor.project_id,
                "bind_port": port,
                "token_file": str(token_file),
                "model_cache": str(models),
                "runtime_directory": str(folder / "runtime"),
            }
        )
    )
    # A home of its own keeps the owner's state out of this. Docker's client settings stay the user's.
    environment = {
        **os.environ,
        "HOME": str(folder),
        "DOCKER_CONFIG": os.environ.get("DOCKER_CONFIG", str(Path.home() / ".docker")),
        "PANESTRIA_DATABASE_URL": url,
    }
    # If the benchmark is killed, Linux ends the server too, and so its model container.
    server = ["setpriv", "--pdeathsig", "TERM", sys.executable, str(Path(__file__).with_name("owner_server.py"))]
    server += [str(configuration), str(assets)]
    with (folder / "server.log").open("wb") as log:
        began = time.perf_counter()
        process = subprocess.Popen(
            [*server, *([str(instant)] if instant else [])], env=environment, stdout=log, stderr=log
        )
    app = OwnerApp(actor, port, token_file.read_text().strip(), process, folder)
    try:
        while True:
            try:
                Client(app).request("GET", "/healthz")
                break
            except OSError:
                if process.poll() is not None or time.perf_counter() - began > 60:
                    said = (folder / "server.log").read_text()[-600:]
                    raise CannotMeasure(f"the server did not start: {said}") from None
                time.sleep(0.01)
        app.ready_ms = (time.perf_counter() - began) * 1000
        yield app
    finally:
        process.terminate()
        process.wait(timeout=60)
