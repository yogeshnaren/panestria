"""Private bounded configuration for the separately launched local Ask process."""

from __future__ import annotations

import os
import re
import secrets
import stat
from pathlib import Path
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictInt, ValidationError, model_validator

from panestria.fsutil import write_private
from panestria.installation import NoFolder, settings_file, uses_stored_database


class LocalApplicationRejected(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class LocalApplicationSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    schema_version: StrictInt = Field(ge=1, le=1)
    owner_id: UUID
    project_id: UUID
    bind_host: Literal["127.0.0.1", "::1"] = "127.0.0.1"
    bind_port: StrictInt = Field(default=8766, ge=1, le=65535)
    token_file: Path
    model_cache: Path
    runtime_directory: Path
    assistant_charter: bool = False
    lossless_presentation: bool = False
    pin_model_manifest: bool = False
    # On battery, Ask answers only if ``allow_battery`` is set. Unknown power (no mains supply visible: a desktop
    # without a battery, a VM) runs unless ``require_ac_power`` requires observed AC power.
    require_ac_power: bool = False
    allow_battery: bool = False
    # Whether the model may use the graphics card. None: the owner was not asked yet. Setup asks once.
    graphics_card: bool | None = None

    @model_validator(mode="after")
    def one_rule_for_power(self) -> Self:
        if self.require_ac_power and self.allow_battery:
            raise ValueError("power_settings_contradict")
        return self

    @model_validator(mode="after")
    def a_pinned_model_runs_on_the_processor(self) -> Self:
        if self.pin_model_manifest and self.graphics_card:
            raise ValueError("model_settings_contradict")
        return self

    @property
    def origin(self) -> str:
        host = "[::1]" if self.bind_host == "::1" else self.bind_host
        return f"http://{host}:{self.bind_port}"


def require_database_for(settings: Path) -> None:
    """The stored address belongs to the settings of the installation.

    For other settings the owner has to name the database, or two installations would be mixed.
    """
    # Not Path.resolve: that has another kind of error for a link to itself.
    if uses_stored_database() and os.path.realpath(settings) != os.path.realpath(settings_file()):
        raise LocalApplicationRejected("database_address_required_for_these_settings")


def chosen_settings(given: Path | None, *, with_database: bool = False) -> Path:
    """The settings file that the owner names, or the one of this computer's installation.

    ``with_database``: for a command that also opens the database.
    """
    try:
        path = settings_file()
    except NoFolder as error:
        if given is not None:
            return given
        raise LocalApplicationRejected(str(error)) from None
    if given is not None:
        if with_database and not os.path.islink(given):  # Whoever reads a link refuses it, and says why.
            require_database_for(given)
        return given
    if not path.exists():
        raise LocalApplicationRejected("setup_required")
    return path


def read_private(path: Path, limit: int) -> bytes:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise LocalApplicationRejected("local_file_must_be_private")
            if not 0 < info.st_size <= limit:
                raise LocalApplicationRejected("local_file_size_limit")
            body = os.read(descriptor, limit + 1)
            if len(body) != info.st_size:
                raise LocalApplicationRejected("local_file_size_limit")
            return body
        finally:
            os.close(descriptor)
    except OSError:
        raise LocalApplicationRejected("local_file_unavailable") from None


def load_local_settings(path: Path) -> tuple[LocalApplicationSettings, SecretStr]:
    try:
        config = LocalApplicationSettings.model_validate_json(read_private(path, 8192))
        paths = (config.token_file, config.model_cache, config.runtime_directory)
        if any(not value.is_absolute() or value.is_symlink() for value in paths):
            raise LocalApplicationRejected("local_path_invalid")
        cache, runtime = config.model_cache.resolve(), config.runtime_directory.resolve()
        if cache.is_relative_to(runtime) or runtime.is_relative_to(cache):
            raise LocalApplicationRejected("local_path_overlap")
        if path.resolve().is_relative_to(cache) or config.token_file.resolve().is_relative_to(cache):
            raise LocalApplicationRejected("local_path_overlap")
        # This root is mounted into the model. Reject a home/project or mixed-data
        # directory even if someone has also placed a valid model manifest in it.
        if not cache.is_dir() or {entry.name for entry in cache.iterdir()} != {"blobs", "manifests"}:
            raise LocalApplicationRejected("dedicated_model_cache_required")
        raw = read_private(config.token_file, 256).decode("ascii").strip()
        if re.fullmatch(r"[A-Za-z0-9_-]{32,128}", raw) is None:
            raise LocalApplicationRejected("invalid_local_token")
        return config, SecretStr(raw)
    except (ValidationError, UnicodeDecodeError):
        raise LocalApplicationRejected("invalid_local_configuration") from None
    except OSError:
        raise LocalApplicationRejected("local_file_unavailable") from None


def extension_key(path: Path) -> str:
    """The key of the extension for the Claude desktop app. The server and the extension agree on what a key is."""
    key = read_private(path, 256).decode("ascii", errors="replace").strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{32,128}", key) is None:
        raise LocalApplicationRejected("invalid_local_token")
    return key


def local_address(path: Path) -> tuple[str, int]:
    """Where the server of these settings listens. It does not open the owner's token."""
    try:
        config = LocalApplicationSettings.model_validate_json(read_private(path, 8192))
    except ValidationError:
        raise LocalApplicationRejected("invalid_local_configuration") from None
    return config.bind_host, config.bind_port


def choose_graphics_card(path: Path, use: bool) -> LocalApplicationSettings:
    """Write the owner's answer into the settings. The running server sees it at its next start."""
    config, _ = load_local_settings(path)
    if use and config.pin_model_manifest:
        raise LocalApplicationRejected("graphics_card_and_pinned_model")
    if config.graphics_card is not use:
        config = config.model_copy(update={"graphics_card": use})
        write_private(path, config.model_dump_json(indent=2).encode() + b"\n")
    return config


def create_local_token(path: Path) -> None:
    """Explicit local auth setup; never overwrite a token or print its value."""
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            os.write(descriptor, secrets.token_urlsafe(32).encode() + b"\n")
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except OSError:
        raise LocalApplicationRejected("local_token_creation_denied") from None
