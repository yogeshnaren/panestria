"""``panestria serve`` as a service of the systemd of this user (``systemctl --user``).

The unit names fixed absolute paths and holds no password: the server reads the address of the database from the
installation. Only a unit that this module wrote, and that nobody has changed since, is replaced or removed.
"""

from __future__ import annotations

import hashlib
import os
import shlex
import socket
import subprocess
import sys
import sysconfig
import time
from contextlib import suppress
from pathlib import Path
from shutil import which
from typing import Any
from urllib.parse import urlsplit

import httpx2 as httpx

from panestria.fsutil import make_private_folders

UNIT = "panestria.service"
_FIRST_LINE = '# Written by "panestria service install". Change it with "systemctl --user edit panestria". sha256:'
_STOP_SECONDS = 120
_ANSWER_SECONDS = 20
_NO_SYSTEMD = (
    "There is no systemd for your user here (for example in a container, or in WSL without systemd), "
    "so Panestria cannot run as a service; start it with `panestria serve`."
)
_FAILED = (
    "It failed too often and is not started again. See `panestria service logs`, then run "
    "`systemctl --user reset-failed panestria` and `systemctl --user start panestria`."
)
_NO_ANSWER = "The server does not answer yet. See `panestria service logs`, and later `panestria service status`."
_AT_LOGIN = (
    "Panestria starts when you log in and stops when you log out. "
    "To have it from the start of the computer on, run once: loginctl enable-linger"
)

# The pause before a new start grows: 5, 10, 20, 40 and then 60 seconds. systemd can do that itself since version 254,
# but Ubuntu 22.04 and Debian 12 have an older one. RestartSec is the first 5 seconds, this is the rest. A failure here
# never prevents the start.
_PAUSE = (
    f"n=$(systemctl --user show --property=NRestarts --value {UNIT}); "
    '[ "$n" -gt 1 ] && sleep $(( n > 4 ? 55 : 5 * (1 << (n - 1)) - 5 ))'
)

_TEMPLATE = """\
[Unit]
Description=Panestria on this computer
# A start that fails again and again ends after ten times, about ten minutes.
StartLimitIntervalSec=30min
StartLimitBurst=10

[Service]
Type=exec
Environment={home}
ExecStartPre=-/bin/sh -c {pause}
ExecStart={command}
Restart=on-failure
RestartSec=5
TimeoutStartSec=2min
# Only the server gets SIGTERM, and it stops the model. It would be cut off from Docker if its children got one too.
KillMode=mixed
TimeoutStopSec={stop_seconds}

# What the server and the programs that it starts never need. docs/user/RUN-AS-A-SERVICE.md says why there is no more.
UMask=0077
NoNewPrivileges=yes
LockPersonality=yes
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK
RestrictNamespaces=yes
RestrictRealtime=yes
RestrictSUIDSGID=yes
SystemCallArchitectures=native

[Install]
WantedBy=default.target
"""


class ServiceRejected(Exception):
    """Refused. The code is one of a fixed list, and the message says what to do."""

    def __init__(self, code: str, message: str) -> None:
        self.code, self.message = code, message
        super().__init__(code)


def program() -> Path:
    """The path by which the owner's command is found, if it leads to the running program.

    ``~/.local/bin/panestria`` is a link that an upgrade moves to the new version. A unit that names the link starts
    the new version, and one that names what is behind it would start the old one for ever.
    """
    running = Path(sysconfig.get_path("scripts")) / "panestria"
    for found in (which("panestria"), sys.argv[0]):
        if found and (path := Path(os.path.abspath(found))).resolve() == running.resolve() and os.access(path, os.X_OK):
            return path
    if not os.access(running, os.X_OK):
        raise ServiceRejected("service_program_unavailable", "Install Panestria first, then run its own command.")
    return running


