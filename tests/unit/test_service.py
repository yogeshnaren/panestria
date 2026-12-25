"""``panestria service`` with a systemctl that only writes down what it is asked. No real unit is touched."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from typer.testing import CliRunner

from panestria.cli.main import app
from panestria.ops import service
from panestria.ops.service import ServiceRejected

SCRIPT = Path(sys.executable).parent / "panestria"
FOLDER = "a folder/100%h $HOME ü"  # systemd would replace %h, and $HOME in an argument.

SYSTEMCTL = """#!/bin/sh
echo "$@" >> "$SERVICE_FAKE/calls"
[ -e "$SERVICE_FAKE/no-bus" ] && { echo "Failed to connect to bus: No medium found" >&2; exit 1; }
[ -e "$SERVICE_FAKE/refuse-$2" ] && { echo "Failed to $2 unit: synthetic" >&2; exit 1; }
[ "$2" = show ] && [ "$3" != --property=Version ] && cat "$SERVICE_FAKE/state"
exit 0
"""


class Fake:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        for name, text in (
            ("systemctl", SYSTEMCTL),
            ("loginctl", '#!/bin/sh\ncat "$SERVICE_FAKE/linger"\n'),
            ("journalctl", '#!/bin/sh\necho "$@" > "$SERVICE_FAKE/journal"\nexit 3\n'),
        ):
            (folder / name).write_text(text)
            (folder / name).chmod(0o700)
        (folder / "linger").write_text("no\n")
        self.state()

    def state(self, active: str = "inactive", sub: str = "dead", restarts: int = 0, code: int = 0) -> None:
        text = f"ActiveState={active}\nSubState={sub}\nUnitFileState=enabled\n"
        (self.folder / "state").write_text(text + f"NRestarts={restarts}\nExecMainStatus={code}\n")

    def refuse(self, command: str) -> None:
        (self.folder / f"refuse-{command}").touch()

    def changes(self) -> list[str]:
        """What it was asked to do, without the questions."""
        calls = (self.folder / "calls").read_text().splitlines()
        (self.folder / "calls").unlink()
        return [call.removeprefix("--user ") for call in calls if not call.startswith("--user show")]


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fake:
    commands = tmp_path / "commands"
    commands.mkdir()
    monkeypatch.setenv("PATH", f"{commands}:/usr/bin:/bin")
    monkeypatch.setenv("SERVICE_FAKE", str(commands))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("PANESTRIA_DATABASE_URL", raising=False)
    return Fake(commands)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: Fake) -> Path:
    """The files of an installation, in a folder with difficult characters."""
    home = tmp_path / FOLDER
    for folder in ("local", "models/blobs", "models/manifests"):
        (home / folder).mkdir(parents=True)
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    settings = {
        "schema_version": 1,
        "owner_id": str(uuid4()),
        "project_id": str(uuid4()),
        "bind_port": port,
        "token_file": str(home / "local/token"),
        "model_cache": str(home / "models"),
        "runtime_directory": str(home / "local/runtime"),
    }
    files = {
        "local/local.json": json.dumps(settings),
        "local/token": "synthetic-loopback-token-not-an-api-key",
        "database.url": "postgresql://someone:synthetic-password@127.0.0.1:1/nothing",
    }
    for name, text in files.items():
        (home / name).write_text(text)
        (home / name).chmod(0o600)
    monkeypatch.setenv("PANESTRIA_HOME", str(home))
    return home


def run(*arguments: str) -> tuple[int, dict[str, Any]]:
    result = CliRunner().invoke(app, ["service", *arguments])
    return result.exit_code, json.loads(result.output.splitlines()[-1])


def refused(*arguments: str) -> str:
    code, answer = run(*arguments)
    assert code == 2 and answer.keys() <= {"code", "message"}
    return str(answer["code"])


def settings(text: str, name: str) -> list[str]:
    return [line.partition("=")[2] for line in text.splitlines() if line.startswith(name + "=")]


def words(value: str) -> list[str]:
    """As systemd reads them: quotes, then the doubled signs. It replaces what follows a single one."""
    assert not re.search(r"(?<!%)%(%%)*(?!%)", value), value
    return [word.replace("%%", "%").replace("$$", "$") for word in shlex.split(value)]


def test_install_writes_the_unit_and_starts_it(home: Path, fake: Fake, tmp_path: Path) -> None:
    build = home / "build.json"
    build.touch()
    code, answer = run("install", "--build-config", str(build))
    unit = tmp_path / "home/.config/systemd/user/panestria.service"
    assert code == 0 and answer["status"] == "INSTALLED" and answer["unit"] == str(unit)
    assert "loginctl enable-linger" in answer["notices"][0]
    assert fake.changes() == ["daemon-reload", "enable panestria.service", "restart panestria.service"]
    text = unit.read_text()
    assert words(settings(text, "ExecStart")[0]) == [str(SCRIPT), "serve", "--build-config", str(build)]
    assert "$$HOME" in settings(text, "ExecStart")[0]  # Else systemd puts the variable in.
    assert words(settings(text, "Environment")[0]) == [f"PANESTRIA_HOME={home}"]
    assert "synthetic-password" not in text and "loopback-token" not in text
    assert [path.name for path in unit.parent.iterdir()] == [unit.name]

    # Again without a change it does not interrupt the server, and with one it does.
    fake.state("active", "running")
    assert run("install", "--build-config", str(build))[0] == 0
    assert fake.changes()[-1] == "start panestria.service"
    assert run("install")[0] == 0
    assert fake.changes()[-1] == "restart panestria.service"
    assert words(settings(unit.read_text(), "ExecStart")[0]) == [str(SCRIPT), "serve"]

    (fake.folder / "linger").write_text("yes\n")
    assert run("status")[1] == {
        "status": "RUNNING",
        "starts_at_login": True,
        "starts_without_login": True,
        "restarts": 0,
        "last_exit_code": 0,
        "notices": [],
    }
    fake.changes()
    assert run("uninstall") == (0, {"status": "UNINSTALLED"})
    assert fake.changes() == [
        "disable --now panestria.service",
        "daemon-reload",
        "reset-failed panestria.service",
    ]
    assert not unit.exists() and (home / "database.url").exists()
    assert run("uninstall") == run("status") == (0, {"status": "NOT_INSTALLED"})


@pytest.mark.parametrize("what", ["other", "edited", "link", "mask", "empty"])
def test_a_unit_of_somebody_else_stays(home: Path, fake: Fake, what: str) -> None:
    unit = service.unit_file()
    unit.parent.mkdir(parents=True)
    ours = service.unit_text(SCRIPT, home, [])
    elsewhere = unit.with_name("elsewhere")
    elsewhere.write_text(ours)
    if what in {"link", "mask"}:
        unit.symlink_to(elsewhere if what == "link" else "/dev/null")
    else:
        texts = {"other": "[Service]\nExecStart=/bin/true\n", "edited": ours + "# mine\n", "empty": ""}
        unit.write_text(texts[what])
    before = (os.readlink(unit) if unit.is_symlink() else unit.read_text(), elsewhere.read_text())
    for command in ("install", "uninstall", "status"):
        assert refused(command) == "service_file_not_ours"
    assert (os.readlink(unit) if unit.is_symlink() else unit.read_text(), elsewhere.read_text()) == before
    assert fake.changes() == []


def test_the_service_of_another_installation_stays(home: Path, fake: Fake) -> None:
    unit = service.unit_file()
    unit.parent.mkdir(parents=True)
    unit.write_text(service.unit_text(SCRIPT, home.with_name("another"), []))
    before = unit.read_text()
    assert refused("install") == "service_of_another_installation"
    assert unit.read_text() == before and fake.changes() == []


@pytest.mark.parametrize("command", ["daemon-reload", "enable", "restart"])
def test_a_refused_install_leaves_everything_as_it_was(home: Path, fake: Fake, command: str) -> None:
    fake.refuse(command)
    code, answer = run("install")
    assert code == 2 and answer == {"code": "systemd_refused", "message": f"Failed to {command} unit: synthetic"}
    assert not service.unit_file().exists() and "disable --now panestria.service" in fake.changes()

    (fake.folder / f"refuse-{command}").unlink()
    assert run("install")[0] == 0
    before = service.unit_file().read_text()
    fake.refuse(command)
    (home / "build.json").touch()
    assert refused("install", "--build-config", str(home / "build.json")) == "systemd_refused"
    assert service.unit_file().read_text() == before
    assert list(service.unit_file().parent.iterdir()) == [service.unit_file()]


def test_it_does_not_start_beside_a_server_in_a_terminal(home: Path, fake: Fake) -> None:
    port = json.loads((home / "local/local.json").read_text())["bind_port"]
    with socket.create_server(("127.0.0.1", port)):
        assert refused("install") == "server_already_running"
        assert not service.unit_file().exists() and fake.changes() == []
        # The service itself may use it.
        fake.state("active", "running")
        assert run("install")[0] == 0


def test_the_address_has_to_be_stored(home: Path, fake: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    """The unit cannot see the environment of the terminal, and never gets a password from there."""
    file = home / "database.url"
    address = file.read_text()
    file.chmod(0o644)
    assert refused("install") == "database_address_not_stored"
    file.unlink()
    monkeypatch.setenv("PANESTRIA_DATABASE_URL", address)
    assert refused("install") == "database_address_not_stored"
    assert not service.unit_file().exists()
    (home / "local/local.json").unlink()
    assert refused("install") == "setup_required"
    monkeypatch.setenv("PANESTRIA_HOME", "relative")
    assert refused("install") == "panestria_home_must_be_absolute"


@pytest.mark.parametrize("missing", ["program", "bus"])
@pytest.mark.parametrize("command", ["install", "uninstall", "status"])
def test_a_computer_without_systemd_gets_one_sentence(home: Path, fake: Fake, missing: str, command: str) -> None:
    if missing == "program":
        os.environ["PATH"] = str(fake.folder)  # monkeypatch restores it.
        (fake.folder / "systemctl").unlink()
    else:
        (fake.folder / "no-bus").touch()
    code, answer = run(command)
    assert code == 2 and answer["code"] == "systemd_unavailable"
    assert "`panestria serve`" in answer["message"] and answer["message"].count(".") == 1
    assert not service.unit_file().exists()


def test_status_says_what_happens(home: Path, fake: Fake) -> None:
    run("install")
    expected = {
        ("activating", "auto-restart"): "RESTARTING",
        ("activating", "start-pre"): "RESTARTING",  # The longer part of the pause.
        ("deactivating", "stop-sigterm"): "STOPPING",
        ("inactive", "dead"): "STOPPED",
        ("failed", "failed"): "FAILED",
    }
    fake.state("activating", "start")
    assert run("status")[1]["status"] == "STARTING"
    for (active, sub), status in expected.items():
        fake.state(active, sub, restarts=9, code=2)
        answer = run("status")[1]
        assert (answer["status"], answer["restarts"], answer["last_exit_code"]) == (status, 9, 2)
        assert ("reset-failed" in answer["notices"][0]) == (status == "FAILED")


def test_logs_are_those_of_the_journal(fake: Fake) -> None:
    result = CliRunner().invoke(app, ["service", "logs", "--lines", "7", "--follow"])
    assert result.exit_code == 3  # What journalctl answered.
    asked = (fake.folder / "journal").read_text().split()
    assert asked == ["--user", "--unit=panestria.service", "--lines=7", "--no-pager", "--follow"]


@pytest.mark.parametrize(
    ("restarts", "more"), [("", 0), ("0", 0), ("1", 0), ("2", 5), ("3", 15), ("4", 35), ("5", 55), ("900", 55)]
)
def test_the_pause_grows(fake: Fake, restarts: str, more: int) -> None:
    """The shell command of the unit, as systemd runs it. ``RestartSec`` adds 5 seconds."""
    (fake.folder / "state").write_text(restarts + "\n")
    (fake.folder / "sleep").write_text('#!/bin/sh\necho "$@" > "$SERVICE_FAKE/slept"\n')
    (fake.folder / "sleep").chmod(0o700)
    before = settings(service.unit_text(SCRIPT, Path("/"), []), "ExecStartPre")[0]
    assert before.startswith("-/")  # Its failure does not prevent the start.
    subprocess.run(words(before[1:]), check=False, timeout=10)
    slept = fake.folder / "slept"
    assert (int(slept.read_text()) if slept.exists() else 0) == more


def test_the_unit_restarts_with_a_limit_and_stops_the_server_first() -> None:
    """What only a running systemd shows, so that nobody loses it by accident. See docs/user/RUN-AS-A-SERVICE.md."""
    text = service.unit_text(SCRIPT, Path("/"), [])
    expected = {
        "Restart": "on-failure",
        "StartLimitBurst": "10",
        "StartLimitIntervalSec": "30min",
        "KillMode": "mixed",
        "WantedBy": "default.target",
        "UMask": "0077",
        "NoNewPrivileges": "yes",
    }
    assert {name: settings(text, name) for name in expected} == {name: [value] for name, value in expected.items()}
    # Uvicorn waits 5 seconds for open requests, and then two commands of Docker may take 30 seconds each.
    assert int(settings(text, "TimeoutStopSec")[0]) > 65


@pytest.fixture
def link(tmp_path: Path) -> Iterator[Path]:
    """``~/.local/bin/panestria``, as an installed release has it."""
    link = tmp_path / "home/.local/bin/panestria"
    link.parent.mkdir(parents=True)
    yield link


def install_with(program: Path | str, *before: str, path: Path | None = None) -> str:
    """In a process of its own, started as the owner does. Returns the program of the unit."""
    environment = dict(os.environ)
    if path is not None:
        environment["PATH"] = f"{path}:{environment['PATH']}"
    command = [*before, str(program), "service", "install"]
    done = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    return words(settings(service.unit_file().read_text(), "ExecStart")[0])[0]


def test_an_upgrade_changes_what_the_unit_starts(home: Path, fake: Fake, link: Path) -> None:
    link.symlink_to(SCRIPT)
    # Found by its name, by its path when a new login is needed to find it, or by the path of its version.
    assert install_with("panestria", path=link.parent) == str(link)
    assert install_with(link) == str(link)
    assert install_with(SCRIPT, path=link.parent) == str(link)

    newer = link.with_name("newer")
    newer.write_text('#!/bin/sh\necho "the new version: $@"\n')
    newer.chmod(0o700)
    link.unlink()
    link.symlink_to(newer)
    command = words(settings(service.unit_file().read_text(), "ExecStart")[0])
    assert subprocess.check_output(command, text=True) == "the new version: serve\n"


def test_another_program_names_itself(home: Path, fake: Fake, link: Path) -> None:
    # Without a link, as `uv run panestria` or an active virtual environment finds it.
    assert install_with("panestria", path=SCRIPT.parent) == str(SCRIPT)
    assert install_with(SCRIPT) == str(SCRIPT)
    # The link of the owner leads to another version than the one that runs.
    link.symlink_to("/bin/true")
    assert install_with(SCRIPT, path=link.parent) == str(SCRIPT)


def test_a_path_that_systemd_cannot_name_is_refused(tmp_path: Path) -> None:
    for name in ('quote"', "quote'", "back\\slash", "new\nline"):
        with pytest.raises(ServiceRejected, match="^service_path_unsupported$"):
            service.unit_text(tmp_path / name / "panestria", Path("/"), [])
    with pytest.raises(ServiceRejected, match="^service_path_unsupported$"):
        service.unit_text(SCRIPT, tmp_path / "new\nline", [])


@pytest.mark.skipif(shutil.which("systemd-analyze") is None, reason="systemd is not installed")
def test_systemd_understands_the_unit(tmp_path: Path) -> None:
    """Also the names of difficult folders. It reads the file only and asks no running systemd."""
    program = tmp_path / FOLDER / "panestria"
    program.parent.mkdir(parents=True)
    shutil.copy("/bin/true", program)
    unit = tmp_path / "panestria.service"
    unit.write_text(service.unit_text(program, tmp_path / 'x"y\\z' / FOLDER, ["--build-config", f"{program}.json"]))
    # Its own home and runtime folder, so nothing of this computer is read.
    environment = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "XDG_RUNTIME_DIR": str(tmp_path)}

    def verify() -> tuple[int, str]:
        command = ["systemd-analyze", "--user", "verify", "--man=no", str(unit)]
        done = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=60, check=False)
        return done.returncode, done.stderr

    assert verify() == (0, "")
    program.unlink()  # It has found exactly this one.
    code, told = verify()
    assert code != 0 and f"{program} is not executable" in told
