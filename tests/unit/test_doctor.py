"""`panestria doctor` finds each problem, says what to do, and answers in time. Docker is a small script here."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shlex
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from uuid import uuid4

import pytest
from typer.testing import CliRunner

from panestria import installation
from panestria.brokers.harness.event_parser import CLAUDE_VERSION
from panestria.cli.main import app
from panestria.config_local import LocalApplicationSettings
from panestria.contracts.hardware import HostCapacity
from panestria.inference import runtime
from panestria.ops import database, doctor
from panestria.ops.doctor import Check, examine
from panestria.resources.storage import Capacity

ROOT = Path(__file__).resolve().parents[2]
PASSWORD = "synthetic-password-of-a-test"


def look(name: str) -> Check:
    (check,) = examine([entry for entry in doctor.EVERYTHING if entry[0] == name])
    return check


def docker_info(**changed: object) -> dict[str, object]:
    usual = {"ServerVersion": "29.1.3", "KernelVersion": platform.release(), "SecurityOptions": ["name=seccomp"]}
    return {**usual, **changed}


@pytest.fixture
def programs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The only folder with programs, apart from those of the system. It has a working Docker."""
    folder = tmp_path / "bin"
    folder.mkdir()
    monkeypatch.setenv("PATH", f"{folder}:/usr/bin:/bin")
    fake_docker(folder, f"echo {shlex.quote(json.dumps(docker_info()))}")
    return folder


def fake_docker(folder: Path, info: str, inspect: str = "exit 0") -> None:
    script = f'#!/bin/sh\nif [ "$1" = info ]; then\n{info}\nelse\n{inspect}\nfi\n'
    (folder / "docker").write_text(script)
    (folder / "docker").chmod(0o755)


@pytest.fixture
def installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LocalApplicationSettings:
    """A complete installation with a very small model, for which nothing runs."""
    home = tmp_path / "home"
    local, models = home / "local", home / "models"
    local.mkdir(mode=0o700, parents=True)
    home.chmod(0o700)
    (models / "blobs").mkdir(parents=True)
    parts = [b"settings", b"weights " * 1000]
    for part in parts:
        (models / "blobs" / f"sha256-{hashlib.sha256(part).hexdigest()}").write_bytes(part)
    config, layer = ({"digest": f"sha256:{hashlib.sha256(p).hexdigest()}", "size": len(p)} for p in parts)
    manifest = json.dumps({"config": config, "layers": [layer]}).encode()
    (models / runtime.MODEL_MANIFEST).parent.mkdir(parents=True)
    (models / runtime.MODEL_MANIFEST).write_bytes(manifest)
    monkeypatch.setattr(runtime, "MODEL_DIGEST", hashlib.sha256(manifest).hexdigest())
    settings = LocalApplicationSettings(
        schema_version=1,
        owner_id=uuid4(),
        project_id=uuid4(),
        bind_port=free_port(),
        token_file=local / "local.token",
        model_cache=models,
        runtime_directory=local / "runtime",
    )
    for path, content in (
        (local / "local.token", "synthetic-loopback-token-not-an-api-key"),
        (local / "local.json", settings.model_dump_json()),
        (home / "database.url", f"postgresql://someone:{PASSWORD}@127.0.0.1:1/nothing"),
    ):
        path.write_text(content)
        path.chmod(0o600)
    monkeypatch.setenv("PANESTRIA_HOME", str(home))
    monkeypatch.setattr(doctor, "state_directory", lambda: tmp_path / "state")
    return settings


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def test_the_database_image_is_the_one_of_the_compose_file() -> None:
    assert re.findall(r"image: (\S+)", (ROOT / "compose.yaml").read_text()) == [database.IMAGE]


def test_a_working_docker(programs: Path) -> None:
    check = look("docker")
    assert check.status == "OK" and "as powerful as root" in check.found
    assert look("images").status == "OK"


