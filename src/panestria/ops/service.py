"""``panestria serve`` as a service of the systemd of this user (``systemctl --user``).

The unit names fixed absolute paths and holds no password: the server reads the address of the database from the
installation. Only a unit that this module wrote, and that nobody has changed since, is replaced or removed.
"""

from __future__ import annotations

import hashlib
import os
import socket
import subprocess
import sys
import sysconfig
from contextlib import suppress
from pathlib import Path
from shutil import which
from typing import Any

from panestria.fsutil import make_private_folders

UNIT = "panestria.service"
_FIRST_LINE = '# Written by "panestria service install". Change it with "systemctl --user edit panestria". sha256:'
_STOP_SECONDS = 120
_NO_SYSTEMD = (
    "There is no systemd for your user here (for example in a container, or in WSL without systemd), "
    "so Panestria cannot run as a service; start it with `panestria serve`."
)
_FAILED = (
    "It failed too often and is not started again. See `panestria service logs`, then run "
    "`systemctl --user reset-failed panestria` and `systemctl --user start panestria`."
)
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
    return _FIRST_LINE + hashlib.sha256(body.encode()).hexdigest() + "\n" + body


def _quoted(text: str) -> str:
    """One word for systemd, whatever is in the name of a folder."""
    if not text.isprintable():
        raise ServiceRejected("service_path_unsupported", "A path has a character that a unit cannot name.")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def unit_file() -> Path:
    config = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    return (config if config.is_absolute() else Path.home() / ".config") / "systemd/user" / UNIT


def _own_unit() -> str | None:
    """What this module wrote, or None if there is nothing. Anything else belongs to somebody else."""
    path = unit_file()
    if not os.path.lexists(path):
        return None
    with suppress(OSError, UnicodeDecodeError):
        text = "" if path.is_symlink() else path.read_text()
        first, _, body = text.partition("\n")
        if first == _FIRST_LINE + hashlib.sha256(body.encode()).hexdigest():
            return text
    raise ServiceRejected(
        "service_file_not_ours", f"{path} was not written by this command, or was changed since. Move it away first."
    )


def _systemctl(*arguments: str) -> str:
    try:
        done = subprocess.run(
            ["systemctl", "--user", *arguments],
            capture_output=True,
            text=True,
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


def _require_systemd() -> None:
    try:
        _systemctl("show", "--property=Version")
    except ServiceRejected as error:
        if error.code != "systemd_refused":
            raise
        raise ServiceRejected("systemd_unavailable", _NO_SYSTEMD) from None


def _properties() -> dict[str, str]:
    names = "ActiveState,SubState,UnitFileState,NRestarts,ExecMainStatus"
    lines = _systemctl("show", f"--property={names}", UNIT).splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line)


def _lingers() -> bool:
    """Whether systemd keeps the services of this user without a login. Only a question; the owner decides that."""
    command = ["loginctl", "show-user", str(os.getuid()), "--property=Linger", "--value"]
    with suppress(OSError, subprocess.TimeoutExpired):
        done = subprocess.run(command, capture_output=True, text=True, timeout=10, check=False)
        return done.returncode == 0 and done.stdout.strip() == "yes"
    return False


def _somebody_listens(address: tuple[str, int]) -> bool:
    with suppress(OSError), socket.create_connection(address, timeout=2):
        return True
    return False


def install(home: Path, arguments: list[str], address: tuple[str, int]) -> dict[str, Any]:
    """Write the unit, start it now and at every login. ``address`` is the one of the server."""
    _require_systemd()
    text, old, path = unit_text(program(), home, arguments), _own_unit(), unit_file()
    if old is not None and _quoted(f"PANESTRIA_HOME={home}") not in old:
        raise ServiceRejected(
            "service_of_another_installation",
            "The service runs another installation. Remove it with `panestria service uninstall` first.",
        )
    if _properties().get("ActiveState") != "active" and _somebody_listens(address):
        raise ServiceRejected(
            "server_already_running", "Something uses the port of Panestria. Stop the server in your terminal first."
        )
    _write(path, text, old)
    try:
        _systemctl("daemon-reload")
        _systemctl("enable", UNIT)
        _systemctl("start" if text == old else "restart", UNIT)
    except ServiceRejected:
        # As it was before, so that the owner can try again.
        with suppress(ServiceRejected):
            if old is None:
                _systemctl("disable", "--now", UNIT)
        if old is None:
            path.unlink(missing_ok=True)
        else:
            _write(path, old, text)
        with suppress(ServiceRejected):
            _systemctl("daemon-reload")
        raise
    return {**status(), "status": "INSTALLED", "unit": str(path), "installation": str(home)}


def _write(path: Path, text: str, old: str | None) -> None:
    """Complete or not at all. If there was none, one that somebody has written meanwhile stays."""
    unfinished = path.with_name(f".{UNIT}.{os.getpid()}")  # systemd does not read this name.
    try:
        make_private_folders(path.parent)
        unfinished.write_text(text)
        if old is None:
            os.link(unfinished, path)
        else:
            os.replace(unfinished, path)
    except OSError:
        raise ServiceRejected("service_file_unavailable", f"{path} cannot be written.") from None
    finally:
        unfinished.unlink(missing_ok=True)


def uninstall() -> dict[str, Any]:
    """Stop it and remove the unit. The installation and its data stay."""
    _require_systemd()
    if _own_unit() is None:
        return {"status": "NOT_INSTALLED"}
    _systemctl("disable", "--now", UNIT)
    unit_file().unlink(missing_ok=True)
    _systemctl("daemon-reload")
    with suppress(ServiceRejected):  # Refused if it has not failed.
        _systemctl("reset-failed", UNIT)
    return {"status": "UNINSTALLED"}


def status() -> dict[str, Any]:
    _require_systemd()
    if _own_unit() is None:
        return {"status": "NOT_INSTALLED"}
    found = _properties()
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
        "starts_at_login": found.get("UnitFileState") == "enabled",
        "starts_without_login": lingers and found.get("UnitFileState") == "enabled",
        "restarts": restarts,
        "last_exit_code": int(found.get("ExecMainStatus") or 0),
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
