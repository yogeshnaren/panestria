"""Deterministic headroom and real asyncio queue cancellation, without stressing the desktop."""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from panestria.contracts.inference import InferenceUnavailable
from panestria.resources.admission import (
    PASSING_REASONS,
    RuntimeGovernor,
    admit,
    local_model_refusal,
    on_volumes,
    too_small_for_model,
)
from panestria.resources.hardware import PRESETS, HardwareProbe, whole_memory_gib

ARCHIVE = Path(__file__).resolve().parents[2] / "docs/specification/attachments/agentos-skills-v0.1.0.zip"
GIB = 1024**3


def preset():
    return HardwareProbe(ARCHIVE).collect(preset="omen-8gb")


@pytest.mark.parametrize("cores,whole", [(4, 4.5), (3, 4.5), (4, 4.4), (3, 4.4), (64, 64.0), (1, 64.0), (64, 1.0)])
def test_too_small_is_where_the_admission_never_permits(monkeypatch: pytest.MonkeyPatch, cores, whole) -> None:
    empty = preset().model_copy(update={"logical_cores": cores, "ram_available_gib": whole, "on_ac_power": True})
    small = too_small_for_model(cores, whole)
    assert small is (admit(empty, gpu=False).decision != "PERMIT")  # With all of its memory free.
    monkeypatch.setattr("panestria.resources.admission.os.cpu_count", lambda: cores)
    monkeypatch.setattr("panestria.resources.admission.whole_memory_gib", lambda: whole)
    assert local_model_refusal() == ("computer_too_small_for_model" if small else None)
    assert not too_small_for_model(None, 64.0)  # Not known. The start says so, as before.


def test_the_whole_memory_is_that_of_this_computer() -> None:
    total = re.search(r"^MemTotal:\s+(\d+) kB", Path("/proc/meminfo").read_text(), re.MULTILINE)
    assert total is not None and whole_memory_gib() == pytest.approx(int(total.group(1)) * 1024 / GIB, rel=0.01)


def test_headroom_never_selects_cloud() -> None:
    manifest = preset()
    assert admit(manifest, gpu=True).decision == "PERMIT"
    for changes, reason in [
        ({"ram_available_gib": 4.0}, "foreground_ram_pressure"),
        ({"disk_free_gib": 0.5}, "disk_pressure"),
        ({"accelerators": ()}, "gpu_pressure_or_unknown"),
        ({"ram_available_gib": None}, "capacity_unknown"),
        ({"disk_free_gib": None}, "capacity_unknown"),
        ({"logical_cores": 2}, "cpu_headroom_unknown_or_insufficient"),
        ({"logical_cores": None}, "cpu_headroom_unknown_or_insufficient"),
        ({"on_ac_power": False}, "battery_or_power_unknown"),
    ]:
        decision = admit(manifest.model_copy(update=changes), gpu=True)
        assert reason in decision.reasons and decision.decision in {"WAIT", "UNAVAILABLE"}
        assert not decision.gpu_partition_guaranteed
    assert admit(manifest.model_copy(update={"accelerators": ()}), gpu=False).decision == "PERMIT"


@pytest.mark.parametrize("gpu", [True, False])
def test_unknown_power_is_permitted_on_desktops_and_vms_by_default(gpu: bool) -> None:
    # A desktop without a battery or a VM exposes no mains supply: the probe reports None.
    manifest = preset().model_copy(update={"on_ac_power": None})
    decision = admit(manifest, gpu=gpu)
    assert decision == admit(manifest.model_copy(update={"on_ac_power": True}), gpu=gpu)
    assert decision.decision == "PERMIT"


def test_required_ac_power_refuses_unknown_power_with_its_own_reason() -> None:
    manifest = preset().model_copy(update={"on_ac_power": None})
    decision = admit(manifest, gpu=True, require_ac_power=True)
    assert (decision.decision, decision.reasons) == ("UNAVAILABLE", ("power_unknown_ac_required",))
    observed = manifest.model_copy(update={"on_ac_power": True})
    assert admit(observed, gpu=True, require_ac_power=True).decision == "PERMIT"


@pytest.mark.parametrize("require_ac_power", [False, True])
def test_observed_battery_is_refused_in_either_mode(require_ac_power: bool) -> None:
    manifest = preset().model_copy(update={"on_ac_power": False})
    decision = admit(manifest, gpu=True, require_ac_power=require_ac_power)
    assert (decision.decision, decision.reasons) == ("UNAVAILABLE", ("battery_or_power_unknown",))


def test_battery_is_permitted_only_if_the_owner_allows_it() -> None:
    manifest = preset().model_copy(update={"on_ac_power": False})
    assert admit(manifest, gpu=True, allow_battery=True).decision == "PERMIT"
    low = manifest.model_copy(update={"ram_available_gib": 1.0})
    assert admit(low, gpu=True, allow_battery=True).reasons == ("foreground_ram_pressure",)


