"""Shared parts of the benchmark: results, disposable containers and CPU counters."""

from __future__ import annotations

import json
import os
import platform
import re
import shlex
import statistics
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import yaml

ROOT = Path(__file__).resolve().parents[2]
SYSTEM_SLICE = Path("/sys/fs/cgroup/system.slice")
TICKS = os.sysconf("SC_CLK_TCK")


class CannotMeasure(Exception):
    """This machine lacks something the benchmark needs."""


@dataclass
class Report:
    """The measures in the order they were taken. The value of a measure is the median of its samples."""

    results: list[dict[str, Any]] = field(default_factory=list)

    def add(self, name: str, title: str, unit: str, samples: list[float], **detail: float) -> None:
        result = {
            "name": name,
            "title": title,
            "unit": unit,
            "value": round(statistics.median(samples), 3),
            "lowest": round(min(samples), 3),
            "highest": round(max(samples), 3),
            "samples": len(samples),
            "detail": {key: round(value, 3) for key, value in detail.items()},
        }
        self.results.append(result)
        print(row(result), flush=True)


def row(result: dict[str, Any], earlier: dict[str, Any] | None = None) -> str:
    """One line of the table: the median, the range and, if there is one, the change from an earlier run."""
    text = f"{result['title']:<62} {result['value']:>9.4g} {result['unit']:<16}"
    text += f" {result['lowest']:.4g} to {result['highest']:.4g}"
    if earlier is not None:
        text += f"   was {earlier['value']:.4g}"
        if earlier["value"]:
            text += f" ({(result['value'] / earlier['value'] - 1) * 100:+.0f}%)"
    if result["detail"]:
        text += "   " + ", ".join(f"{key.replace('_', ' ')} {value:.4g}" for key, value in result["detail"].items())
    return text


def timed(rounds: int, action: Callable[..., object], *arguments: object, **options: object) -> list[float]:
    """Milliseconds that each round of ``action(*arguments, **options)`` takes."""
    samples = []
    for _ in range(rounds):
        began = time.perf_counter()
        action(*arguments, **options)
        samples.append((time.perf_counter() - began) * 1000)
    return samples


def output(*command: str) -> str:
    """The output of a command that has to succeed."""
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode:
        raise CannotMeasure(f"{' '.join(command[:3])} failed: {result.stderr.strip()[-300:]}")
    return result.stdout.strip()


def machine() -> dict[str, Any]:
    """What a reader needs to judge the numbers. It holds no user, host or folder name."""
    model = re.search(r"^model name\s*: (.+)$", Path("/proc/cpuinfo").read_text(), re.M)
    memory = re.search(r"^MemTotal:\s+(\d+)", Path("/proc/meminfo").read_text(), re.M)
    return {
        "processor": model[1] if model else platform.machine(),
        "threads": os.cpu_count(),
        "memory_gib": round(int(memory[1]) / 2**20, 1) if memory else None,
        "kernel": platform.release(),
        "python": platform.python_version(),
        "docker": output("docker", "version", "--format", "{{.Server.Version}}"),
    }


