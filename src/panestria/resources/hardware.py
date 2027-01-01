"""Checksum-gated readonly adapter for the attached prototype; no pulls or benchmarks."""

from __future__ import annotations

import glob
import hashlib
import json
import os
import platform
import re
import signal
import subprocess
import sys
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path

from panestria.contracts.hardware import Accelerator, HardwareManifest, HostCapacity

PROBE_SHA256 = "21bf9a12aa2fa499bc09a47b30430a86284aaada5a5bf1c573b9435759500b99"
ZIP_SHA256 = "bf9178cbd7800852e0167452900659f5a8238eb71754aa3b7944117ef35ceba6"
MEMBER = "agentos-skills/skills/hardware-probe/scripts/hwprobe.py"
PRESETS = ("lite-16gb", "omen-8gb", "omen-12gb", "omen-16gb", "mac-studio-512")
PROBE_DEADLINE_SECONDS = 15.0


class ProbeUnavailable(Exception):
    pass


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def _runs_on_battery(root: Path = Path("/")) -> bool:
    """For a laptop without a supply of type Mains, such as one that is charged only through USB-C."""
    for supply in glob.iglob(f"{glob.escape(str(root))}/sys/class/power_supply/*"):  # Nothing, if it may not look.
        kind, status, scope = (_read(Path(supply, name)).strip() for name in ("type", "status", "scope"))
        if (kind, status) == ("Battery", "Discharging") and scope != "Device":  # As the battery of a mouse has.
            return True
    return False


def whole_memory_gib() -> float:
    return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") / 1024**3


def read_host_capacity(root: Path = Path("/")) -> HostCapacity:
    """Memory, cores and mains power, by the same rules as ``HardwareProbe`` but without a new process.

    A value that cannot be read stays unknown. Free disk space also stays unknown here:
    ``resources.admission.on_volumes`` measures it. No accelerator is looked for.
    """

    available = re.search(r"^MemAvailable:\s+(\d+)", _read(root / "proc/meminfo"), re.MULTILINE)
    kib = int(available.group(1)) if available else 0
    supplies = root / "sys/class/power_supply"
    try:
        # Not Path.is_dir: it raises if a folder above may not be opened. The power is then only unknown.
        found = supplies.iterdir() if os.path.isdir(supplies) else iter(())
        mains = next((supply for supply in found if _read(supply / "type").strip() == "Mains"), None)
        on_ac_power = _read(mains / "online").strip() == "1" if mains else False if _runs_on_battery(root) else None
    except OSError:
        raise ProbeUnavailable("probe_failed") from None
    return HostCapacity(
        logical_cores=os.cpu_count(),
        ram_available_gib=round(kib / 1024 / 1024, 1) if kib else None,
        on_ac_power=on_ac_power,
    )


class HardwareProbe:
    def __init__(self, archive: Path, catalog_version: str = "local-ask-v1") -> None:
        self.archive, self.catalog_version = archive, catalog_version

    def collect_cpu(self) -> HardwareManifest:
        if sys.platform != "linux":
            raise ProbeUnavailable("cpu_probe_platform_unsupported")
        # The pinned prototype reads CPU/RAM/power directly on Linux. An owned
        # empty executable search path disables optional accelerator commands;
        # no preset or invented hardware observation substitutes for real data.
        with tempfile.TemporaryDirectory(prefix="panestria-cpu-tools-") as empty:
            manifest = self.collect(tool_path=empty)
        return manifest.model_copy(update={"gpu_status": "NOT_PROBED_CPU_ONLY"})

    def collect(self, *, preset: str | None = None, tool_path: str = "/usr/bin:/bin") -> HardwareManifest:
        if os.geteuid() == 0:
            raise ProbeUnavailable("unprivileged_probe_required")
        if preset is not None and preset not in PRESETS:
            raise ProbeUnavailable("unknown_preset")
        if hashlib.sha256(self.archive.read_bytes()).hexdigest() != ZIP_SHA256:
            raise ProbeUnavailable("probe_archive_mismatch")
        with zipfile.ZipFile(self.archive) as archive:
            source = archive.read(MEMBER)
        if hashlib.sha256(source).hexdigest() != PROBE_SHA256:
            raise ProbeUnavailable("probe_source_mismatch")
        with tempfile.TemporaryDirectory(prefix="panestria-probe-") as folder:
            root = Path(folder)
            script, result = root / "hwprobe.py", root / "observation.json"
            script.write_bytes(source)
            command = [sys.executable, "-I", str(script), "--json", str(result)]
            if preset:
                command += ["--preset", preset]
            try:
                process = subprocess.Popen(
                    command,
                    env={"PATH": tool_path, "HOME": folder, "LANG": "C.UTF-8"},
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                try:
                    process.wait(timeout=PROBE_DEADLINE_SECONDS)
                except BaseException:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    try:
                        process.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        pass  # Uninterruptible kernel I/O cannot be force-reaped.
                    raise
            except (OSError, subprocess.TimeoutExpired):
                raise ProbeUnavailable("probe_timeout_or_unsupported") from None
            if process.returncode or not result.exists() or result.stat().st_size > 65536:
                raise ProbeUnavailable("probe_failed")
            raw = json.loads(result.read_text())["hardware"]
        # Discard prototype model assignments/host-offload budgets: they use total RAM
        # and estimated bandwidth, neither proves foreground fit or actual throughput.
        gpus = tuple(
            Accelerator(
                vendor=g["vendor"],
                name=g["name"],
                total_gib=g.get("vram_gb") or None,
                free_gib=g.get("free_gb"),
                driver=g.get("driver"),
                bandwidth_estimate_gbs=g.get("bandwidth_gbs"),
            )
            for g in raw["gpus"]
        )
        return HardwareManifest(
            observed_at=datetime.now(UTC),
            simulated=preset is not None,
            preset=preset,
            os=raw["os"],
            arch=raw["arch"],
            kernel="SIMULATED" if preset else platform.release(),
            cpu=raw["cpu"],
            logical_cores=raw["logical_cores"],
            ram_total_gib=raw["ram_gb"] or None,
            ram_available_gib=raw["ram_available_gb"],
            disk_free_gib=raw["disk_free_gb"],
            accelerators=gpus,
            # The pinned program knows only supplies of type Mains.
            on_ac_power=False
            if raw["on_ac_power"] is None and preset is None and _runs_on_battery()
            else raw["on_ac_power"],
            gpu_status="OBSERVED" if gpus else "NONE_OR_UNSUPPORTED",
            probe_sha256=PROBE_SHA256,
            catalog_version=self.catalog_version,
        )
