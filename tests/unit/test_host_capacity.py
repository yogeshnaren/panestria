"""Reading the hardware directly admits exactly what the pinned probe admits, on any machine."""

from __future__ import annotations

import json
import os
import sys
import types
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from panestria.assets import skills_archive
from panestria.contracts.hardware import HardwareManifest
from panestria.resources import admission, hardware
from panestria.resources.admission import admit, on_volumes
from panestria.resources.hardware import MEMBER, HardwareProbe, ProbeUnavailable, read_host_capacity
from panestria.resources.storage import GIB, Capacity

MAINS_ON, MAINS_OFF = {"type": "Mains\n", "online": "1\n"}, {"type": "Mains\n", "online": "0\n"}
BATTERY = {"type": "Battery\n", "status": "Full\n"}


def machine(root: Path, available_kib: int | None, supplies: dict[str, dict[str, str]] | None) -> Path:
    (root / "proc").mkdir(parents=True)
    lines = ["MemTotal:       32000000 kB", "MemFree:          100000 kB"]
    lines += [] if available_kib is None else [f"MemAvailable:   {available_kib} kB"]
    (root / "proc/meminfo").write_text("\n".join([*lines, "Buffers:  1 kB", ""]))
    if supplies is not None:
        folder = root / "sys/class/power_supply"
        folder.mkdir(parents=True)
        for name, files in supplies.items():
            (folder / name).mkdir()
            for file, content in files.items():
                (folder / name / file).write_bytes(os.fsencode(content))
    return root


def pinned_probe(root: Path, cores: int | None) -> HardwareManifest:
    """The pinned program itself, but it finds ``root`` where it looks for the machine's files."""

    def inside(function: Callable[..., Any]) -> Callable[..., Any]:
        return lambda path, *args, **options: function(f"{root}{path}", *args, **options)

    with zipfile.ZipFile(skills_archive()) as archive:
        source = archive.read(MEMBER)
    program = types.ModuleType("pinned_probe")
    sys.modules[program.__name__] = program  # Its dataclasses look themselves up there.
    try:
        exec(compile(source, MEMBER, "exec"), program.__dict__)  # noqa: S102
    finally:
        del sys.modules[program.__name__]
    path = types.SimpleNamespace(isdir=inside(os.path.isdir), expanduser=os.path.expanduser)
    program.__dict__["os"] = types.SimpleNamespace(path=path, listdir=inside(os.listdir), cpu_count=lambda: cores)
    program.__dict__["read"] = inside(program.__dict__["read"])
    program.__dict__["run"] = lambda *_args, **_options: None
    seen = program.__dict__["probe"]()
    # The same fields as in HardwareProbe.collect.
    return HardwareManifest(
        observed_at=datetime.now(UTC),
        simulated=False,
        os=seen.os,
        arch=seen.arch,
        kernel="synthetic",
        cpu=seen.cpu or "synthetic",
        logical_cores=seen.logical_cores,
        ram_total_gib=seen.ram_gb or None,
        ram_available_gib=seen.ram_available_gb,
        disk_free_gib=seen.disk_free_gb,
        accelerators=(),
        on_ac_power=seen.on_ac_power,
        gpu_status="NOT_PROBED_CPU_ONLY",
        probe_sha256=hardware.PROBE_SHA256,
        catalog_version="synthetic",
    )


GIB_IN_KIB = 1024 * 1024
MACHINES: dict[str, tuple[int | None, dict[str, dict[str, str]] | None, int | None, float | None, str]] = {
    # Name: available memory, power supplies, cores, free disk space, the expected reason
    "laptop on mains": (8 * GIB_IN_KIB, {"AC": MAINS_ON, "BAT0": BATTERY}, 8, 50.0, "coarse"),
    "laptop on battery": (8 * GIB_IN_KIB, {"AC": MAINS_OFF, "BAT0": BATTERY}, 8, 50.0, "battery"),
    "mains without a state": (8 * GIB_IN_KIB, {"AC": {"type": "Mains"}}, 8, 50.0, "battery"),
    "only a battery": (8 * GIB_IN_KIB, {"BAT0": BATTERY}, 8, 50.0, "coarse"),
    "desktop": (8 * GIB_IN_KIB, {}, 8, 50.0, "coarse"),
    "container without power files": (8 * GIB_IN_KIB, None, 8, 50.0, "coarse"),
    # Which of several is found first depends on the folder. Both have to choose the same one.
    "two mains, one is on": (8 * GIB_IN_KIB, {"AC": MAINS_ON, "ADP1": MAINS_OFF}, 8, 50.0, ""),
    "two mains, the other one is on": (8 * GIB_IN_KIB, {"AC": MAINS_OFF, "ADP1": MAINS_ON}, 8, 50.0, ""),
    "a type that is not UTF-8": (8 * GIB_IN_KIB, {"AC": {"type": "Mains\udcff\n", "online": "0"}}, 8, 50.0, "battery"),
    "memory just enough": (round(4.46 * GIB_IN_KIB), {"AC": MAINS_ON}, 8, 50.0, "coarse"),
    "memory just too low": (round(4.44 * GIB_IN_KIB), {"AC": MAINS_ON}, 8, 50.0, "foreground_ram"),
    "almost no memory": (1, {"AC": MAINS_ON}, 8, 50.0, "foreground_ram"),
    "no memory": (0, {"AC": MAINS_ON}, 8, 50.0, "capacity_unknown"),
    "memory unknown": (None, {"AC": MAINS_ON}, 8, 50.0, "capacity_unknown"),
    "disk full": (8 * GIB_IN_KIB, {"AC": MAINS_ON}, 8, 1.99, "disk_pressure"),
    "disk just enough": (8 * GIB_IN_KIB, {"AC": MAINS_ON}, 8, 2.0, "coarse"),
    "disk unknown": (8 * GIB_IN_KIB, {"AC": MAINS_ON}, 8, None, "capacity_unknown"),
    "few cores": (8 * GIB_IN_KIB, {"AC": MAINS_ON}, 3, 50.0, "cpu_headroom"),
    "cores unknown": (8 * GIB_IN_KIB, {"AC": MAINS_ON}, None, 50.0, "cpu_headroom"),
}


