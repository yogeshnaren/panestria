"""The one folder of an installation. With it, no command needs a path or the address of the database.

``~/.local/share/panestria`` (``XDG_DATA_HOME`` counts), or ``PANESTRIA_HOME`` for a second installation:

- ``database.url``: the address of the database, private to its owner
- ``local/local.json``: the settings of Ask and the dashboard, next to their token
- ``models/``: the files of the local model

Everything given explicitly, as an option or in the environment, comes first.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

DATABASE_URL = "PANESTRIA_DATABASE_URL"
_MAXIMUM_BYTES = 4096
_taken: str | None = None  # The address that this process has from the file.


class NoFolder(ValueError):
    """There is no place for an installation. The text is a code for the user."""


def folder() -> Path:
    if chosen := os.environ.get("PANESTRIA_HOME"):
        if not Path(chosen).is_absolute():  # Else it would be another installation in every folder.
            raise NoFolder("panestria_home_must_be_absolute")
        return Path(chosen)
    # A relative XDG path is invalid and has to be ignored, says its specification.
    data = Path(os.environ.get("XDG_DATA_HOME", ""))
    try:
        return (data if data.is_absolute() else Path.home() / ".local/share") / "panestria"
    except RuntimeError:  # For example in a container, with a user that nobody has created.
        raise NoFolder("home_folder_unknown") from None


def settings_file() -> Path:
    return folder() / "local" / "local.json"


def database_file() -> Path:
    return folder() / "database.url"


def stored_database() -> str | None:
    """The stored address, or None if nothing is stored. ValueError: the file is not safe to use, or has no address."""
    unsafe = ValueError("stored_database_address_not_private_or_invalid")
    try:
        descriptor = os.open(database_file(), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        raise unsafe from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise unsafe
        content = os.read(descriptor, _MAXIMUM_BYTES + 1)
    except OSError:
        raise unsafe from None
    finally:
        os.close(descriptor)
    address = content.decode("ascii", errors="replace").strip()
    if not address or len(content) > _MAXIMUM_BYTES or "\0" in address or "\ufffd" in address:
        raise unsafe
    return address


def use_stored_database() -> str | None:
    """Give this process the stored address, as if the owner had exported it. Returns a code if that is refused.

    An address in the environment comes first, also an empty one: that means no database.
    """
    global _taken
    if DATABASE_URL in os.environ:
        return None
    try:
        address = stored_database()
    except NoFolder as error:
        # Without a home folder nothing can be stored, and whoever needs a database says that there is none.
        return None if str(error) == "home_folder_unknown" else str(error)
    except ValueError as error:
        return str(error)
    if address is not None:
        os.environ[DATABASE_URL] = _taken = address
    return None


def uses_stored_database() -> bool:
    return _taken is not None and os.environ.get(DATABASE_URL) == _taken
