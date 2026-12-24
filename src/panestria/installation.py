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


def folder() -> Path:
    if chosen := os.environ.get("PANESTRIA_HOME"):
        return Path(chosen)
    # A relative XDG path is invalid and has to be ignored, says its specification.
    data = Path(os.environ.get("XDG_DATA_HOME", ""))
    return (data if data.is_absolute() else Path.home() / ".local/share") / "panestria"


def settings_file() -> Path:
    return folder() / "local" / "local.json"


def database_file() -> Path:
    return folder() / "database.url"


def stored_database() -> str | None:
    """The stored address, or None if nothing is stored. ValueError: the file is not safe to use, or has no address."""
    try:
        descriptor = os.open(database_file(), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        raise ValueError("stored_database_address_unsafe") from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("stored_database_address_unsafe")
        address = os.read(descriptor, 4096).decode("ascii").strip()
    except (OSError, UnicodeDecodeError):
        raise ValueError("stored_database_address_unsafe") from None
    finally:
        os.close(descriptor)
    if not address or "\0" in address:
        raise ValueError("stored_database_address_unsafe")
    return address


def use_stored_database() -> bool:
    """Give this process the stored address, as if the owner had exported it. False if the file is not safe to use."""
    if os.environ.get(DATABASE_URL):
        return True
    try:
        address = stored_database()
    except ValueError:
        return False
    if address is not None:  # Without one, whoever needs a database says so.
        os.environ[DATABASE_URL] = address
    return True