@pytest.mark.parametrize("name", MACHINES)
def test_the_decision_equals_the_one_of_the_pinned_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    memory, supplies, cores, disk, reason = MACHINES[name]
    root = machine(tmp_path / "machine", memory, supplies)
    free = Capacity("UNKNOWN") if disk is None else Capacity("OBSERVED", 1, 100 * GIB, 0, round(disk * GIB), 0, 0.0)
    monkeypatch.setattr(admission, "capacity", lambda _path: free)
    monkeypatch.setattr(hardware.os, "cpu_count", lambda: cores)
    direct = on_volumes(read_host_capacity(root), (tmp_path,))
    pinned = on_volumes(pinned_probe(root, cores), (tmp_path,))
    for fact in ("ram_available_gib", "logical_cores", "on_ac_power", "disk_free_gib"):
        assert getattr(direct, fact) == getattr(pinned, fact), fact
    for require_ac_power in (False, True):
        for gpu in (False, True):
            decision = admit(direct, gpu=gpu, require_ac_power=require_ac_power)
            assert decision == admit(pinned, gpu=gpu, require_ac_power=require_ac_power)
    assert admit(direct, gpu=False).reasons[0].startswith(reason)


@pytest.mark.parametrize(
    "supplies,on_ac_power",
    [
        ({"BAT0": {"type": "Battery\n", "status": "Discharging\n"}}, False),
        ({"BAT0": {"type": "Battery\n", "status": "Charging\n"}}, None),
        ({"BAT0": BATTERY, "BAT1": {"type": "Battery\n", "status": "Discharging\n"}}, False),
        ({"BAT0": {"type": "Battery\n", "status": "Discharging\n"}, "BAT1": BATTERY}, False),
        ({"mouse": {"type": "Battery\n", "status": "Discharging\n", "scope": "Device\n"}}, None),
        ({"AC": MAINS_ON, "BAT0": {"type": "Battery\n", "status": "Discharging\n"}}, True),
    ],
    ids=[
        "USB-C laptop on battery",
        "USB-C laptop that charges",
        "second battery in use",
        "first battery in use",
        "desktop with a wireless mouse",
        "mains decide",
    ],
)
def test_a_laptop_without_a_mains_supply_shows_its_battery(
    tmp_path: Path, supplies: dict[str, dict[str, str]], on_ac_power: bool | None
) -> None:
    root = machine(tmp_path / "machine", 8 * GIB_IN_KIB, supplies)
    assert read_host_capacity(root).on_ac_power is on_ac_power


@pytest.mark.parametrize("answer,on_ac_power", [(None, False), (True, True), (False, False)])
def test_only_a_missing_answer_of_the_pinned_probe_is_filled_in(
    monkeypatch: pytest.MonkeyPatch, answer: bool | None, on_ac_power: bool
) -> None:
    loads, probe = json.loads, HardwareProbe(skills_archive())
    monkeypatch.setattr(
        hardware.json, "loads", lambda text: {"hardware": loads(text)["hardware"] | {"on_ac_power": answer}}
    )
    monkeypatch.setattr(hardware, "_runs_on_battery", lambda: True)
    assert probe.collect_cpu().on_ac_power is on_ac_power
    assert probe.collect(preset="omen-8gb").on_ac_power is answer  # A simulated computer has no battery.


@pytest.mark.skipif(os.geteuid() == 0, reason="Nothing is closed to root")
def test_power_files_below_a_closed_folder_are_unknown(tmp_path: Path) -> None:
    root = machine(tmp_path / "machine", 8 * GIB_IN_KIB, {"AC": MAINS_OFF})
    closed = root / "sys/class"
    closed.chmod(0)
    try:
        assert read_host_capacity(root).on_ac_power is pinned_probe(root, 8).on_ac_power is None
    finally:
        closed.chmod(0o700)


def test_power_files_that_cannot_be_listed_refuse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = machine(tmp_path / "machine", 8 * GIB_IN_KIB, {"AC": MAINS_ON})

    def refused(_path: Path) -> None:
        raise PermissionError

    monkeypatch.setattr(Path, "iterdir", refused)
    with pytest.raises(ProbeUnavailable, match="probe_failed"):
        read_host_capacity(root)


@pytest.mark.skipif(sys.platform != "linux" or os.geteuid() == 0, reason="The pinned probe refuses to run here")
def test_this_machine_gives_the_same_facts() -> None:
    pinned, direct = HardwareProbe(skills_archive()).collect_cpu(), read_host_capacity()
    assert direct.logical_cores == pinned.logical_cores and direct.on_ac_power == pinned.on_ac_power
    assert direct.ram_available_gib is not None and pinned.ram_available_gib is not None
    assert abs(direct.ram_available_gib - pinned.ram_available_gib) < 4  # Other programs run meanwhile.
