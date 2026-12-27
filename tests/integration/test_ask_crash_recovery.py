"""A server is killed at any moment, and the next start of the same command simply works.

Real processes, PostgreSQL, sockets and containers. Only the model is synthetic: ``crash_model.py`` runs in the
model container instead of Ollama, and ``crash_server_child.py`` is the ``panestria`` command that knows it.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx2 as httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from test_local_server import configured as configured  # A fixture.

from panestria.api import local_server
from panestria.config_local import create_local_token
from panestria.contracts.ask import AskSubmission
from panestria.inference.runtime import IMAGE
from panestria.kernel.ask import AskService
from panestria.kernel.goals import Actor
from panestria.kernel.local_setup import LocalSetupIntent, LocalSetupService
from panestria.kernel.uow import UnitOfWork

CHILD = Path(__file__).resolve().parents[1] / "fixtures/crash_server_child.py"
DOCKER = shutil.which("docker") or "docker"
BOOT = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
NAMESPACE = os.readlink("/proc/self/ns/pid")
SERVE, LOCAL_SERVE = ("serve",), ("local", "serve")
LOST = ("UNAVAILABLE", "server_stopped_before_answer")
Server = subprocess.Popen[str]


def until(true: Callable[[], Any], what: str, seconds: float = 30) -> Any:
    deadline = time.monotonic() + seconds
    while not (value := true()):
        assert time.monotonic() < deadline, what
        time.sleep(0.02)
    return value


def docker(*arguments: str) -> str:
    return subprocess.run([DOCKER, *arguments], capture_output=True, text=True, check=True).stdout.strip()


def in_background(request: Callable[[], Any]) -> None:
    """Send a request whose answer the end of the server cuts off."""

    def send() -> None:
        with suppress(httpx.TransportError):
            request()

    threading.Thread(target=send, daemon=True).start()


def process_fields(pid: int) -> list[str]:
    """What Linux tells about a process, from its state on. The 20th is its start time in ticks."""
    return Path(f"/proc/{pid}/stat").read_bytes().rpartition(b") ")[2].decode().split()


def kill(server: Server) -> None:
    server.send_signal(signal.SIGKILL)
    assert server.wait(timeout=10) == -signal.SIGKILL


class Installation:
    """One owner's installation in a folder of its own. Its servers see only the containers of this test."""

    def __init__(self, folder: Path, database: str, actor: Actor) -> None:
        self.folder, self.database, self.actor = folder, database, actor
        self.label = f"panestria.test={folder.name}"
        self.bridge = folder / "runtime/model"
        self.servers: list[Server] = []
        for name in ("home", "assets", "engine/libraries", "models/blobs", "bin"):
            (folder / name).mkdir(parents=True, mode=0o700)
        for name, text in (("index.html", '<div id="root"></div>'), ("mission.js", ";"), ("mission.css", "*{}")):
            (folder / "assets" / name).write_text(text)
        (folder / "engine/ollama").write_text("synthetic")
        blob = b"synthetic model"
        digest = hashlib.sha256(blob).hexdigest()
        (folder / f"models/blobs/sha256-{digest}").write_bytes(blob)
        manifest = folder / "models/manifests/registry.ollama.ai/library/qwen2.5/1.5b-instruct"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps({"config": {"digest": "sha256:" + digest, "size": len(blob)}, "layers": []}))
        command = folder / "bin/docker"
        command.write_text(
            "#!/bin/sh\nverb=$1; shift\ncase $verb in\n"
            f'ps) exec {DOCKER} ps --filter label={self.label} "$@";;\n'
            f'create) exec {DOCKER} create --label {self.label} "$@";;\n'
            f'*) exec {DOCKER} "$verb" "$@";;\nesac\n'
        )
        command.chmod(0o700)
        create_local_token(folder / "token")
        self.token = (folder / "token").read_text().strip()
        self.port = self.configure("local.json")

    def configure(self, name: str) -> int:
        """A configuration of the same owner, project and folders with a port of its own."""
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = int(free.getsockname()[1])
        body = {
            "schema_version": 1,
            "owner_id": self.actor.owner_id,
            "project_id": self.actor.project_id,
            "bind_port": port,
            "token_file": str(self.folder / "token"),
            "model_cache": str(self.folder / "models"),
            "runtime_directory": str(self.folder / "runtime"),
        }
        (self.folder / name).touch(mode=0o600)
        (self.folder / name).write_text(json.dumps(body))
        return port

    def start(self, command: tuple[str, ...] = LOCAL_SERVE, config: str = "local.json", home: str = "home") -> Server:
        """The command as the owner types it."""
        environment = {
            **os.environ,
            "HOME": str(self.folder / home),
            "PATH": f"{self.folder / 'bin'}:{os.environ['PATH']}",
            "PANESTRIA_DATABASE_URL": self.database,
        }
        arguments = [sys.executable, str(CHILD), str(self.folder), *command, "--config", str(self.folder / config)]
        if command == SERVE:
            arguments += ["--assets", str(self.folder / "assets")]
        server = subprocess.Popen(
            arguments, cwd=self.folder, env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True
        )
        self.servers.append(server)
        return server

    def ready(self, server: Server, port: int | None = None) -> Server:
        def answers() -> bool:
            assert server.poll() is None, server.communicate()[1]
            try:
                url = f"http://127.0.0.1:{port or self.port}/healthz"
                return bool(httpx.get(url, trust_env=False).status_code == 200)
            except httpx.TransportError:
                return False

        until(answers, "server_not_ready", 90)  # A busy computer has needed more than 30.
        return server

    def refused(self, server: Server) -> str:
        said = server.communicate(timeout=30)[1]
        assert server.returncode == 2, said
        return str(json.loads(said)["code"])

    def request(self, method: str, path: str, port: int | None = None, **options: Any) -> httpx.Response:
        url = f"http://127.0.0.1:{port or self.port}{path}"
        headers = {"Authorization": "Bearer " + self.token}
        return httpx.request(method, url, headers=headers, trust_env=False, timeout=70, **options)

    def ask(
        self, question: str = "Say READY", identity: str | None = None, port: int | None = None, seconds: float = 60.0
    ) -> httpx.Response:
        body = {"request_id": identity or str(uuid4()), "project_id": self.actor.project_id, "question": question}
        return self.request("POST", "/v1/ask", port, json={**body, "deadline_seconds": seconds})

    def never_answered(self, state: str, port: int | None = None, seconds: float = 60.0) -> str:
        """Ask a question that the model never answers, and return its id as soon as it has this state."""
        identity = str(uuid4())
        in_background(lambda: self.ask("NEVER", identity, port, seconds))
        until(lambda: self.rows().get(identity, ("",))[0] == state, f"question_not_{state}")
        return identity

    def rows(self) -> dict[str, tuple[str, str | None]]:
        """The state and code of each question."""
        with psycopg.connect(self.database) as c:
            query = "SELECT id::text,state,code FROM panestria.ask_request WHERE project_id=%s"
            return {row[0]: (row[1], row[2]) for row in c.execute(query, (self.actor.project_id,))}

    def late(self, identity: str) -> float:
        """The seconds since the deadline of a question."""
        with psycopg.connect(self.database) as c:
            query = "SELECT EXTRACT(EPOCH FROM clock_timestamp()-deadline_at) FROM panestria.ask_request WHERE id=%s"
            ((seconds,),) = c.execute(query, (identity,))
            return float(seconds)

    def outcomes(self, identity: str) -> list[str]:
        """The events that say how a question ended."""
        with psycopg.connect(self.database) as c:
            query = "SELECT body->>'execution_state' FROM panestria.learning_record WHERE request_id=%s"
            return [row[0] for row in c.execute(query + " AND kind='outcome'", (identity,))]

    def containers(self) -> list[str]:
        return docker("ps", "-aq", "--no-trunc", "--filter", f"label={self.label}").split()

    def left_container(self, pid: int | str, ticks: str, boot: str | None = BOOT, **changes: str) -> str:
        """A container like those of the product, which the process with this id and start time says it controls."""
        runtime = uuid4().hex
        labels = {
            "panestria.purpose": "local-model",
            "panestria.runtime": runtime,
            "panestria.owner_uid": str(os.getuid()),
            "panestria.controller_pid": str(pid),
            "panestria.controller_ticks": ticks,
        }
        if boot is not None:  # Older versions named neither.
            labels |= {"panestria.controller_boot": boot, "panestria.controller_pid_namespace": NAMESPACE}
        name = changes.pop("name", f"panestria-model-{runtime}")
        labels |= {f"panestria.{key}": value for key, value in changes.items()}
        options = [f"--label={key}={value}" for key, value in labels.items()]
        options += [f"--label={self.label}", f"--name={name}", f"--user={os.getuid()}:{os.getgid()}"]
        options += ["--network=none", "--pull=never"]
        identity = docker("create", *options, IMAGE, "sleep", "600")
        docker("start", identity)
        return identity

    def close(self) -> None:
        for server in self.servers:
            if server.poll() is None:
                server.kill()
            server.wait()
            if server.stderr is not None:
                server.stderr.close()
        time.sleep(0.5)  # A Docker command that outlived its server ends.
        for identity in self.containers():
            docker("rm", "--force", "--volumes", identity)


