"""The folder of an installation while ``setup``, ``model pull`` or ``uninstall`` changes it.

Setup may be interrupted at any moment and then starts again. So it notes what it is going to make before it makes it.
``uninstall`` deletes only what is noted here, and never what the owner had put there before.
"""

from __future__ import annotations

import hashlib
import os
import shlex
import shutil
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError

from panestria import installation
from panestria.config_local import LocalApplicationRejected, read_private
from panestria.fsutil import (
    LocalStateUnavailable,
    exclusive_lock,
    make_private_folders,
    move_away,
    staged,
    write_private,
)

RECORD, LOCK = ".setup.json", ".setup.lock"
AGAIN = "Run the same command again; it goes on where it stopped."
# What to say and to do if there is no place for an installation, for each code of installation.NoFolder.
NO_FOLDER = {
    "panestria_home_must_be_absolute": (
        "PANESTRIA_HOME does not begin with /", "Run `unset PANESTRIA_HOME`, or give it the whole path of the folder."
    ),
    "home_folder_unknown": (
        "This user has no home folder", "Name another folder with `export PANESTRIA_HOME=/a/folder`, in each terminal."
    ),
}  # fmt: skip
ROOT = "You are root", "Log in as a normal user and run the command without `sudo`."
_BY = "with `export PANESTRIA_HOME=/a/short/folder`, in each terminal or in `~/.profile`"
OWN_FOLDER = f"See `ls -ld '{{}}'`, or choose another folder {_BY}."


class SetupStopped(Exception):
    """Setup cannot go on. ``advice`` tells the owner what to do; neither text contains anything private."""

    def __init__(self, code: str, found: str, advice: str) -> None:
        super().__init__(code)
        self.code, self.found, self.advice = code, found, advice


class Restoring(BaseModel):
    """The backup that setup is bringing back."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    file: str
    sha256: str
    notices: list[str] = []  # What the owner has to know about it. The restore says it only once.
    adapted: bool = False  # Database and settings are complete, and the settings fit this computer.


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: int = 1
    made: list[str] = []  # Files and folders, relative to the folder of the installation.
    addresses: list[str] = []  # The SHA-256 of each address that setup has written into database.url.
    database_unfinished: bool = False
    restoring: Restoring | None = None


def _sha256(address: str) -> str:
    return hashlib.sha256(address.encode()).hexdigest()


class Folder:
    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            body = read_private(path / RECORD, 1024 * 1024) if (path / RECORD).exists() else b"{}"
            self._record = _Record.model_validate_json(body)
        except LocalApplicationRejected:
            found = f"{path / RECORD}, in which setup notes what it has made, is not private"
            raise SetupStopped("setup_record_invalid", found, f"Run `chmod 600 '{path / RECORD}'`.") from None
        except ValidationError:
            found = f"{path / RECORD}, in which setup notes what it has made, is damaged"
            advice = (
                f"Run `{move_away(path / RECORD)}`. Then uninstall leaves the files that were made "
                "until now, but it still finds the database that setup has made for this folder."
            )
            raise SetupStopped("setup_record_invalid", found, advice) from None

    def _save(self) -> None:
        write_private(self.path / RECORD, self._record.model_dump_json(indent=1).encode())

    def will_make(self, *paths: Path) -> None:
        """Note what does not exist yet. What exists already is the owner's, unless it was noted earlier."""
        new = [str(path.relative_to(self.path)) for path in paths if not os.path.lexists(path)]
        if added := [name for name in new if name not in self._record.made]:
            self._record.made += added
            self._save()

    def has_made(self, path: Path) -> bool:
        return path.is_relative_to(self.path) and str(path.relative_to(self.path)) in self._record.made

    def made(self) -> list[Path]:
        """What setup has made and still exists. It never makes links, so they and what is behind them are not its."""
        inside = [name for name in self._record.made if not Path(name).is_absolute() and ".." not in Path(name).parts]
        paths = [self.path / name for name in inside if name]
        # An interruption can leave a file under the name that it has first.
        paths += [new for path in paths if path != self.path and (new := staged(path)) not in paths and new.is_file()]
        return [path for path in paths if os.path.lexists(path) and path.resolve() == path]

    def goes_whole(self, path: Path) -> bool:
        """Panestria's own files while it runs."""
        return path == self.path / "local/runtime" and path.is_dir()

    def leave_to_owner(self, path: Path) -> None:
        """The owner has replaced this file of setup by another one."""
        if self.has_made(path):
            self._record.made.remove(str(path.relative_to(self.path)))
            self._save()

    def note_address(self, address: str) -> None:
        if not self.has_written(address):
            self._record.addresses.append(_sha256(address))
            self._save()

    def has_written(self, address: str) -> bool:
        """Whether this address of a database is from setup, and not from the owner."""
        return _sha256(address) in self._record.addresses

    def require_open(self, *folders: Path) -> None:
        """Whether this user may see and delete what is in them. An empty one goes without that."""
        for folder in folders:
            if folder.is_symlink() or not folder.is_dir() or os.access(folder, os.R_OK | os.W_OK | os.X_OK):
                continue
            if os.access(folder, os.R_OK | os.X_OK) and not any(folder.iterdir()):
                continue
            is_mine, name = folder.lstat().st_uid == os.geteuid(), shlex.quote(str(folder))
            command = f"chmod u+rwx {name}" if is_mine else f"sudo chown -R {os.geteuid()} {name}"
            found = f"You may not delete what is in {folder}, so nothing was removed"
            whose = "" if is_mine else "It belongs to another user. "
            raise SetupStopped("file_not_usable", found, f"{whose}Run `{command}`, then the same command again.")

    def require_deletable(self) -> None:
        """For ``uninstall``, before it deletes the database. After that, it is too late to stop."""
        for path in self.made():
            whole = [Path(inside, name) for inside, names, _ in os.walk(path) for name in names]
            folders = [path, *whole] if self.goes_whole(path) else []
            self.require_open(*(folders if path.is_dir() else [path.parent]))

    def delete_made(self) -> list[Path]:
        """Delete what setup has made. What the owner has put there stays, and so do the folders of that; these."""
        for path in sorted(self.made(), key=lambda path: len(path.parts), reverse=True):
            if self.goes_whole(path):
                shutil.rmtree(path)
            elif path.is_dir():
                with suppress(OSError):
                    path.rmdir()
            else:
                path.unlink()
        left = [path for path in self.made() if path.is_dir()]
        if not left:
            (self.path / RECORD).unlink(missing_ok=True)
            (self.path / LOCK).unlink(missing_ok=True)
            with suppress(OSError):
                self.path.rmdir()  # The program itself can be in here.
        return left

    @property
    def database_unfinished(self) -> bool:
        """The database has never been ready, so nothing can be in it."""
        return self._record.database_unfinished

    @database_unfinished.setter
    def database_unfinished(self, value: bool) -> None:
        if value != self._record.database_unfinished:
            self._record.database_unfinished = value
            self._save()

    @property
    def restoring(self) -> Restoring | None:
        """The backup with which this installation begins, until setup is ready."""
        return self._record.restoring

    @restoring.setter
    def restoring(self, value: Restoring | None) -> None:
        if value != self._record.restoring:
            self._record.restoring = value
            self._save()