@pytest.mark.parametrize(
    "lasting,required,code",
    [
        ({"disk_free_gib": 1.0}, False, "disk_pressure"),
        ({"logical_cores": 2}, False, "cpu_headroom_unknown_or_insufficient"),
        ({"logical_cores": None}, False, "cpu_headroom_unknown_or_insufficient"),
        ({"on_ac_power": None}, True, "power_unknown_ac_required"),
    ],
)
def test_a_reason_that_passes_never_hides_one_that_stays(lasting: dict[str, object], required: bool, code: str) -> None:
    passing = {"ram_available_gib": 1.0, "on_ac_power": False}
    decision = admit(preset().model_copy(update=passing | lasting), gpu=False, require_ac_power=required)
    assert decision.reasons == (code,) and code not in PASSING_REASONS


def test_unobserved_thermal_state_does_not_decide_admission() -> None:
    # Nothing observes temperature: the pinned probe has no thermal reading, so every
    # manifest it produces says UNKNOWN and admission must not pretend otherwise.
    assert {HardwareProbe(ARCHIVE).collect(preset=name).thermal_state for name in PRESETS} == {"UNKNOWN"}
    manifest = preset()
    for gpu in (True, False):
        decisions = {admit(manifest.model_copy(update={"thermal_state": s}), gpu=gpu) for s in ("NORMAL", "HOT")}
        assert decisions == {admit(manifest, gpu=gpu)}


def volumes_with_free_space(monkeypatch: pytest.MonkeyPatch, free_gib: dict[Path, float]) -> None:
    """Report ``free_gib`` for the given directories through ``os.statvfs``; others stay real."""
    real = os.statvfs

    def statvfs(path: os.PathLike[str] | str) -> object:
        selected = free_gib.get(Path(path))
        if selected is None:
            return real(path)
        blocks = int(selected * GIB) // 4096
        return SimpleNamespace(f_frsize=4096, f_blocks=blocks + 1_000_000, f_bfree=blocks, f_bavail=blocks)

    monkeypatch.setattr(os, "statvfs", statvfs)


def test_disk_is_measured_on_the_data_and_model_volumes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data, models = tmp_path / "runtime", tmp_path / "models"
    data.mkdir()
    models.mkdir()
    # The probe's single number describes its own temporary home, not these volumes.
    manifest = preset().model_copy(update={"disk_free_gib": 400.0})
    free = {data: 40.0, models: 1.5}
    volumes_with_free_space(monkeypatch, free)
    nearly_full = on_volumes(manifest, (data, models))
    assert nearly_full.disk_free_gib == pytest.approx(1.5, abs=0.01)
    assert admit(nearly_full, gpu=True).reasons == ("disk_pressure",)
    free.update({data: 1.0, models: 30.0})
    assert admit(on_volumes(manifest, (data, models)), gpu=True).reasons == ("disk_pressure",)
    free[data] = 12.0
    measured = on_volumes(manifest, (data, models))
    assert measured.disk_free_gib == pytest.approx(12.0, abs=0.01)
    assert admit(measured, gpu=True).decision == "PERMIT"
    # Everything else the probe observed is kept.
    assert measured.model_copy(update={"disk_free_gib": 400.0}) == manifest


def test_a_missing_or_unmeasurable_volume_leaves_capacity_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = preset()
    for volumes in ((tmp_path, tmp_path / "absent"), ()):
        unknown = on_volumes(manifest, volumes)
        assert unknown.disk_free_gib is None
        assert admit(unknown, gpu=True).reasons == ("capacity_unknown",)
    real = os.statvfs

    def denied(path: os.PathLike[str] | str) -> object:
        if Path(path) == tmp_path:
            raise PermissionError(path)
        return real(path)

    monkeypatch.setattr(os, "statvfs", denied)
    assert on_volumes(manifest, (tmp_path,)).disk_free_gib is None


def test_bounded_fifo_cancel_and_stop(record_property: pytest.RecordProperty) -> None:
    record_property("gate_case_id", "AOS-018-TC03")
    record_property("source_clauses", "AOS-018-F02,AOS-018-F03,AOS-018-AC02,AOS-018-AC03")

    async def scenario() -> None:
        governor = RuntimeGovernor(max_queue=1)
        first = await governor.acquire()
        waiter = asyncio.create_task(governor.acquire(wait_seconds=0.2))
        await asyncio.sleep(0.03)
        assert governor.status()["queued"] == 1
        with pytest.raises(InferenceUnavailable, match="queue_capacity"):
            await governor.acquire()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert governor.status()["queued"] == 0 and governor.active == first
        with pytest.raises(InferenceUnavailable, match="queued_deadline_exceeded"):
            await governor.acquire(wait_seconds=0.05)
        governor.release(first)
        second = await governor.acquire()
        queued = asyncio.create_task(governor.acquire())
        await asyncio.sleep(0.03)
        governor.stop_admissions()
        with pytest.raises(InferenceUnavailable, match="admissions_stopped"):
            await queued
        with pytest.raises(InferenceUnavailable, match="admissions_stopped"):
            await governor.acquire()
        assert governor.active == second
        governor.release(second)
        assert governor.status() == {"active": False, "queued": 0, "admissions_stopped": True}

    asyncio.run(scenario())