@pytest.fixture
def owner(r1_database: str) -> Iterator[Installation]:
    intent = LocalSetupIntent(owner_id=uuid4(), project_id=uuid4(), intent="OFFLINE_ASK")
    with psycopg.connect(r1_database) as c:
        LocalSetupService().initialize(UnitOfWork(c), intent)
    with installed(r1_database, intent.actor()) as installation:
        yield installation


@contextmanager
def installed(database: str, actor: Actor) -> Iterator[Installation]:
    with tempfile.TemporaryDirectory(prefix="pns-", dir="/tmp") as short:  # The name of a socket has to be short.
        installation = Installation(Path(short), database, actor)
        try:
            yield installation
        finally:
            installation.close()


@pytest.mark.parametrize("command", [SERVE, LOCAL_SERVE], ids=["serve", "local-serve"])
def test_a_server_killed_while_idle_starts_again(owner: Installation, command: tuple[str, ...]) -> None:
    server = owner.ready(owner.start(command))
    assert owner.ask().json()["text"] == "READY"
    (left,) = owner.containers()
    kill(server)
    assert owner.containers() == [left] and (owner.bridge / "model.sock").is_socket()
    again = owner.ready(owner.start(command))
    assert owner.ask().json()["text"] == "READY"
    assert left not in owner.containers() and len(owner.containers()) == 1
    again.terminate()
    again.wait(timeout=30)
    assert owner.containers() == [] and not (owner.bridge / "model.sock").exists()