def chosen_folder() -> Path:
    try:
        return installation.folder().resolve()
    except installation.NoFolder as error:
        raise SetupStopped(str(error), *NO_FOLDER[str(error)]) from None


@contextmanager
def open_folder(*, create: bool = True) -> Iterator[Folder]:
    """The folder, for one command at a time. It is made if ``create``, and then others can no longer write to it."""
    if os.geteuid() == 0:
        raise SetupStopped("root_refused", *ROOT)
    path = chosen_folder()
    if "," in str(path) or '"' in str(path) or not str(path).isprintable():
        raise SetupStopped(
            "installation_folder_name_invalid", f"Docker cannot use a folder with the name {str(path)!r}",
            f"Choose another one {_BY}.",
        )  # fmt: skip
    if len(os.fsencode(path / "local/runtime/model/model.sock")) > 107:  # Linux allows no longer name for a socket.
        raise SetupStopped(
            "installation_folder_name_invalid", "The name of the folder is too long for the model",
            f"Choose another one {_BY}.",
        )  # fmt: skip
    if not create and not path.is_dir():
        raise SetupStopped("setup_required", f"There is no installation in {path}", "Nothing has to be done.")
    try:
        make_private_folders(path)
        info = path.stat()
        if info.st_uid != os.getuid():
            raise PermissionError
        if info.st_mode & 0o022:
            path.chmod(stat.S_IMODE(info.st_mode) & ~0o022)
    except PermissionError:
        found = f"You may not write to {path}"
        raise SetupStopped("installation_folder_not_yours", found, OWN_FOLDER.format(path)) from None
    with ExitStack() as held:
        try:
            held.enter_context(exclusive_lock(path / LOCK))
        except LocalStateUnavailable:
            advice = "Wait until the other `panestria setup` has ended."
            raise SetupStopped("setup_already_running", "Another setup is running", advice) from None
        yield Folder(path)
