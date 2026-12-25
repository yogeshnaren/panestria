"""Versioned observations separate measured capacity from illustrative estimates."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Accelerator(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    vendor: str
    name: str
    total_gib: float | None = Field(default=None, gt=0)
    free_gib: float | None = Field(default=None, ge=0)
    driver: str | None = None
    bandwidth_estimate_gbs: float | None = None
    bandwidth_measured_gbs: float | None = None


class HostCapacity(BaseModel):
    """What admission needs to know about this machine now. It is never stored."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    logical_cores: int | None = Field(default=None, gt=0)
    ram_available_gib: float | None = Field(default=None, ge=0)
    disk_free_gib: float | None = Field(default=None, ge=0)
    accelerators: tuple[Accelerator, ...] = ()
    on_ac_power: bool | None = None


class HardwareManifest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    schema_version: Literal[1] = 1
    observed_at: datetime
    simulated: bool
    preset: str | None = None
    os: str
    arch: str
    kernel: str
    cpu: str
    logical_cores: int | None = Field(default=None, gt=0)
    ram_total_gib: float | None = Field(default=None, gt=0)
    ram_available_gib: float | None = Field(default=None, ge=0)
    # The probe measures its own temporary home. Ask replaces this with the space
    # free on its runtime directory and model cache (``resources.admission.on_volumes``).
    disk_free_gib: float | None = Field(default=None, ge=0)
    accelerators: tuple[Accelerator, ...]
    # None when no mains supply is visible and no battery is in use: a desktop, most virtual machines, or a laptop
    # that is charged only through USB-C and is charging now.
    on_ac_power: bool | None = None
    # Not observed: the pinned probe has no thermal reading, so this is always
    # UNKNOWN and Ask admission does not read it. Kept because signed manifests
    # and Build worker claims store schema version 1 with this field.
    thermal_state: Literal["UNKNOWN", "NORMAL", "HOT"] = "UNKNOWN"
    permissions: Literal["READ_ONLY_UNPRIVILEGED"] = "READ_ONLY_UNPRIVILEGED"
    gpu_status: Literal["OBSERVED", "NONE_OR_UNSUPPORTED", "NOT_PROBED_CPU_ONLY"]
    probe_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    catalog_version: str
    source_license: Literal["NOT_DECLARED_IN_ATTACHED_ARCHIVE"] = "NOT_DECLARED_IN_ATTACHED_ARCHIVE"
