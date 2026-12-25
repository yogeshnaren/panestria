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
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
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
cd "$SERVICE_FAKE"
echo "$@" >> calls
[ -e no-bus ] && { echo "Failed to connect to bus: No medium found" >&2; exit 1; }
[ -e during-$2 ] && . ./during-$2
[ -e refuse-$2 ] && { echo "Failed to $2 unit: synthetic" >&2; exit 1; }
case $2 in
show) cat state;;
stop) cp stopped state; rm -f restarted; while [ -e listening ]; do sleep 0.01; done;;
restart) cp started state; touch restarted;;
esac
exit 0
"""


class Fake:
    """The states are those that systemd 249 has shown for a real unit."""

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
        self.state(file="")
        self.state(when="stopped")
        self.state("active", "running", when="started")

    def state(
        self,
        active: str = "inactive",
        sub: str = "dead",
        restarts: int = 0,
        ended: tuple[int, int] = (0, 0),
        file: Path | str | None = None,
        when: str = "state",
        process: int | None = None,
    ) -> None:
        """Now, or after the next start (``started``). ``ended``: ExecMainCode and ExecMainStatus."""
        process = process or (os.getpid() if active == "active" else 0)  # The server is a thread of the test.
        file = service.unit_file() if file is None else file
        text = f"ActiveState={active}\nSubState={sub}\nUnitFileState=enabled\nFragmentPath={file}\n"
        text += f"NRestarts={restarts}\nMainPID={process}\nExecMainCode={ended[0]}\nExecMainStatus={ended[1]}\n"
        (self.folder / when).write_text(text)

    def meanwhile(self, command: str, shell: str) -> None:
        """What somebody else does while systemd works on this command."""
        (self.folder / f"during-{command}").write_text(shell + "\n")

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
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")  # Nothing here may ask it.
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("PANESTRIA_DATABASE_URL", raising=False)
    return Fake(commands)


class Quiet(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: Fake) -> Iterator[Path]:
    """The files of an installation, in a folder with difficult characters. Its server answers once it is started."""
    home = tmp_path / FOLDER
    for folder in ("local", "models/blobs", "models/manifests"):
        (home / folder).mkdir(parents=True)
    reserved = socket.socket()  # Nobody else gets the port, and nobody can connect yet.
    reserved.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    reserved.bind(("127.0.0.1", 0))
    address = reserved.getsockname()
    settings = {
        "schema_version": 1,
        "owner_id": str(uuid4()),
        "project_id": str(uuid4()),
        "bind_port": address[1],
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

    started, listening, over = fake.folder / "restarted", fake.folder / "listening", threading.Event()

    def serve() -> None:
        while not over.wait(0.01):
            if started.exists():
                with HTTPServer(address, Quiet) as server:
                    server.timeout = 0.02
                    listening.touch()
                    while started.exists() and not over.is_set():
                        server.handle_request()
                listening.unlink()

    thread = threading.Thread(target=serve)
    thread.start()
    yield home
    over.set()
    thread.join()
    reserved.close()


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
    assert code == 0 and answer["status"] == "RUNNING" and answer["unit"] == str(unit)
    assert len(answer["notices"]) == 1 and "loginctl enable-linger" in answer["notices"][0]
    started = ["daemon-reload", *(f"{what} panestria.service" for what in ("enable", "reset-failed", "restart"))]
    assert fake.changes() == started
    text = unit.read_text()
    assert words(settings(text, "ExecStart")[0]) == [str(SCRIPT), "serve", "--build-config", str(build)]
    assert "$$HOME" in settings(text, "ExecStart")[0]  # Else systemd puts the variable in.
    assert words(settings(text, "Environment")[0]) == [f"PANESTRIA_HOME={home}"]
    assert "synthetic-password" not in text and "loopback-token" not in text
    assert [path.name for path in unit.parent.iterdir()] == [unit.name]

    (fake.folder / "linger").write_text("yes\n")
    assert run("status")[1] == {
        "status": "RUNNING",
        "installation": str(home),
        "starts_at_login": True,
        "starts_without_login": True,
        "restarts": 0,
        "last_exit_code": None,
        "notices": [],
    }

    # Again after an upgrade. The unit names a link, so its text is the same, but the program is another one.
    code, answer = run("install")
    assert code == 0 and unit.read_text() == text
    assert fake.changes() == started
    # It says that it has interrupted the server, and that Build is still there.
    assert ["restarted" in notice for notice in answer["notices"]] == [False, True]
    assert str(build) in answer["notices"][0] and "uninstall" in answer["notices"][0]

    assert run("uninstall") == (0, {"status": "UNINSTALLED"})
    assert fake.changes() == [
        "disable --now panestria.service",
        "daemon-reload",
        "reset-failed panestria.service",
    ]
    assert not unit.exists() and (home / "database.url").exists()
    fake.state()
    assert run("uninstall") == run("status") == (0, {"status": "NOT_INSTALLED"})


def written(home: Path, *arguments: str) -> Path:
    """A unit from an earlier install."""
    unit = service.unit_file()
    unit.parent.mkdir(parents=True)
    unit.write_text(service.unit_text(SCRIPT, home, list(arguments)))
    return unit


def test_to_run_without_build_it_is_installed_anew(home: Path, fake: Fake) -> None:
    unit = written(home, "--build-config", "/build.json")
    assert run("uninstall")[0] == 0
    fake.state()
    code, answer = run("install")
    assert code == 0 and "Build" not in str(answer["notices"])
    assert words(settings(unit.read_text(), "ExecStart")[0]) == [str(SCRIPT), "serve"]


def test_a_build_configuration_has_to_be_a_file(home: Path, fake: Fake) -> None:
    assert refused("install", "--build-config", str(home)) == "build_configuration_unavailable"
    assert not service.unit_file().exists()
    # Also the one of the last install. The server could not start again, so it is not stopped.
    text = written(home, "--build-config", str(home / "gone.json")).read_text()
    fake.state("active", "running")
    assert refused("install") == "build_configuration_unavailable"
    assert service.unit_file().read_text() == text and fake.changes() == []


@pytest.mark.parametrize(
    ("now", "status", "exit_code"),
    [
        ({"active": "activating", "sub": "auto-restart", "ended": (1, 2)}, "RESTARTING", 2),
        ({"active": "failed", "sub": "failed", "restarts": 9, "ended": (1, 2)}, "FAILED", 2),
        ({"active": "active", "sub": "running"}, "STARTING", None),
        ({"active": "active", "sub": "running", "process": os.getppid()}, "STARTING", None),
        ({"active": "active", "sub": "running", "process": 1}, "STARTING", None),  # Nobody may look into it.
    ],
)
def test_install_says_so_if_the_server_does_not_run(
    home: Path,
    fake: Fake,
    monkeypatch: pytest.MonkeyPatch,
    now: dict[str, Any],
    status: str,
    exit_code: int | None,
) -> None:
    """It ended at once, or it does not answer, or another process does. The service stays, and systemd tries again."""
    fake.state(**now, when="started")
    monkeypatch.setattr(service, "_ANSWER_SECONDS", 2 if status == "STARTING" else 60)
    if "process" not in now:
        monkeypatch.setattr(Quiet, "handle", lambda self: time.sleep(1.2))
    before = time.monotonic()
    code, answer = run("install")
    assert time.monotonic() - before < 20
    assert (code, answer["status"], answer["last_exit_code"]) == (1, status, exit_code)
    assert "panestria service logs" in answer["notices"][0] and service.unit_file().exists()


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
        code, answer = run(command)
        assert code == 2 and answer["code"] == "service_file_not_ours"
        # Without its file, the server would go on and nothing here would know it.
        assert "disable --now panestria`, then move" in answer["message"]
    assert (os.readlink(unit) if unit.is_symlink() else unit.read_text(), elsewhere.read_text()) == before
    assert fake.changes() == []


SOMEBODY = 'echo "[Service]" > "$HOME/new"; mv "$HOME/new" "$HOME/.config/systemd/user/panestria.service"'


@pytest.mark.parametrize("moment", ["uninstall", "first install", "next install"])
def test_a_file_that_somebody_writes_meanwhile_stays(home: Path, fake: Fake, moment: str) -> None:
    """To stop the server can take two minutes."""
    if moment != "first install":
        written(home)
    if moment == "uninstall":
        fake.meanwhile("disable", SOMEBODY)
        assert refused("uninstall") == "service_file_not_ours"
    else:
        fake.meanwhile("restart", SOMEBODY)
        fake.refuse("restart")
        assert refused("install") == "systemd_refused"
    assert service.unit_file().read_text() == "[Service]\n"


@pytest.mark.parametrize("before", [False, True])
def test_a_file_that_appears_before_the_first_write_stays(
    home: Path, fake: Fake, monkeypatch: pytest.MonkeyPatch, before: bool
) -> None:
    unit = written(home)
    if not before:
        unit.unlink()
    monkeypatch.setattr(service, "_somebody_listens", lambda origin: bool(unit.write_text("theirs")) and False)
    assert refused("install") == ("service_file_not_ours" if before else "service_file_appeared")
    assert unit.read_text() == "theirs" and [path.name for path in unit.parent.iterdir()] == [unit.name]
    assert fake.changes() == []


@pytest.mark.parametrize("reloaded", [False, True])
def test_a_server_without_its_file_is_not_hidden(home: Path, fake: Fake, reloaded: bool) -> None:
    fake.state("active", "running", file="" if reloaded else None)
    for command in ("install", "uninstall", "status"):
        code, answer = run(command)
        assert code == 2 and answer["code"] == "service_file_missing"
        assert "`systemctl --user stop panestria`" in answer["message"]
    fake.state(file="" if reloaded else None)
    assert run("status") == (0, {"status": "NOT_INSTALLED"})


def test_the_folder_of_systemd_and_of_the_terminal_are_compared(
    home: Path, fake: Fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unit = written(home)
    fake.state("active", "running")
    other = tmp_path / "other"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(other))
    assert service.unit_file() == other / "systemd/user/panestria.service"
    for command in ("install", "uninstall", "status"):
        code, answer = run(command)
        assert code == 2 and answer["code"] == "service_file_elsewhere"
        assert str(unit) in answer["message"] and "XDG_CONFIG_HOME" in answer["message"]
    assert not other.exists() and fake.changes() == []
    # Another name of the same folder is no difference, and systemd ignores a relative one.
    other.symlink_to(tmp_path / "home/.config")
    assert run("status")[1]["status"] == "RUNNING"
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative")
    assert run("status")[1]["status"] == "RUNNING"


def test_the_service_of_another_installation_stays(home: Path, fake: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    other = home.with_name("an\"other's \\ $$HOME 100%h")
    unit = written(other)
    before = unit.read_text()
    for command in ("install", "uninstall"):
        code, answer = run(command)
        assert code == 2 and answer["code"] == "service_of_another_installation"
    assert unit.read_text() == before and fake.changes() == []
    assert run("status")[1]["installation"] == str(other)
    # The command in the message removes it.
    advice = shlex.split(answer["message"].partition("`")[2].rpartition("`")[0])
    assert advice[1:] == ["panestria", "service", "uninstall"]
    monkeypatch.setenv(*advice[0].split("=", 1))
    assert run("uninstall") == (0, {"status": "UNINSTALLED"}) and not unit.exists()


def test_a_terminal_with_another_character_set_knows_the_unit(
    home: Path, fake: Fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "hömé"))
    unit = written(home)
    fake.state("active", "running")  # Its answer has the name of the file.
    environment = {**os.environ, "LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"}
    command = [SCRIPT, "service", "uninstall"]
    done = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=60, check=False)
    assert json.loads(done.stdout) == {"status": "UNINSTALLED"} and not unit.exists(), done.stderr


@pytest.mark.parametrize("command", ["daemon-reload", "enable", "restart"])
def test_a_refused_install_leaves_everything_as_it_was(home: Path, fake: Fake, command: str) -> None:
    fake.refuse(command)
    code, answer = run("install")
    assert code == 2 and answer == {"code": "systemd_refused", "message": f"Failed to {command} unit: synthetic"}
    assert not service.unit_file().exists()
    # systemd forgets it, too.
    assert fake.changes()[-2:] == ["disable --now panestria.service", "daemon-reload"]

    (fake.folder / f"refuse-{command}").unlink()
    fake.state()
    assert run("install")[0] == 0
    before = service.unit_file().read_text()
    fake.refuse(command)
    (home / "build.json").touch()
    assert refused("install", "--build-config", str(home / "build.json")) == "systemd_refused"
    assert service.unit_file().read_text() == before and fake.changes()[-1] == "daemon-reload"
    assert list(service.unit_file().parent.iterdir()) == [service.unit_file()]


# systemd ends it a little later, and the server lets the port go.
ENDS = """if grep -q deactivating state && [ $(grep -c show calls) -gt 3 ]; then
cp stopped state; rm -f restarted; while [ -e listening ]; do sleep 0.01; done; fi"""


@pytest.mark.parametrize(
    "before", [("inactive", "dead"), ("active", "running"), ("activating", "auto-restart"), ("deactivating", "stop")]
)
def test_it_does_not_start_beside_another_program_on_its_port(home: Path, fake: Fake, before: tuple[str, str]) -> None:
    """It could take the answer of that program for its own. The service stays as it is, and may recover by itself."""
    text = written(home).read_text()
    fake.state(*before, process=os.getppid())
    fake.meanwhile("show", ENDS if before[0] == "deactivating" else "")
    port = json.loads((home / "local/local.json").read_text())["bind_port"]
    with socket.create_server(("127.0.0.1", port)):
        assert refused("install") == "server_already_running"
    assert fake.changes() == [] and service.unit_file().read_text() == text


def listens(fake: Fake) -> None:
    """The server runs already."""
    (fake.folder / "restarted").touch()
    while not (fake.folder / "listening").exists():
        time.sleep(0.01)


def test_install_waits_until_a_service_that_is_stopping_has_ended(home: Path, fake: Fake) -> None:
    written(home)
    listens(fake)
    fake.state("deactivating", "stop-sigterm")
    fake.meanwhile("show", ENDS)
    code, answer = run("install")
    assert (code, answer["status"]) == (0, "RUNNING") and "restarted" not in str(answer["notices"])


@pytest.mark.parametrize("what", ["folder", "file before", "file during", "ctrl+c"])
def test_an_install_that_ends_early_leaves_the_server_running(
    home: Path, fake: Fake, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    """A stop can take two minutes, so somebody may lose patience."""
    unit = written(home)
    listens(fake)
    fake.state("active", "running")
    restart = ["daemon-reload", *(f"{command} panestria.service" for command in ("enable", "reset-failed", "restart"))]
    if what == "folder":
        unit.parent.chmod(0o500)
        try:
            assert refused("install") == "service_file_unavailable"
        finally:
            unit.parent.chmod(0o700)
        assert fake.changes() == []
    elif what == "file before":
        looks = service._somebody_listens
        monkeypatch.setattr(service, "_somebody_listens", lambda origin: bool(unit.write_text("x")) and looks(origin))
        assert refused("install") == "service_file_not_ours"
        assert fake.changes() == []
    elif what == "file during":
        fake.meanwhile("restart", SOMEBODY)
        assert refused("install") == "service_file_not_ours"
        assert fake.changes() == restart
    else:
        for command in ("stop", "restart"):
            fake.meanwhile(command, "kill -INT $PPID")
        done = subprocess.run([SCRIPT, "service", "install"], capture_output=True, timeout=60, check=False)
        assert done.returncode != 0 and unit.exists()
        # systemd finishes a restart by itself, but after a stop nobody would start it again.
        assert fake.changes() == restart


def test_whose_port_it_is() -> None:
    ours, other = str(os.getpid()), str(os.getppid())
    with socket.create_server(("127.0.0.1", 0)) as server:
        origin = f"http://127.0.0.1:{server.getsockname()[1]}"
        assert service._has_port(ours, origin) and not service._has_port(other, origin)
        # It has ended, or it does not let us look into it.
        assert not service._has_port("0", origin) and not service._has_port("1", origin)
        with socket.create_connection(server.getsockname()), server.accept()[0]:
            server.close()  # The connection that is left has the same port.
            assert not service._has_port(ours, origin)


def test_whose_port_it_is_with_ipv6() -> None:
    try:
        server = socket.create_server(("::1", 0), family=socket.AF_INET6)
    except OSError:
        pytest.skip("no IPv6 here")
    with server:
        port = server.getsockname()[1]
        assert service._has_port(str(os.getpid()), f"http://[::1]:{port}")
        assert not service._has_port(str(os.getppid()), f"http://[::1]:{port}")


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
    assert refused("install") == refused("uninstall") == "panestria_home_must_be_absolute"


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


@pytest.mark.parametrize(
    ("active", "sub", "restarts", "ended", "status", "exit_code"),
    [
        ("activating", "start", 0, (0, 0), "STARTING", None),
        ("activating", "auto-restart", 0, (1, 2), "RESTARTING", 2),
        ("activating", "start-pre", 1, (0, 0), "RESTARTING", None),  # The longer part of the pause.
        ("activating", "auto-restart", 0, (2, 9), "RESTARTING", None),  # Signal 9, not exit code 9.
        ("deactivating", "stop-sigterm", 0, (0, 0), "STOPPING", None),
        ("inactive", "dead", 0, (2, 15), "STOPPED", None),
        ("inactive", "dead", 0, (1, 0), "STOPPED", 0),
        ("failed", "failed", 10, (1, 2), "FAILED", 2),
    ],
)
def test_status_says_what_happens(
    home: Path,
    fake: Fake,
    active: str,
    sub: str,
    restarts: int,
    ended: tuple[int, int],
    status: str,
    exit_code: int | None,
) -> None:
    written(home)
    fake.state(active, sub, restarts, ended)
    answer = run("status")[1]
    assert (answer["status"], answer["restarts"], answer["last_exit_code"]) == (status, restarts, exit_code)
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


def test_nothing_in_the_unit_changes_by_accident(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Most of it shows only with a running systemd. docs/user/RUN-AS-A-SERVICE.md says why it is so."""
    text = service.unit_text(SCRIPT, Path("/"), [])
    lines = [line.partition("=")[::2] for line in text.splitlines() if "=" in line and line[0] != "#"]
    unit = {name: value for name, value in lines if name not in {"Environment", "ExecStartPre", "ExecStart"}}
    assert unit == {
        "Description": "Panestria on this computer",
        "StartLimitIntervalSec": "30min",
        "StartLimitBurst": "10",
        "Type": "exec",  # With "simple", a program that cannot be started counts as started.
        "Restart": "on-failure",
        "RestartSec": "5",
        "TimeoutStartSec": "2min",  # The pause before the start counts, too.
        "KillMode": "mixed",
        "TimeoutStopSec": "120",
        "UMask": "0077",
        "NoNewPrivileges": "yes",
        "LockPersonality": "yes",
        "RestrictAddressFamilies": "AF_UNIX AF_INET AF_INET6 AF_NETLINK",
        "RestrictNamespaces": "yes",
        "RestrictRealtime": "yes",
        "RestrictSUIDSGID": "yes",
        "SystemCallArchitectures": "native",
        "WantedBy": "default.target",
    }
    # systemctl waits until the server has stopped.
    allowed: list[float] = []

    def no_answer(*_: object, timeout: float, **__: object) -> None:
        allowed.append(timeout)
        raise subprocess.TimeoutExpired("systemctl", timeout)

    monkeypatch.setattr(subprocess, "run", no_answer)
    assert refused("uninstall") == "systemd_no_answer"
    assert allowed == [180] and allowed[0] > int(unit["TimeoutStopSec"])


def test_the_guide_explains_every_refusal() -> None:
    root = Path(__file__).resolve().parents[2]
    source = "".join((root / "src/panestria" / name).read_text() for name in ("ops/service.py", "cli/service.py"))
    codes = set(re.findall(r'ServiceRejected\(\s*"(\w+)"', source))
    guide = (root / "docs/user/RUN-AS-A-SERVICE.md").read_text()
    assert len(codes) > 10 and {code for code in codes if f"| `{code}` |" not in guide} == set()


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