@pytest.mark.parametrize(
    ("info", "found", "advice"),
    [
        ("echo 'permission denied while trying to connect' >&2; exit 1", "may not use", "usermod -aG docker"),
        ("echo 'Cannot connect to the Docker daemon' >&2; exit 1", "does not run", "systemctl enable --now docker"),
        (docker_info(ServerVersion=""), "does not run", "systemctl enable --now docker"),
        (docker_info(ServerVersion="20.10.24"), "too old", "docs.docker.com/engine/install"),
        (docker_info(SecurityOptions=["name=seccomp", "name=rootless"]), "rootless", "docker context use"),
        (docker_info(KernelVersion="6.6.0-linuxkit"), "virtual machine", "docker context use"),
    ],
)
def test_a_docker_that_cannot_be_used(programs: Path, info: object, found: str, advice: str) -> None:
    fake_docker(programs, info if isinstance(info, str) else f"echo {shlex.quote(json.dumps(info))}")
    check = look("docker")
    assert check.status == "PROBLEM" and found in check.found and advice in check.advice


def test_without_docker(programs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (programs / "docker").unlink()
    monkeypatch.setenv("PATH", str(programs))
    assert "get.docker.com" in look("docker").advice and look("images").status == "PROBLEM"


def test_the_oldest_docker_that_works(programs: Path) -> None:
    fake_docker(programs, f"echo {shlex.quote(json.dumps(docker_info(ServerVersion='25.0.0')))}")
    assert look("docker").status == "OK"


def test_missing_images(programs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_docker(programs, "exit 1", 'case "$*" in *postgres*) exit 1;; esac')
    assert doctor.missing_images() == [database.IMAGE]
    monkeypatch.delenv(installation.DATABASE_URL, raising=False)
    assert "postgres" in look("images").found and "panestria setup" in look("images").advice
    # Somebody with an own database does not need ours.
    monkeypatch.setenv(installation.DATABASE_URL, "postgresql://their:own-database@127.0.0.1/one")
    assert look("images").status == "OK"


def test_ollama(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "OLLAMA_BINARY", tmp_path / "ollama")
    monkeypatch.setattr(runtime, "OLLAMA_LIBRARIES", tmp_path / "lib")
    (tmp_path / "ollama").write_text("")
    assert look("ollama").status == "PROBLEM" and "ollama.com/install.sh" in look("ollama").advice
    (tmp_path / "lib").mkdir()
    assert look("ollama").status == "OK"


def test_the_model(installed: LocalApplicationSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert look("model").status == "OK" and not (tmp_path / "state").exists()  # It leaves no record.
    weights = max((installed.model_cache / "blobs").iterdir(), key=lambda path: path.stat().st_size)
    whole = weights.read_bytes()
    weights.write_bytes(b"W" + whole[1:])
    assert look("model").status == "PROBLEM" and "damaged" in look("model").found
    weights.write_bytes(whole[1:])
    assert "not complete" in look("model").found and "panestria model pull" in look("model").advice
    weights.write_bytes(whole)
    (installed.model_cache / "notes.txt").write_text("")
    assert "more than the model" in look("model").found


def test_a_slow_disk_is_no_problem(installed: LocalApplicationSettings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "ALL_SECONDS", 2.2)
    monkeypatch.setattr(doctor.FileHashes, "of", lambda *_: time.sleep(5))
    check = look("model")
    assert check.status == "OK" and "when it starts" in check.found


@pytest.mark.parametrize(
    ("name", "observed", "enough"),
    [
        ("memory", {"ram_available_gib": 4.4}, False),
        ("memory", {"ram_available_gib": 4.5}, True),  # The number in the advice.
        ("memory", {"ram_available_gib": None}, False),
        ("processor", {"logical_cores": 3}, False),
        ("processor", {"logical_cores": 4}, True),
        ("power", {"on_ac_power": False}, False),
        ("power", {"on_ac_power": None}, True),
    ],
)
def test_the_rules_of_the_admission(
    monkeypatch: pytest.MonkeyPatch, name: str, observed: dict[str, float | None], enough: bool
) -> None:
    good = {"logical_cores": 8, "ram_available_gib": 16.0, "on_ac_power": True}
    monkeypatch.setattr(doctor, "read_host_capacity", lambda: HostCapacity(**{**good, **observed}))
    check = look(name)
    assert (check.status == "OK") is enough and bool(check.advice) is not enough
    # The others see no problem in what is not theirs.
    assert all(look(other).status == "OK" for other in {"memory", "processor", "power"} - {name})


def test_a_full_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "capacity", lambda path: Capacity("OBSERVED", available_bytes=2 * 1024**3 - 1))
    assert look("disk").status == "PROBLEM" and "2 GiB" in look("disk").found


def test_required_mains_power(installed: LocalApplicationSettings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "read_host_capacity", lambda: HostCapacity(on_ac_power=None))
    settings = installed.model_copy(update={"require_ac_power": True})
    installation.settings_file().write_text(settings.model_dump_json())
    assert look("power").status == "PROBLEM" and "require_ac_power" in look("power").advice


def test_a_private_installation(installed: LocalApplicationSettings) -> None:
    assert look("files").status == "OK"


@pytest.mark.parametrize(
    ("name", "mode"),
    [("", 0o770), ("local", 0o750), ("local/local.json", 0o640), ("local/local.token", 0o604), ("database.url", 0o644)],
)
def test_files_that_others_can_use(installed: LocalApplicationSettings, name: str, mode: int) -> None:
    path = installation.folder() / name
    path.chmod(mode)
    check = look("files")
    assert check.status == "PROBLEM" and str(path) in check.found
    command = check.advice.split("`")[1]
    subprocess.run(["sh", "-c", command], check=True)
    assert look("files").status == "OK", command


def test_damaged_files(installed: LocalApplicationSettings) -> None:
    token = installed.token_file.read_text()
    installed.token_file.write_text("short")
    assert "invalid_local_token" in look("files").found
    installed.token_file.unlink()
    assert look("files").status == "PROBLEM"
    installed.token_file.symlink_to("/dev/null")
    assert "is a link" in look("files").found
    installed.token_file.unlink()
    installed.token_file.write_text(token)
    installed.token_file.chmod(0o600)
    installation.settings_file().write_text("{")
    assert "invalid_local_configuration" in look("files").found


def test_a_damaged_address(installed: LocalApplicationSettings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(installation.DATABASE_URL, raising=False)
    for content in ("", "x" * 5000, "\0"):
        installation.database_file().write_text(content)
        result = CliRunner().invoke(app, ["doctor", "--json"])
        checks = {check["name"]: check for check in json.loads(result.stdout)["checks"]}
        assert "no address" in checks["files"]["found"] and f"mv '{installation.database_file()}'" in str(checks)
        assert "refused" in checks["database"]["found"] and "repair the files" in checks["database"]["advice"]


def test_an_empty_address_means_no_database(
    installed: LocalApplicationSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(installation.DATABASE_URL, "")
    assert "is empty" in look("database").found and "unset PANESTRIA_DATABASE_URL" in look("database").advice


@pytest.mark.parametrize(
    ("home", "found"), [("a/folder", "does not begin with /"), ("", "has no home folder")], ids=["relative", "none"]
)
def test_no_place_for_an_installation(monkeypatch: pytest.MonkeyPatch, home: str, found: str) -> None:
    def no_home() -> Path:
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setenv("PANESTRIA_HOME", home)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setattr(Path, "home", no_home)
    for name in ("files", "model", "disk", "database"):
        monkeypatch.delenv(installation.DATABASE_URL, raising=False)
        check = look(name)
        assert check.status == "PROBLEM" and found in check.found and "PANESTRIA_HOME" in check.advice, name
    assert look("memory").status == look("power").status == "OK"  # They need no folder.


def test_a_folder_with_a_name_that_is_too_long(installed: LocalApplicationSettings) -> None:
    deep = installed.model_copy(update={"runtime_directory": installed.runtime_directory / ("x" * 100)})
    installation.settings_file().write_text(deep.model_dump_json())
    assert "too long" in look("files").found


def test_without_an_installation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PANESTRIA_HOME", str(tmp_path / "nothing"))
    monkeypatch.delenv(installation.DATABASE_URL, raising=False)
    monkeypatch.setattr(doctor, "state_directory", lambda: tmp_path / "state")
    for name in ("files", "database"):
        assert look(name).status == "PROBLEM" and "`panestria setup`" in look(name).advice
    assert look("model").status == "PROBLEM"
    assert look("disk").status == "OK"  # Measured where the folder will be.
    # `uv venv` has made the folder, with the umask of Ubuntu. Setup repairs that, so it is no advice of its own.
    (tmp_path / "nothing").mkdir()
    (tmp_path / "nothing").chmod(0o775)
    assert "not set up yet" in look("files").found
    (tmp_path / "nothing").rmdir()
    assert not (tmp_path / "nothing").exists()


class _Health(BaseHTTPRequestHandler):
    body = b"{}"
    seen: list[str] = []

    def do_GET(self) -> None:
        self.seen.append(self.path + str(self.headers))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *_: object) -> None:
        pass


@pytest.fixture
def server(installed: LocalApplicationSettings) -> Iterator[type[_Health]]:
    """Another program of the same user, on the port of the installation."""
    with HTTPServer(("127.0.0.1", installed.bind_port), _Health) as listening:
        thread = threading.Thread(target=listening.serve_forever, daemon=True)
        thread.start()
        yield _Health
        listening.shutdown()
        _Health.body = b"{}"


def test_the_port(installed: LocalApplicationSettings, server: type[_Health], monkeypatch: pytest.MonkeyPatch) -> None:
    check = look("port")
    assert check.status == "PROBLEM" and f"sport = :{installed.bind_port}" in check.advice
    server.body = json.dumps({"schema_version": 1, "status": "live", "version": "1", "profile": "x"}).encode()
    assert look("port") == Check("port", "OK", f"Panestria is running on port {installed.bind_port}")
    # A program of another user can give the same answer.
    monkeypatch.setattr(doctor, "_users_listening", lambda port: {os.getuid() + 1})
    assert look("port").status == "PROBLEM"
    # The other program has not got the token.
    assert server.seen and installed.token_file.read_text() not in "".join(server.seen)


def test_the_memory_of_the_running_model_is_not_missing(
    installed: LocalApplicationSettings, server: type[_Health], monkeypatch: pytest.MonkeyPatch
) -> None:
    little = HostCapacity(logical_cores=8, ram_available_gib=3.0, on_ac_power=True)
    monkeypatch.setattr(doctor, "read_host_capacity", lambda: little)
    assert look("memory").status == "PROBLEM"  # Something else is on the port.
    server.body = json.dumps({"schema_version": 1, "status": "live", "version": "1", "profile": "x"}).encode()
    assert look("memory").status == "OK"


def test_a_free_port_and_one_that_never_answers(installed: LocalApplicationSettings) -> None:
    assert "is free" in look("port").found
    with socket.create_server(("127.0.0.1", installed.bind_port)):
        assert look("port").status == "PROBLEM"
    assert doctor.port_check(None, wanted=installed.bind_port).status == "OK"


def test_claude_code_is_optional_and_is_not_started(programs: Path) -> None:
    assert look("claude").status == "OPTIONAL" and CLAUDE_VERSION in look("claude").advice
    ran = programs / "ran"
    for version, status in (("2.0.0", "OPTIONAL"), (CLAUDE_VERSION, "OK")):
        program = programs / "versions" / version
        program.parent.mkdir(exist_ok=True)
        program.write_text(f"#!/bin/sh\ntouch {ran}\n")
        program.chmod(0o755)
        (programs / "claude").unlink(missing_ok=True)
        (programs / "claude").symlink_to(program)
        assert look("claude").status == status and version in look("claude").found
    package = programs / "node_modules/@anthropic-ai/claude-code"
    package.mkdir(parents=True)
    (package / "package.json").write_text(json.dumps({"version": CLAUDE_VERSION}))
    (package / "cli.js").write_text("")
    (package / "cli.js").chmod(0o755)
    (programs / "claude").unlink()
    (programs / "claude").symlink_to(package / "cli.js")
    assert look("claude").status == "OK"
    assert not ran.exists()


def test_an_error_in_a_check_is_a_problem_without_its_text() -> None:
    def broken() -> Check:
        raise RuntimeError(PASSWORD)

    (check,) = examine([("odd", broken)])
    assert check.status == "PROBLEM" and "RuntimeError" in check.found and PASSWORD not in repr(check)


def test_a_check_that_hangs_delays_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "ALL_SECONDS", 0.2)
    started = time.monotonic()
    checks = examine(
        [("slow", lambda: time.sleep(5) or Check("slow", "OK", "")), ("fast", lambda: Check("fast", "OK", ""))]
    )
    assert [check.status for check in checks] == ["PROBLEM", "OK"] and time.monotonic() - started < 2


def test_the_answer_of_the_command(monkeypatch: pytest.MonkeyPatch) -> None:
    checks = [Check("one", "OK", "fine"), Check("two", "OPTIONAL", "missing", "Run `two`.")]
    monkeypatch.setattr("panestria.cli.doctor.examine", lambda: checks)
    result = CliRunner().invoke(app, ["doctor"])
    assert result.exit_code == 0 and "Ask can run" in result.output
    assert [line.split()[0] for line in result.output.splitlines()[:2]] == ["OK", "OPTIONAL"]
    checks.append(Check("three", "PROBLEM", "broken", "Run `three`."))
    result = CliRunner().invoke(app, ["doctor"])
    assert result.exit_code == 1 and "Run `three`." in result.output and "Problems: 1" in result.output
    result = CliRunner().invoke(app, ["doctor", "--json"])
    body = json.loads(result.output)
    assert result.exit_code == 1 and body["ask_can_run"] is False
    assert [check["status"] for check in body["checks"]] == ["OK", "OPTIONAL", "PROBLEM"]


def test_it_answers_in_time_and_tells_no_secret(installed: LocalApplicationSettings, programs: Path) -> None:
    """Docker, the database and the port accept a connection and then say nothing."""
    hang = f"sleep 60 & echo $! >> {programs}/children; wait"
    fake_docker(programs, hang, hang)
    with socket.create_server(("127.0.0.1", 0)) as silent, socket.create_server(("127.0.0.1", installed.bind_port)):
        address = f"postgresql://someone:{PASSWORD}@127.0.0.1:{silent.getsockname()[1]}/nothing"
        installation.database_file().write_text(address)
        clean = {key: value for key, value in os.environ.items() if key != installation.DATABASE_URL}
        started = time.monotonic()
        result = subprocess.run(
            [sys.executable, "-m", "panestria.cli.main", "doctor"],
            env=clean, capture_output=True, text=True, timeout=60, check=False,
        )  # fmt: skip
    assert time.monotonic() - started < 10
    assert result.returncode == 1 and "Docker does not answer" in result.stdout
    assert "The database does not answer" in result.stdout
    said = result.stdout + result.stderr
    assert PASSWORD not in said and installed.token_file.read_text() not in said and address not in said
    assert "Traceback" not in said
    # And nothing goes on running.
    children = [Path("/proc", pid, "stat") for pid in (programs / "children").read_text().split()]
    assert children and all(not child.exists() or ") Z " in child.read_text() for child in children)