def test_a_server_killed_while_it_starts_starts_again(owner: Installation) -> None:
    owner.bridge.mkdir(parents=True, mode=0o700)
    owner.bridge.parent.chmod(0o700)
    (owner.bridge / "hold").touch()  # The model takes a long time to load.
    server = owner.start()
    (left,) = until(owner.containers, "no_model_container")
    until(lambda: docker("inspect", "--format={{.State.Running}}", left) == "true", "model_not_started")
    kill(server)
    (owner.bridge / "hold").unlink()  # It goes on without its server, and only now makes its socket.
    until((owner.bridge / "model.sock").is_socket, "no_socket")
    kill(owner.ready(owner.start()))
    for seconds in (0.7, 0.9, 1.1, 1.3, 1.5):  # Wherever this is, also while it removes what the last one left.
        server = owner.start()
        time.sleep(seconds)
        kill(server)
    owner.ready(owner.start())
    assert owner.ask().json()["text"] == "READY"


def test_the_next_server_ends_the_questions_of_one_that_was_killed_in_the_middle_of_an_ask(owner: Installation) -> None:
    server = owner.ready(owner.start())
    answered = owner.ask().json()["request_id"]
    running = owner.never_answered("RUNNING", seconds=6)
    waiting = owner.never_answered("PREPARED", seconds=6)  # In the queue behind the first one.
    kill(server)
    owner.ready(owner.start())
    # A server on another computer could still answer them. New questions do not wait for that.
    assert owner.ask().json()["text"] == "READY"
    assert owner.rows()[running] == ("RUNNING", None) and owner.rows()[waiting] == ("PREPARED", None)
    assert owner.outcomes(running) == []
    until(lambda: owner.rows()[running] == LOST, "question_not_ended")
    assert 10 <= owner.late(running) < 13
    until(lambda: owner.rows()[waiting] == LOST, "question_not_ended", 5)
    assert owner.rows()[answered] == ("COMPLETED", None)
    assert owner.outcomes(running) == owner.outcomes(waiting) == ["UNAVAILABLE"]
    repeated = owner.ask("NEVER", running, seconds=6)
    assert repeated.status_code == 200 and repeated.json()["replayed_receipt"] is True
    assert (repeated.json()["state"], repeated.json()["code"]) == LOST and "text" not in repeated.json()
    receipt = owner.request("GET", f"/v1/ask/{waiting}").json()
    assert (receipt["state"], receipt["code"]) == LOST
    assert owner.ask("Another question", running, seconds=6).status_code == 409
    assert owner.ask().json()["text"] == "READY"