def unit_text(command: Path, home: Path, arguments: list[str]) -> str:
    if set("\"'\\") & set(str(command)):  # systemd refuses them in the name of a program, also quoted.
        raise ServiceRejected(
            "service_path_unsupported", f"systemd cannot start {command}: it has a quote in its path."
        )
    # It replaces variables in the arguments, but not in the name of the program.
    words = [_quoted(str(command)), "serve", *(_quoted(word).replace("$", "$$") for word in arguments)]
    body = _TEMPLATE.format(
        home=_quoted(f"PANESTRIA_HOME={home}"),
        pause=_quoted(_PAUSE).replace("$", "$$"),
        command=" ".join(words),
        stop_seconds=_STOP_SECONDS,
    )
    return _first_line(body) + "\n" + body


def _first_line(body: str) -> str:
    # Of the bytes in the file, so that a terminal with another character set finds the same.
    return _FIRST_LINE + hashlib.sha256(os.fsencode(body)).hexdigest()


def _quoted(text: str) -> str:
    """One word for systemd, whatever is in the name of a folder."""
    if not text.isprintable():
        raise ServiceRejected("service_path_unsupported", "A path has a character that a unit cannot name.")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def _words(unit: str, setting: str) -> list[str]:
    """What ``_quoted`` got for one setting of a unit that this module wrote."""
    line = next(line for line in unit.splitlines() if line.startswith(setting + "="))
    return [word.replace("%%", "%") for word in shlex.split(line.partition("=")[2])]


def unit_file() -> Path:
    config = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    return (config if config.is_absolute() else Path.home() / ".config") / "systemd/user" / UNIT


def is_installed_for(*homes: Path) -> bool:
    """Whether the unit starts the installation in one of these folders, also if the owner has changed the unit."""
    with suppress(OSError):
        text = os.fsdecode(unit_file().read_bytes())
        return any(f"Environment={_quoted(f'PANESTRIA_HOME={home}')}\n" in text for home in homes)
    return False


def _own_unit() -> str | None:
    """What this module wrote, or None if there is nothing. Anything else belongs to somebody else."""
    path = unit_file()
    if not os.path.lexists(path):
        return None
    with suppress(OSError):
        text = "" if path.is_symlink() else os.fsdecode(path.read_bytes())
        first, _, body = text.partition("\n")
        if first == _first_line(body):
            return text
    raise ServiceRejected(
        "service_file_not_ours",
        f"{path} was not written by this command, or was changed since. "
        "Run `systemctl --user disable --now panestria`, then move the file away.",
    )


def _systemctl(*arguments: str) -> str:
    try:
        done = subprocess.run(
            ["systemctl", "--user", *arguments],
            capture_output=True,
            text=True,
            errors="surrogateescape",  # As Python reads the names of files.
            timeout=_STOP_SECONDS + 60,
            check=False,
        )
    except FileNotFoundError:
        raise ServiceRejected("systemd_unavailable", _NO_SYSTEMD) from None
    except (OSError, subprocess.TimeoutExpired):
        raise ServiceRejected("systemd_no_answer", "systemd did not answer. See `systemctl --user status`.") from None
    if done.returncode:
        raise ServiceRejected("systemd_refused", " ".join(done.stderr.split())[:400] or "systemd refused.")
    return done.stdout


def _properties() -> dict[str, str]:
    names = "ActiveState,SubState,UnitFileState,FragmentPath,NRestarts,MainPID,ExecMainCode,ExecMainStatus"
    try:
        lines = _systemctl("show", f"--property={names}", UNIT).splitlines()
    except ServiceRejected as error:
        if error.code != "systemd_refused":
            raise
        raise ServiceRejected("systemd_unavailable", _NO_SYSTEMD) from None
    return dict(line.split("=", 1) for line in lines if "=" in line)


def _look() -> tuple[str | None, dict[str, str]]:
    """Our unit, or None if there is none, and what systemd knows. Refused if systemd runs anything but our unit."""
    found, unit, path = _properties(), _own_unit(), unit_file()
    used = found.get("FragmentPath", "")
    if used and os.path.realpath(used) != os.path.realpath(path):
        raise ServiceRejected(
            "service_file_elsewhere",
            f"systemd has this service from {used}, and this command would use {path}. "
            "If XDG_CONFIG_HOME is set only in this terminal, unset it here.",
        )
    if unit is None and found.get("ActiveState", "inactive") not in {"inactive", "failed"}:
        raise ServiceRejected(
            "service_file_missing",
            f"The service runs, but {path} is gone. Run `systemctl --user stop panestria` first.",
        )
    return unit, found