@contextmanager
def steady_clock() -> Iterator[None]:
    """Keep one processor thread in six busy, and at least one.

    An idle laptop slows its processor down between short pieces of work, which then take up to twice as long.
    """
    command = ["setpriv", "--pdeathsig", "TERM", "sha256sum", "/dev/zero"]
    busy = [subprocess.Popen(command) for _ in range(max(1, (os.cpu_count() or 1) // 6))]
    try:
        yield
    finally:
        for process in busy:
            process.kill()
            process.wait()


def compose_database() -> dict[str, Any]:
    """The database service of compose.yaml: its pinned image, settings and health check."""
    service: dict[str, Any] = yaml.safe_load((ROOT / "compose.yaml").read_text())["services"]["postgres"]
    return service


def run_arguments(service: dict[str, Any]) -> list[str]:
    """The end of a ``docker run`` that starts ``service``: its environment, image and command."""
    command = service.get("command", [])
    environment = [f"--env={key}={value}" for key, value in service["environment"].items()]
    return [*environment, service["image"], *(shlex.split(command) if isinstance(command, str) else command)]


@contextmanager
def container(*arguments: str, purpose: str) -> Iterator[str]:
    """A container of our own, removed with its volumes at the end. Nothing is downloaded. Yields its full ID."""
    name = f"panestria-perf-{purpose}-{uuid4().hex[:12]}"
    try:
        yield output(
            *("docker", "run", "--detach", "--pull", "never", "--name", name),
            *("--label", "panestria.purpose=perf", *arguments),
        )
    finally:
        subprocess.run(["docker", "rm", "--force", "--volumes", name], capture_output=True, check=False)


@dataclass(frozen=True)
class Database:
    """A disposable PostgreSQL with every migration applied."""

    identity: str
    url: str

    def sessions(self, connection: psycopg.Connection[Any]) -> int:
        """Connections that were opened to this database so far."""
        connection.execute("SELECT pg_stat_clear_snapshot()")
        found = connection.execute("SELECT sessions FROM pg_stat_database WHERE datname=current_database()").fetchone()
        assert found is not None
        return int(found[0])

    def cpu_seconds(self) -> float:
        """CPU time of PostgreSQL and of Docker's port proxy, through which every connection runs."""
        port = self.url.rsplit(":", 1)[1].split("/")[0]
        proxies = [pid for pid in processes() if f"-host-port {port} " in command_line(pid)]
        return container_cpu_seconds(self.identity) + sum(map(process_cpu_seconds, proxies))


@contextmanager
def database() -> Iterator[Database]:
    service = compose_database()
    user, password, name = (service["environment"][f"POSTGRES_{key}"] for key in ("USER", "PASSWORD", "DB"))
    with container("--publish", "127.0.0.1::5432", *run_arguments(service), purpose="database") as identity:
        port = output("docker", "port", identity, "5432/tcp").splitlines()[0].rsplit(":", 1)[1]
        url = f"postgresql://{user}:{password}@127.0.0.1:{port}/{name}"
        deadline = time.monotonic() + 60
        while True:
            try:
                psycopg.connect(url, connect_timeout=1).close()
                break
            except psycopg.OperationalError:
                if time.monotonic() > deadline:
                    raise CannotMeasure("the disposable database did not start") from None
                time.sleep(0.2)
        subprocess.run([panestria(), "db", "upgrade"], env={**os.environ, "PANESTRIA_DATABASE_URL": url}, check=True)
        yield Database(identity, url)


def panestria() -> str:
    """The command of the environment that runs this benchmark."""
    return str(Path(sys.executable).with_name("panestria"))


def processes() -> list[int]:
    return [int(entry.name) for entry in Path("/proc").iterdir() if entry.name.isdigit()]


def command_line(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
    except OSError:
        return ""  # It has ended.


def process_cpu_seconds(pid: int) -> float:
    """CPU time of a process and of its children that have ended."""
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return sum(map(int, fields[11:15])) / TICKS


def cgroup_cpu_seconds(folder: Path) -> float:
    usage = re.search(r"^usage_usec (\d+)", (folder / "cpu.stat").read_text(), re.M)
    assert usage is not None
    return int(usage[1]) / 1e6


def container_cpu_seconds(identity: str) -> float:
    """CPU time of a container, read outside it so that reading costs the container nothing."""
    for folder in (SYSTEM_SLICE / f"docker-{identity}.scope", Path("/sys/fs/cgroup/docker") / identity):
        if folder.is_dir():
            return cgroup_cpu_seconds(folder)
    raise CannotMeasure("the CPU time of a container cannot be read here; it needs Docker on Linux with cgroup v2")


def save(path: Path, body: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body, indent=2) + "\n")
