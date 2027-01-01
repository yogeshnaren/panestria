"""Coarse foreground headroom and one resident inference slot; never a cloud fallback."""

from __future__ import annotations

import asyncio
import os
import time
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar
from uuid import uuid4

from panestria.contracts.hardware import HardwareManifest, HostCapacity
from panestria.contracts.inference import InferenceUnavailable
from panestria.resources.hardware import whole_memory_gib
from panestria.resources.storage import GIB, capacity

Observation = TypeVar("Observation", HardwareManifest, HostCapacity)

MODEL_CORES, MODEL_GIB, OTHERS_GIB = 4, 2.5, 2.0  # What the model takes, and what stays free for other programs.
CARD_GIB = MODEL_GIB + 1.0  # Of a graphics card, also with what stays free.


@dataclass(frozen=True)
class Admission:
    decision: str
    reasons: tuple[str, ...]
    ram_limit_bytes: int = 2560 * 1024 * 1024
    gpu_partition_guaranteed: bool = False
    gpu_model_budget_gib: float = 2.5
    gpu_foreground_reserve_gib: float = 1.0


def on_volumes(observed: Observation, volumes: Sequence[Path]) -> Observation:
    """``observed`` with ``disk_free_gib`` measured on ``volumes``: the least space free among them.

    The pinned probe measures free space in its own temporary home, not on the
    filesystems Panestria uses. A volume that is missing or cannot be measured,
    or no volume at all, leaves the capacity unknown.
    """
    free = [capacity(path).available_bytes for path in volumes]
    known = [value for value in free if value is not None]
    disk = min(known) / GIB if known and len(known) == len(free) else None
    return observed.model_copy(update={"disk_free_gib": disk})


def admit(
    manifest: HardwareManifest | HostCapacity,
    *,
    gpu: bool,
    foreground_active: bool = True,
    require_ac_power: bool = False,
    allow_battery: bool = False,
    spare_gib: float = 0.0,
) -> Admission:
    # Resident host cgroup ceiling plus foreground reserve. Free capacity is unknown
    # when absent; total RAM cannot substitute for currently available capacity.
    headroom = OTHERS_GIB if foreground_active else 1.0
    if manifest.ram_available_gib is None or manifest.disk_free_gib is None:
        return Admission("UNAVAILABLE", ("capacity_unknown",))
    if manifest.disk_free_gib < 2.0:
        return Admission("WAIT", ("disk_pressure",))
    # A desktop without a battery or a VM shows no mains supply, so its power is
    # unknown (None). That runs unless the owner requires observed AC power.
    if manifest.on_ac_power is None and require_ac_power:
        return Admission("UNAVAILABLE", ("power_unknown_ac_required",))
    # thermal_state is not read: no probe observes it (see HardwareManifest).
    if manifest.logical_cores is None or manifest.logical_cores < MODEL_CORES:
        return Admission("UNAVAILABLE", ("cpu_headroom_unknown_or_insufficient",))
    # The PASSING_REASONS come after the others, so that they never hide one that stays.
    if manifest.ram_available_gib < MODEL_GIB + headroom + spare_gib:
        return Admission("WAIT", ("foreground_ram_pressure",))
    if manifest.on_ac_power is False and not allow_battery:
        return Admission("UNAVAILABLE", ("battery_or_power_unknown",))
    # Reserve the complete model profile plus foreground VRAM even if the primary
    # is already resident. This is an admission estimate, not an OS VRAM partition.
    if gpu and not any(g.free_gib is not None and g.free_gib >= CARD_GIB for g in manifest.accelerators):
        return Admission("WAIT", ("gpu_pressure_or_unknown",))
    return Admission("PERMIT", ("coarse_caps_and_foreground_reserve",))


def too_small_for_model(logical_cores: int | None, whole_memory_gib: float) -> bool:
    """Whether ``admit`` refuses the model for ever, also with no other program running. Unknown is not too small."""
    return (logical_cores is not None and logical_cores < MODEL_CORES) or whole_memory_gib < MODEL_GIB + OTHERS_GIB


def local_model_refusal() -> str | None:
    """Why this computer never runs the local model. Panestria then runs without it, and Ask refuses with this code."""
    return "computer_too_small_for_model" if too_small_for_model(os.cpu_count(), whole_memory_gib()) else None


# These end by themselves, so a server starts and refuses only the questions until then. Any other reason needs a
# change of the computer or of the settings, and the start says so at once.
PASSING_REASONS = frozenset({"battery_or_power_unknown", "foreground_ram_pressure"})


class RuntimeGovernor:
    """One event loop, bounded FIFO admission. Cancellation removes queued tickets."""

    def __init__(self, *, max_queue: int = 2) -> None:
        if not 0 <= max_queue <= 8:
            raise ValueError("queue_limit")
        self.max_queue = max_queue
        self.active: str | None = None
        self.loading: str | None = None
        self.queue: deque[str] = deque()
        self.stopped = False

    async def acquire(
        self, *, wait_seconds: float = 5.0, still_wanted: Callable[[], Awaitable[None]] | None = None
    ) -> str:
        """Wait for the turn. ``still_wanted`` may raise between two looks and so gives the place back."""
        if self.stopped:
            raise InferenceUnavailable("admissions_stopped")
        if not 0 < wait_seconds <= 60:
            raise ValueError("queue_deadline")
        # Whoever comes while the model is loading would have to load it too. So this neither costs a place nor time.
        places = self.max_queue + (self.loading is not None)
        if (self.active is not None or self.queue) and len(self.queue) >= places:
            raise InferenceUnavailable("queue_capacity")
        ticket, deadline = uuid4().hex, time.monotonic() + wait_seconds
        self.queue.append(ticket)
        try:
            while True:
                if self.stopped:
                    raise InferenceUnavailable("admissions_stopped")
                if self.active is None and self.queue[0] == ticket:
                    self.queue.popleft()
                    self.active = ticket
                    return ticket
                if self.loading is not None:
                    deadline = time.monotonic() + wait_seconds
                elif time.monotonic() >= deadline:
                    raise InferenceUnavailable("queued_deadline_exceeded")
                if still_wanted is not None:
                    await still_wanted()
                await asyncio.sleep(0.02)
        except BaseException:
            self.queue.remove(ticket)
            raise

    def begin_loading(self) -> str | None:
        """The place for loading the model early. None if anybody has it or waits for it: they load it themselves."""
        if self.stopped or self.active is not None or self.queue:
            return None
        self.active = self.loading = uuid4().hex
        return self.active

    def release(self, ticket: str) -> None:
        if self.active != ticket:
            raise ValueError("admission_identity_mismatch")
        self.active = self.loading = None

    def stop_admissions(self) -> None:
        self.stopped = True  # Existing work retains its ticket; no new work is admitted.

    def status(self) -> dict[str, object]:
        return {"active": self.active is not None, "queued": len(self.queue), "admissions_stopped": self.stopped}