def test_of_two_servers_that_start_at_the_same_time_after_a_crash_one_runs(owner: Installation) -> None:
    kill(owner.ready(owner.start()))
    docker("kill", *owner.containers())  # Docker or the whole computer stopped, too.
    ports = [owner.port, owner.configure("second.json")]
    both = [owner.start(), owner.start(config="second.json")]
    until(lambda: any(server.poll() is not None for server in both), "both_still_run")
    winner = 1 if both[0].poll() is not None else 0
    assert owner.refused(both[1 - winner]) == "primary_in_use"
    owner.ready(both[winner], ports[winner])
    assert owner.ask(port=ports[winner]).json()["text"] == "READY"
    # A question and the model of a server that runs are safe from every other start, also from one with its own lock.
    containers, question = owner.containers(), owner.never_answered("RUNNING", ports[winner])
    config = ("second.json", "local.json")[winner]
    assert owner.refused(owner.start(config=config)) == "primary_in_use"
    assert owner.refused(owner.start(config=config, home="another-home")) == "existing_model_service_preserved"
    assert owner.rows()[question] == ("RUNNING", None) and owner.containers() == containers


def test_a_container_without_a_complete_proof_stays(owner: Installation) -> None:
    kill(owner.ready(owner.start()))
    (left,) = owner.containers()
    ended = subprocess.Popen(["true"])
    ended.wait()
    # The second one is like a container of an image that was made from a model container. More are in
    # test_local_server.py.
    for changes in ({"owner_uid": str(os.getuid() + 1)}, {"name": f"similar-{uuid4().hex}"}):
        foreign = owner.left_container(ended.pid, "1", **changes)
        assert owner.refused(owner.start()) == "existing_model_service_preserved", changes
        assert set(owner.containers()) == {foreign, left}, changes
        assert docker("inspect", "--format={{.State.Running}}", foreign) == "true", changes
        docker("rm", "--force", foreign)
    owner.ready(owner.start())
    assert left not in owner.containers()


def test_a_process_id_that_another_program_has_now_does_not_stop_the_start(owner: Installation) -> None:
    # Any bytes can be the name of a program, also some that look like the rest of the line.
    code = "import time; open('/proc/self/comm','wb').write(b'a) Z 1 \\xff'); print(flush=True); time.sleep(600)"
    with subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE) as other:
        try:
            assert other.stdout is not None and other.stdout.readline()
            ticks = process_fields(other.pid)[19]
            # The process that is named runs, so it may be the controller.
            for boot in (BOOT, None):  # Older versions did not name the start of the computer.
                running = owner.left_container(other.pid, ticks, boot)
                assert owner.refused(owner.start()) == "existing_model_service_preserved"
                assert owner.containers() == [running]
                docker("rm", "--force", running)
            # Now it was another process, or the same numbers before the computer started again.
            reused = [
                owner.left_container(other.pid, str(int(ticks) - 1)),
                owner.left_container(other.pid, str(int(ticks) - 1), None),
                owner.left_container(other.pid, ticks, str(uuid4())),
            ]
            docker("kill", *reused[1:])  # No model runs after a restart of the computer.
            owner.ready(owner.start())
            assert len(owner.containers()) == 1 and not set(reused) & set(owner.containers())
            assert other.poll() is None
        finally:
            other.kill()


def test_the_model_of_a_server_that_cannot_be_seen_from_here_stays(owner: Installation) -> None:
    elsewhere = docker("run", "--detach", f"--label={owner.label}", "--pull=never", IMAGE, "sleep", "600")
    namespace = docker("exec", elsewhere, "readlink", "/proc/self/ns/pid")
    ticks = docker("exec", elsewhere, "cat", "/proc/1/stat").rpartition(") ")[2].split()[19]
    ended = subprocess.Popen(["true"])
    ended.wait()
    for pid, start, boot, where in (
        (1, ticks, BOOT, namespace),  # The first process of another container, which uses the Docker of this computer.
        (ended.pid, "1", str(uuid4()), NAMESPACE),  # A process of another computer, which uses the Docker of this one.
        (ended.pid, "1", None, None),  # An older version did not say where its process is.
    ):
        changes = {} if where is None else {"controller_pid_namespace": where}
        model = owner.left_container(pid, start, boot, **changes)
        assert owner.refused(owner.start()) == "existing_model_service_preserved", where
        assert docker("inspect", "--format={{.State.Running}}", model) == "true", where
        docker("rm", "--force", model)
    owner.ready(owner.start())


def test_a_killed_server_that_its_parent_has_not_noticed_is_dead(owner: Installation) -> None:
    server = owner.ready(owner.start())
    server.send_signal(signal.SIGKILL)
    until(lambda: process_fields(server.pid)[0] == "Z", "not_a_zombie")
    owner.ready(owner.start())
    assert process_fields(server.pid)[0] == "Z"


