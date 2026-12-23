"""Start-up of commands and of the server's code, and the cost of the database's health check."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

from common import (
    SYSTEM_SLICE,
    Report,
    cgroup_cpu_seconds,
    compose_database,
    container,
    container_cpu_seconds,
    panestria,
    timed,
)

# What the server loads before it answers: the app and its readiness check.
SERVER_CODE = (
    "import panestria.api.owner\nfrom panestria.api.health import DependencyProbe\nDependencyProbe().prepare()"
)


def measure_commands(report: Report, folder: Path, quick: bool) -> None:
    rounds = 2 if quick else 15
    # Compiled files are kept, as after the first use of an installation.
    environment = {k: v for k, v in os.environ.items() if k != "PYTHONDONTWRITEBYTECODE"}
    environment["PYTHONPYCACHEPREFIX"] = str(folder / "compiled")
    cases = [
        ("version", "panestria version", [panestria(), "version"]),
        ("ask_help", "panestria ask --help", [panestria(), "ask", "--help"]),
        ("server_code", "Loading the server's code", [sys.executable, "-c", SERVER_CODE]),
    ]
    quiet = subprocess.DEVNULL
    samples: dict[str, list[float]] = {name: [] for name, _, _ in cases}
    for number in range(rounds + 1):
        for name, _, command in cases:
            taken = timed(1, subprocess.run, command, env=environment, check=True, stdout=quiet, stderr=quiet)
            samples[name] += taken if number else []  # The first round only writes the compiled files.
    for name, title, _ in cases:
        report.add(name, title, "ms", samples[name])


def measure_health_check(report: Report, folder: Path, quick: bool) -> None:
    """CPU of Docker and of an idle database, with the health check of compose.yaml and without one.

    Several equal databases run at a time, because one costs little compared with what else Docker may be doing.
    """
    seconds, copies = (4, 1) if quick else (40, 4)
    service = compose_database()
    check = service.get("healthcheck", {})
    kind, *command = check.get("test", ["NONE"])
    with_check = ["--no-healthcheck"]
    if kind != "NONE":
        with_check = ["--health-cmd", command[0] if kind == "CMD-SHELL" else shlex.join(command)]
        names = {"interval", "timeout", "retries", "start_period", "start_interval"} & set(check)
        with_check += [f"--health-{name.replace('_', '-')}={check[name]}" for name in sorted(names)]
    environment = [f"--env={key}={value}" for key, value in service["environment"].items()]

    def docker_cpu() -> float:
        services = (SYSTEM_SLICE / f"{name}.service" for name in ("docker", "containerd"))
        return sum(cgroup_cpu_seconds(folder) for folder in services if folder.is_dir())

    share = {}
    for name, options in (("without", ["--no-healthcheck"]), ("with", with_check)):
        with ExitStack() as running:
            identities = [
                running.enter_context(container(*options, *environment, service["image"], purpose="health"))
                for _ in range(copies)
            ]
            time.sleep(3 if quick else 12)  # Their start costs CPU of its own.
            began, before = time.monotonic(), docker_cpu() + sum(map(container_cpu_seconds, identities))
            time.sleep(seconds)
            used = docker_cpu() + sum(map(container_cpu_seconds, identities)) - before
            share[name] = used / (time.monotonic() - began) / copies * 100
    cost = max(0.0, share["with"] - share["without"])
    report.add("health_check", "The database's health check", "% of a core", [cost], idle_without_it=share["without"])