def _require_same_installation(unit: str, home: Path) -> None:
    if (other := _installation(unit)) != str(home):
        raise ServiceRejected(
            "service_of_another_installation",
            f"The service runs the installation in {other}. To remove it, run "
            f"`PANESTRIA_HOME={shlex.quote(other)} panestria service uninstall`.",
        )


def _installation(unit: str) -> str:
    return _words(unit, "Environment")[0].removeprefix("PANESTRIA_HOME=")


def _lingers() -> bool:
    """Whether systemd keeps the services of this user without a login. Only a question; the owner decides that."""
    command = ["loginctl", "show-user", str(os.getuid()), "--property=Linger", "--value"]
    with suppress(OSError, subprocess.TimeoutExpired):
        done = subprocess.run(command, capture_output=True, text=True, timeout=10, check=False)
        return done.returncode == 0 and done.stdout.strip() == "yes"
    return False


def _somebody_listens(origin: str) -> bool:
    address = urlsplit(origin)
    with suppress(OSError), socket.create_connection((address.hostname, address.port), timeout=2):
        return True
    return False


def _has_port(pid: str, origin: str) -> bool:
    """Whether this process listens there. Linux names the socket in the table of the network and in its open files."""
    address = urlsplit(origin)
    with suppress(OSError):  # It has ended, or does not let us look.
        table = Path(f"/proc/{pid}/net/{'tcp6' if ':' in str(address.hostname) else 'tcp'}").read_text()
        rows = [line.split() for line in table.splitlines()]
        listening = [row[9] for row in rows if row[1].endswith(f":{address.port:04X}") and row[3] == "0A"]
        files = Path(f"/proc/{pid}/fd")
        sockets = {f"{files}/socket:[{inode}]" for inode in listening}
        return any(os.path.realpath(file) in sockets for file in files.iterdir())  # One may be closed meanwhile.
    return False


def _answers(origin: str) -> bool:
    """Whether the server answers within about 20 seconds. Stops as soon as systemd says that it has ended."""
    deadline = time.monotonic() + _ANSWER_SECONDS
    while time.monotonic() < deadline and (found := _properties()).get("ActiveState") == "active":
        # It has the port from the beginning, but answers only when it has started. Another program could answer, too.
        with suppress(httpx.HTTPError):
            httpx.get(origin + "/healthz", timeout=1, trust_env=False)
            if _has_port(found["MainPID"], origin):
                return True
        time.sleep(0.2)
    return False


def install(home: Path, arguments: list[str] | None, origin: str) -> dict[str, Any]:
    """Write the unit, and start the server now and at every login. Without ``arguments`` it keeps those it has."""
    old, found = _look()
    path, notices = unit_file(), []
    if old is not None:
        _require_same_installation(old, home)
    if arguments is None and old is not None:
        arguments = [word.replace("$$", "$") for word in _words(old, "ExecStart")[2:]]
        if arguments:
            notices.append(f"Build stays on, with {arguments[-1]}. To run without Build, uninstall and install again.")
    if arguments and not Path(arguments[-1]).is_file():
        raise ServiceRejected(
            "build_configuration_unavailable",
            f"{arguments[-1]} is not a file. Name the configuration of Build with --build-config. "
            "To run without Build, uninstall and install again.",
        )
    text = unit_text(program(), home, arguments or [])
    if found.get("ActiveState") == "active":
        notices.append("Panestria was running and has been restarted.")
    # Only `restart` below touches a server that runs. systemd finishes that also after Ctrl+C.
    while _properties().get("ActiveState") == "deactivating":
        time.sleep(0.2)  # Until then it may have the port.
    if _somebody_listens(origin) and not _has_port(_properties().get("MainPID", "0"), origin):
        raise ServiceRejected(
            "server_already_running",
            "Another program uses the port of Panestria, for example `panestria serve` in a terminal. "
            "Stop it, then run this again.",
        )
    _write(path, text, old)
    try:
        _systemctl("daemon-reload")
        _systemctl("enable", UNIT)
        with suppress(ServiceRejected):  # Refused if systemd has not loaded it yet.
            _systemctl("reset-failed", UNIT)  # Else it stays FAILED after too many starts.
        _systemctl("restart", UNIT)  # Not start: somebody may have started the old one meanwhile.
    except ServiceRejected:
        # As it was before, so that the owner can try again. A file that somebody else wrote meanwhile stays.
        if old is None:
            with suppress(ServiceRejected):
                _systemctl("disable", "--now", UNIT)
        with suppress(ServiceRejected):
            if old is None:
                _remove()
            else:
                _write(path, old, text)
        with suppress(ServiceRejected):
            _systemctl("daemon-reload")
        raise
    answers, answer = _answers(origin), status()
    if not answers:
        notices.append(_NO_ANSWER)
        if answer["status"] == "RUNNING":
            answer["status"] = "STARTING"
    return {**answer, "unit": str(path), "notices": notices + answer["notices"]}