def test_a_server_killed_while_its_database_hangs_gives_back_its_port_and_its_lock(owner: Installation) -> None:
    """The child process that checks the database outlives the server for a moment, until the check ends."""
    server = owner.ready(owner.start())
    assert owner.request("GET", "/readyz").status_code == 200
    database = os.environ["R1_TEST_CONTAINER"]
    docker("pause", database)
    try:
        assert owner.request("GET", "/readyz").status_code == 503  # The next check gets a new child.
        in_background(lambda: owner.request("GET", "/readyz"))
        time.sleep(0.3)
        kill(server)
        with socket.socket() as port, (owner.folder / "home/.local/state/panestria/primary.lock").open() as lock:
            port.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            port.bind(("127.0.0.1", owner.port))
            port.listen()
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        docker("unpause", database)
    owner.ready(owner.start())


def test_a_socket_without_its_container_is_removed_unless_somebody_listens(owner: Installation) -> None:
    kill(owner.ready(owner.start()))
    docker("rm", "--force", *owner.containers())
    path = owner.bridge / "model.sock"
    assert path.is_socket()
    kill(owner.ready(owner.start()))
    shutil.rmtree(owner.bridge.parent)  # Some systems empty such folders when the computer starts.
    kill(owner.ready(owner.start()))
    docker("rm", "--force", *owner.containers())
    path.unlink()
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
        listener.listen()
        assert owner.refused(owner.start()) == "model_socket_directory_not_private_or_busy"
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(str(path))
    path.unlink()
    path.write_text("not a socket")
    assert owner.refused(owner.start()) == "model_socket_directory_not_private_or_busy"
    assert path.read_text() == "not a socket"


def test_a_start_leaves_a_question_that_another_computer_answers(owner: Installation) -> None:
    """Both use one database, maybe on the first computer. Neither sees the containers and the lock of the other."""
    with installed(owner.database, owner.actor) as other:
        other.ready(other.start())
        (other.bridge / "slow").touch()
        identity, answers = str(uuid4()), []
        asking = threading.Thread(target=lambda: answers.append(other.ask("SLOW", identity)))
        asking.start()
        until(lambda: owner.rows().get(identity, ("",))[0] == "RUNNING", "question_not_running")
        owner.ready(owner.start())
        time.sleep(1)  # Now it has looked for old questions.
        assert owner.rows()[identity] == ("RUNNING", None)
        (other.bridge / "slow").unlink()
        asking.join(timeout=30)
        assert answers[0].json()["text"] == "READY" and owner.rows()[identity] == ("COMPLETED", None)


def test_nothing_that_happens_to_an_old_question_stops_a_start(
    configured: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _, settings, app, _ = configured
    actor, url = Actor(str(config.owner_id), str(config.project_id)), settings.database_url.get_secret_value()

    def question(seconds: float) -> str:
        body = {"request_id": str(uuid4()), "project_id": actor.project_id, "question": "?"}
        with psycopg.connect(url) as c:
            submission = AskSubmission.model_validate({**body, "deadline_seconds": seconds})
            return AskService().prepare(UnitOfWork(c), actor, submission).submission.request_id

    def state(identity: str) -> str:
        with psycopg.connect(url) as c:
            ((found,),) = c.execute("SELECT state FROM panestria.ask_request WHERE id=%s", (identity,))
            return str(found)

    def ended(identity: str) -> bool:
        return state(identity) == "UNAVAILABLE"

    look, errors = AskService.unfinished, [psycopg.OperationalError("the connection is lost")]

    def unfinished(*arguments: Any) -> dict[str, float]:
        if errors:
            raise errors.pop()
        return look(*arguments)

    monkeypatch.setattr(local_server, "_LATE_SECONDS", 0.2)
    monkeypatch.setattr(AskService, "unfinished", unfinished)
    locked, old, recent = question(0.1), question(0.1), question(8.0)
    time.sleep(0.4)
    with psycopg.connect(url) as other:
        other.execute("SELECT 1 FROM panestria.ask_request WHERE id=%s FOR UPDATE", (locked,))
        began = time.monotonic()
        with TestClient(app, base_url=config.origin) as client:
            assert client.get("/healthz").status_code == 200 and time.monotonic() - began < 2
            until(lambda: ended(old), "question_not_ended", 7)
            assert (state(locked), state(recent)) == ("PREPARED", "PREPARED")
            other.rollback()
            until(lambda: ended(locked), "question_not_ended", 7)
            until(lambda: ended(recent), "question_not_ended", 12)
    assert not errors
