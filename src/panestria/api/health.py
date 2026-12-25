"""Typed liveness and bounded readiness.

``/healthz`` reports process liveness only. ``/readyz`` reports probe facts, one
check per dependency, in a fixed order:

- ``database``: PostgreSQL answers.
- ``schema``: its revision is the head this package ships, compared as
  ``panestria db status`` compares it (``schema_revision``). A database that is
  behind, or that a newer release migrated, is not ready.
- ``model``: Ask's owned model socket accepts a connection.
- ``docker``: the Docker daemon answers ``docker version``, as Build needs.
- ``executor``: always ``not_configured``. The worker heartbeat arrives with the
  worker (plan 2.3); until then no probe claim counts.

The database and its schema are always required. A mounted feature names any
other dependency it uses (``HealthService.require``): the local Ask runtime its
model socket, a Build run Docker. A dependency the server does not use is
``not_configured`` with reason ``not_enabled`` and never blocks readiness.
Readiness is ``ready`` only when every required dependency is ready. Any
unavailable one makes it ``not_ready``; otherwise a degraded one makes it
``degraded``. Only ``ready`` is HTTP 200.

Probe policy:

- At most one forked child runs the probe. A second poll returns ``probe_busy``
  and does not queue another child.
- The child is started when the service is created. Request threads send a job
  over a pipe; they do not create a thread per poll.
- A child that misses the deadline is killed with ``SIGKILL`` and reaped. It
  leads its own process group and the whole group is killed, so a command the
  probe started (the Docker check) cannot outlive it.
  If the server itself is killed, the child ends after its check. It does not
  keep the server's port or lock meanwhile.
  ``shutdown()`` also finishes within ``PROBE_SHUTDOWN_BUDGET_SECONDS`` (1s),
  which is the extra time a timed-out readiness call may spend after the deadline.
- PostgreSQL gets the same limit as ``statement_timeout``. Without it, the query
  of a killed child would keep its connection for as long as it waits for a lock.
- Public reason codes are the finite set ``PUBLIC_HEALTH_REASONS``. Any other
  probe text is replaced with ``probe_failed`` and is not copied into the response.
- Without ``os.fork``, readiness does not run the probe in-process. It reports
  ``probe_failed``.
- When a feature names a dependency, the default probe is replaced and its child
  restarted, so the child knows what to check. Its output is reason codes only:
  never the database URL, the socket path or Docker's output.
"""

from __future__ import annotations

import atexit
import os
import select
import signal
import socket
import subprocess
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from panestria import package_version
from panestria.config import PUBLIC_HEALTH_REASONS, ProfileRejected, ValidatedSettings

DependencyName = Literal["database", "schema", "model", "docker", "executor"]
DependencyState = Literal["ready", "unavailable", "degraded", "not_configured"]
ReadinessState = Literal["ready", "not_ready", "degraded"]
PublicReason = Literal[
    "capacity_unknown",
    "database_schema_behind_package",
    "database_schema_newer_than_package",
    "database_unavailable",
    "deadline_exceeded",
    "docker_unavailable",
    "model_unavailable",
    "not_enabled",
    "not_implemented",
    "not_probed",
    "probe_busy",
    "probe_failed",
    "ready",
]
_UUID = r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
PROBE_SHUTDOWN_BUDGET_SECONDS = 1.0
_MAX_RESULT_BYTES = 4096
_PUBLIC_REASON: dict[str, PublicReason] = {
    "capacity_unknown": "capacity_unknown",
    "database_schema_behind_package": "database_schema_behind_package",
    "database_schema_newer_than_package": "database_schema_newer_than_package",
    "database_unavailable": "database_unavailable",
    "deadline_exceeded": "deadline_exceeded",
    "docker_unavailable": "docker_unavailable",
    "model_unavailable": "model_unavailable",
    "not_enabled": "not_enabled",
    "not_implemented": "not_implemented",
    "not_probed": "not_probed",
    "probe_busy": "probe_busy",
    "probe_failed": "probe_failed",
    "ready": "ready",
}
# The probed dependencies in report order; the executor follows them.
_PROBED: tuple[DependencyName, ...] = ("database", "schema", "model", "docker")
_ALWAYS_REQUIRED: tuple[DependencyName, ...] = ("database", "schema")
if set(_PUBLIC_REASON) != PUBLIC_HEALTH_REASONS:
    raise RuntimeError("public health reason allowlist diverged")


class SecretBearingOutputRejected(Exception):
    """Serialized health output contained configured secret material."""

    code = "secret_bearing_output_rejected"
    message = "response rejected because it contained configured secret material"
    retryable = False

    def __init__(self) -> None:
        super().__init__(self.message)


class ProbeCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: DependencyName
    status: DependencyState
    reason: str = Field(max_length=256)


class ProbeObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    checks: list[ProbeCheck]


class Liveness(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: Literal[1]
    status: Literal["live"]
    version: str
    profile: Literal["SYNTHETIC_DEV"]


class DependencyCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: DependencyName
    status: DependencyState
    reason: PublicReason


class Readiness(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: Literal[1]
    status: ReadinessState
    checks: list[DependencyCheck]


class ErrorBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    code: Literal["secret_bearing_output_rejected"]
    message: Literal["response rejected because it contained configured secret material"]
    correlation_id: str = Field(pattern=_UUID)
    retryable: Literal[False]


class ReadinessProbe(Protocol):
    def __call__(self, deadline: datetime) -> ProbeObservation: ...


@dataclass(frozen=True)
class ReadinessDependencies:
    """What a server uses besides its database and schema; readiness requires each one named."""

    model_socket: Path | None = field(default=None, repr=False)
    docker: bool = False

    def required(self) -> tuple[DependencyName, ...]:
        """The dependencies readiness requires, in report order."""
        used = {"model": self.model_socket is not None, "docker": self.docker}
        return tuple(name for name in _PROBED if name in _ALWAYS_REQUIRED or used.get(name, False))


class _ProbeSupervisor:
    """One killable child for an uncooperative probe. No per-poll thread."""

    def __init__(self, probe: ReadinessProbe) -> None:
        self._probe = probe
        self._lock = threading.Lock()
        self._busy = False
        self._closed = False
        self._pid: int | None = None
        self._to_child: int | None = None
        self._from_child: int | None = None
        self._generation = 0
        # The child runs the probe it was forked with; a replaced probe needs a new child.
        self._stale = False
        atexit.register(self.shutdown)
        self._start_locked()

    def replace(self, probe: ReadinessProbe) -> None:
        """Run ``probe`` from now on, in a new child. A poll in flight finishes on the old one."""
        with self._lock:
            self._probe = probe
            if self._closed:
                return
            self._stale = True
            if not self._busy:
                self._restart_locked()

    def run(self, deadline: datetime, remaining: float) -> ProbeObservation | Literal["deadline", "busy"] | None:
        with self._lock:
            if self._closed:
                return None
            if self._busy:
                return "busy"
            if self._stale:
                self._restart_locked()
            elif not self._alive_locked():
                self._start_locked()
            if self._pid is None or self._to_child is None or self._from_child is None:
                return None
            self._busy = True
            generation = self._generation
            pid = self._pid
            to_child = self._to_child
            from_child = self._from_child
        try:
            try:
                _write_all(to_child, (deadline.isoformat() + "\n").encode())
            except OSError:
                self._kill_generation(generation, pid)
                return None
            line = _read_line(from_child, remaining)
            if line is None:
                self._kill_generation(generation, pid)
                return "deadline"
            if line == b"ERR" or not line.startswith(b"OK "):
                return None
            try:
                return ProbeObservation.model_validate_json(line[3:])
            except ValidationError:
                return None
        finally:
            with self._lock:
                self._busy = False

    def shutdown(self) -> None:
        started = time.monotonic()
        with self._lock:
            pid = self._pid
            generation = self._generation
            self._closed = True
        if pid is not None:
            _signal_and_reap(pid, max(0.0, PROBE_SHUTDOWN_BUDGET_SECONDS - (time.monotonic() - started)))
        with self._lock:
            if self._generation == generation:
                self._pid = None
                self._close_fds_locked()

    def _restart_locked(self) -> None:
        if self._pid is not None:
            _signal_and_reap(self._pid, PROBE_SHUTDOWN_BUDGET_SECONDS)
            self._pid = None
        self._start_locked()

    def _start_locked(self) -> None:
        if not hasattr(os, "fork") or self._closed:
            return
        self._stale = False
        self._close_fds_locked()
        parent_read, child_write = os.pipe()
        child_read, parent_write = os.pipe()
        pid = os.fork()
        if pid == 0:
            try:
                _lead_own_group(0)
                _let_go_of_files({child_read, child_write})
                _child_loop(child_read, child_write, self._probe)
            finally:
                os._exit(0)
        # Here as well, so a kill cannot arrive before the child has made the call.
        _lead_own_group(pid)
        os.close(child_read)
        os.close(child_write)
        self._pid = pid
        self._to_child = parent_write
        self._from_child = parent_read
        self._generation += 1

    def _alive_locked(self) -> bool:
        if self._pid is None:
            return False
        try:
            got, _status = os.waitpid(self._pid, os.WNOHANG)
        except ChildProcessError:
            self._pid = None
            return False
        if got == 0:
            return True
        self._pid = None
        return False

    def _kill_generation(self, generation: int, pid: int) -> None:
        _signal_and_reap(pid, PROBE_SHUTDOWN_BUDGET_SECONDS)
        with self._lock:
            if self._generation == generation and self._pid == pid:
                self._pid = None
                self._close_fds_locked()

    def _close_fds_locked(self) -> None:
        for fd in (self._to_child, self._from_child):
            if fd is None:
                continue
            try:
                os.close(fd)
            except OSError:
                pass
        self._to_child = None
        self._from_child = None


def _child_loop(read_fd: int, write_fd: int, probe: ReadinessProbe) -> None:
    while True:
        line = _read_line_blocking(read_fd, 256)
        if line is None or line == b"STOP":
            return
        try:
            deadline = datetime.fromisoformat(line.decode())
            result = probe(deadline)
            if not isinstance(result, ProbeObservation):
                result = ProbeObservation.model_validate(result)
            payload = b"OK " + result.model_dump_json().encode()
        except Exception:
            payload = b"ERR"
        try:
            _write_all(write_fd, payload + b"\n")
        except OSError:
            return


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]


def _read_line(fd: int, timeout: float) -> bytes | None:
    deadline = time.monotonic() + timeout
    chunks: list[bytes] = []
    total = 0
    while total <= _MAX_RESULT_BYTES:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            readable, _, _ = select.select([fd], [], [], remaining)
        except (OSError, ValueError):
            return b""
        if not readable:
            return None
        try:
            chunk = os.read(fd, 256)
        except OSError:
            return b""
        if not chunk:
            break
        newline = chunk.find(b"\n")
        if newline >= 0:
            chunks.append(chunk[:newline])
            return b"".join(chunks)
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def _read_line_blocking(fd: int, limit: int) -> bytes | None:
    chunks: list[bytes] = []
    total = 0
    while total <= limit:
        try:
            chunk = os.read(fd, 64)
        except OSError:
            return None
        if not chunk:
            return None
        newline = chunk.find(b"\n")
        if newline >= 0:
            chunks.append(chunk[:newline])
            return b"".join(chunks)
        chunks.append(chunk)
        total += len(chunk)
    return None


def _let_go_of_files(needed: set[int]) -> None:
    """In the child, close what it has open only because the server has, such as its port and the lock of the model.

    If the server is killed during a check, the next one needs them at once. ``/dev/null`` takes their numbers:
    objects of the server would otherwise close a new file of the child that has the same number.
    """
    nothing = os.open(os.devnull, os.O_RDWR)
    for number in map(int, os.listdir("/proc/self/fd")):
        if number > 2 and number not in {nothing, *needed}:
            os.dup2(nothing, number, inheritable=False)


def _lead_own_group(pid: int) -> None:
    """Make the probe child (``0`` for the caller) the leader of its own process group."""
    try:
        os.setpgid(pid, pid)
    except OSError:
        pass  # Already done by the other side of the fork, or the child has gone.


def _signal_and_reap(pid: int, budget: float) -> None:
    # The whole group: a command the probe started must not outlive the probe.
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + max(0.0, budget)
    while True:
        try:
            got, _status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            return
        if got == pid:
            return
        if time.monotonic() >= deadline:
            return
        time.sleep(0.01)


class HealthService:
    def __init__(self, settings: ValidatedSettings, readiness_probe: ReadinessProbe) -> None:
        self._settings = settings
        self._probe = readiness_probe
        self._dependencies = ReadinessDependencies()
        if isinstance(readiness_probe, DependencyProbe):
            readiness_probe.prepare()
        self._supervisor = _ProbeSupervisor(readiness_probe)

    @property
    def configured_dependencies(self) -> tuple[DependencyName, ...]:
        """What readiness requires: the database and schema, plus what mounted features named."""
        return self._dependencies.required()

    def require(self, *, model_socket: Path | None = None, docker: bool = False) -> None:
        """A mounted feature names a dependency it uses; readiness requires it from now on.

        Call it while mounting, before the server starts. The default probe is
        replaced, so its child checks the dependency too. Any other probe is
        kept and must report the dependency itself.
        """
        current = self._dependencies
        if model_socket is not None and current.model_socket not in (None, model_socket):
            raise ValueError("readiness_model_socket_conflict")
        wanted = ReadinessDependencies(
            model_socket=current.model_socket if model_socket is None else model_socket,
            docker=current.docker or docker,
        )
        if wanted == current:
            return
        self._dependencies = wanted
        if isinstance(self._probe, DependencyProbe):
            self._probe = replace(self._probe, dependencies=wanted)
            self._supervisor.replace(self._probe)

    def liveness(self) -> Liveness:
        body = Liveness(
            schema_version=1,
            status="live",
            version=package_version(),
            profile=self._settings.profile,
        )
        self._reject_secret_bearing(body.model_dump_json())
        return body

    def readiness(self, deadline: datetime) -> Readiness:
        if deadline.tzinfo is None or deadline.utcoffset() is None:
            raise ProfileRejected("invalid_deadline", "deadline must be timezone-aware")
        remaining = (deadline.astimezone(timezone.utc) - datetime.now(timezone.utc)).total_seconds()
        if remaining <= 0:
            return self._bounded_not_ready("deadline_exceeded")
        observed = self._supervisor.run(deadline, remaining)
        if observed == "deadline":
            return self._bounded_not_ready("deadline_exceeded")
        if observed == "busy":
            return self._bounded_not_ready("probe_busy")
        if not isinstance(observed, ProbeObservation):
            return self._bounded_not_ready("probe_failed")
        checks = _public_checks(observed, self._dependencies.required())
        if checks is None:
            return self._bounded_not_ready("probe_failed")
        body = Readiness(schema_version=1, status=_overall(checks), checks=checks)
        self._reject_secret_bearing(body.model_dump_json())
        return body

    def shutdown(self) -> None:
        self._supervisor.shutdown()

    def _bounded_not_ready(self, reason: PublicReason) -> Readiness:
        """No usable observation within the bound: every required dependency reports why."""
        required = self._dependencies.required()
        checks = [
            DependencyCheck(name=name, status="unavailable", reason=reason) if name in required else _not_enabled(name)
            for name in _PROBED
        ]
        body = Readiness(schema_version=1, status="not_ready", checks=[*checks, _executor()])
        self._reject_secret_bearing(body.model_dump_json())
        return body

    def _reject_secret_bearing(self, payload: str) -> None:
        for secret in self._settings.secret_material():
            if secret and secret in payload:
                raise SecretBearingOutputRejected()


def _executor() -> DependencyCheck:
    # No worker yet (plan 2.3): never ready, never blocking.
    return DependencyCheck(name="executor", status="not_configured", reason="not_implemented")


def _not_enabled(name: DependencyName) -> DependencyCheck:
    return DependencyCheck(name=name, status="not_configured", reason="not_enabled")


def _public_checks(observation: ProbeObservation, required: tuple[DependencyName, ...]) -> list[DependencyCheck] | None:
    """One public check per dependency, or ``None`` for an observation that cannot be used.

    A missing or repeated database check, or a repeated check for another
    required dependency, discards the observation. A required dependency the
    probe did not report was not probed; one it reported as not configured is
    a probe failure. Claims about unused dependencies and the executor are ignored.
    """
    found: dict[str, list[ProbeCheck]] = {}
    for check in observation.checks:
        found.setdefault(check.name, []).append(check)
    if len(found.get("database", [])) != 1 or any(len(found.get(name, [])) > 1 for name in required):
        return None
    checks: list[DependencyCheck] = []
    for name in _PROBED:
        reported = found.get(name, [])
        if name not in required:
            checks.append(_not_enabled(name))
        elif not reported:
            checks.append(DependencyCheck(name=name, status="unavailable", reason="not_probed"))
        elif reported[0].status == "not_configured":
            checks.append(DependencyCheck(name=name, status="unavailable", reason="probe_failed"))
        else:
            reason = _PUBLIC_REASON.get(reported[0].reason, "probe_failed")
            try:
                checks.append(DependencyCheck(name=name, status=reported[0].status, reason=reason))
            except ValidationError:
                return None
    return [*checks, _executor()]


def _overall(checks: list[DependencyCheck]) -> ReadinessState:
    states = {check.status for check in checks if check.status != "not_configured"}
    if not states or "unavailable" in states:
        return "not_ready"
    if "degraded" in states:
        return "degraded"
    return "ready"


def _remaining(deadline: datetime) -> float:
    return (deadline - datetime.now(timezone.utc)).total_seconds()


@dataclass(frozen=True)
class DependencyProbe:
    """The default probe: the database, its schema revision and what the server uses.

    It reads ``PANESTRIA_DATABASE_URL``, as the servers and the CLI do. Nothing
    it reads (the URL, the socket path, Docker's output) is copied into a result.
    """

    dependencies: ReadinessDependencies = field(default_factory=ReadinessDependencies)

    def prepare(self) -> None:
        """Import the driver and read the packaged revisions before the fork, so the child need not."""
        try:
            import psycopg  # noqa: F401

            from panestria.assets import migrations
            from panestria.schema_revision import packaged_revisions

            packaged_revisions(migrations())
        except Exception:
            # The child tries again; if that fails too, it reports the schema check as probe_failed.
            return

    def __call__(self, deadline: datetime) -> ProbeObservation:
        checks = list(_database_and_schema(deadline))
        if self.dependencies.model_socket is not None:
            checks.append(_model_socket(self.dependencies.model_socket, deadline))
        if self.dependencies.docker:
            checks.append(_docker(deadline))
        return ProbeObservation(checks=checks)


def _database_and_schema(deadline: datetime) -> tuple[ProbeCheck, ProbeCheck]:
    """Open PostgreSQL when a URL is configured and compare its revision with the packaged head."""
    unread = ProbeCheck(name="schema", status="unavailable", reason="not_probed")
    database = ProbeCheck(name="database", status="ready", reason="ready")  # Reported once it has answered.
    remaining = _remaining(deadline)
    url = os.environ.get("PANESTRIA_DATABASE_URL", "").strip()
    if url == "":
        return ProbeCheck(name="database", status="unavailable", reason="not_probed"), unread
    if remaining <= 0:
        return ProbeCheck(name="database", status="unavailable", reason="deadline_exceeded"), unread
    try:
        import psycopg

        with psycopg.connect(
            url,
            connect_timeout=max(1, int(remaining)),
            autocommit=True,
            # Killing this child does not end its query, so PostgreSQL has to give up on time as well.
            options=f"-c statement_timeout={max(1, int(remaining * 1000))}",
        ) as connection:
            try:
                row = connection.execute("SELECT version_num FROM alembic_version").fetchone()
            except psycopg.errors.UndefinedTable:
                row = None  # Never migrated.
            except psycopg.errors.QueryCanceled:  # It waited too long, for example for a lock.
                return database, ProbeCheck(name="schema", status="unavailable", reason="deadline_exceeded")
            except psycopg.ProgrammingError:  # Refused, for example without permission to read the table.
                return database, ProbeCheck(name="schema", status="unavailable", reason="probe_failed")
    except Exception:
        return ProbeCheck(name="database", status="unavailable", reason="database_unavailable"), unread
    try:
        from panestria.assets import migrations
        from panestria.schema_revision import packaged_revisions, schema_position

        position = schema_position(packaged_revisions(migrations()), None if row is None else str(row[0]))
    except Exception:
        return database, ProbeCheck(name="schema", status="unavailable", reason="probe_failed")
    if position == "current":
        return database, ProbeCheck(name="schema", status="ready", reason="ready")
    if position == "newer":
        return database, ProbeCheck(name="schema", status="unavailable", reason="database_schema_newer_than_package")
    return database, ProbeCheck(name="schema", status="unavailable", reason="database_schema_behind_package")


def _model_socket(path: Path, deadline: datetime) -> ProbeCheck:
    """The model's bridge creates its socket only once the model answers; it must accept a connection."""
    remaining = _remaining(deadline)
    if remaining <= 0:
        return ProbeCheck(name="model", status="unavailable", reason="deadline_exceeded")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(remaining)
            client.connect(str(path))
    except OSError:
        return ProbeCheck(name="model", status="unavailable", reason="model_unavailable")
    return ProbeCheck(name="model", status="ready", reason="ready")


def _docker(deadline: datetime) -> ProbeCheck:
    """Build drives the ``docker`` CLI, so its daemon must answer. The output is discarded."""
    remaining = _remaining(deadline)
    if remaining <= 0:
        return ProbeCheck(name="docker", status="unavailable", reason="deadline_exceeded")
    try:
        completed = subprocess.run(
            ["docker", "version", "--format", "{{.Server.Version}}"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=remaining,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return ProbeCheck(name="docker", status="unavailable", reason="deadline_exceeded")
    except OSError:
        return ProbeCheck(name="docker", status="unavailable", reason="docker_unavailable")
    if completed.returncode != 0:
        return ProbeCheck(name="docker", status="unavailable", reason="docker_unavailable")
    return ProbeCheck(name="docker", status="ready", reason="ready")


default_readiness_probe = DependencyProbe()


def secret_rejection_body(correlation_id: str) -> ErrorBody:
    return ErrorBody(
        code="secret_bearing_output_rejected",
        message="response rejected because it contained configured secret material",
        correlation_id=correlation_id,
        retryable=False,
    )