def _write(path: Path, text: str, old: str | None) -> None:
    """Complete or not at all. A file that somebody else has written meanwhile stays."""
    unfinished = path.with_name(f".{UNIT}.{os.getpid()}")  # systemd does not read this name.
    try:
        make_private_folders(path.parent)
        unfinished.write_bytes(os.fsencode(text))
        if old is None:
            try:
                os.link(unfinished, path)
            except FileExistsError:
                raise ServiceRejected(
                    "service_file_appeared",
                    f"Somebody has just written {path}, perhaps another install. See `panestria service status`.",
                ) from None
        else:
            _own_unit()
            os.replace(unfinished, path)
    except OSError:
        raise ServiceRejected("service_file_unavailable", f"{path} cannot be written.") from None
    finally:
        unfinished.unlink(missing_ok=True)


def _remove() -> None:
    _own_unit()  # Once more: systemd may have needed minutes, and somebody else has written a file meanwhile.
    unit_file().unlink(missing_ok=True)


def uninstall(home: Path) -> dict[str, Any]:
    """Stop it and remove the unit. The installation and its data stay."""
    unit, _ = _look()
    if unit is None:
        return {"status": "NOT_INSTALLED"}
    _require_same_installation(unit, home)
    _systemctl("disable", "--now", UNIT)
    _remove()
    _systemctl("daemon-reload")
    with suppress(ServiceRejected):  # Refused if it has not failed.
        _systemctl("reset-failed", UNIT)
    return {"status": "UNINSTALLED"}


def status() -> dict[str, Any]:
    unit, found = _look()
    if unit is None:
        return {"status": "NOT_INSTALLED"}
    restarts = int(found.get("NRestarts") or 0)
    again = restarts > 0 or found.get("SubState") == "auto-restart"  # Also in the pause before it.
    state = {
        "active": "RUNNING",
        "activating": "RESTARTING" if again else "STARTING",
        "deactivating": "STOPPING",
        "failed": "FAILED",
        "inactive": "STOPPED",
    }.get(found.get("ActiveState", ""), "UNKNOWN")
    lingers = _lingers()
    return {
        "status": state,
        "installation": _installation(unit),
        "starts_at_login": found.get("UnitFileState") == "enabled",
        "starts_without_login": lingers and found.get("UnitFileState") == "enabled",
        "restarts": restarts,
        # Only code 1 (CLD_EXITED) means that it ended by itself. Else the number is a signal, or nothing yet.
        "last_exit_code": int(found["ExecMainStatus"]) if found.get("ExecMainCode") == "1" else None,
        "notices": ([_FAILED] if state == "FAILED" else []) + ([] if lingers else [_AT_LOGIN]),
    }


def logs(lines: int, follow: bool) -> int:
    """What the server printed, from the journal of systemd. It has no question and no answer in it."""
    command = ["journalctl", "--user", f"--unit={UNIT}", f"--lines={lines}", "--no-pager"]
    try:
        return subprocess.run([*command, *(["--follow"] if follow else [])], check=False).returncode
    except FileNotFoundError:
        raise ServiceRejected("systemd_unavailable", _NO_SYSTEMD) from None
    except KeyboardInterrupt:  # The usual end of --follow.
        return 0
