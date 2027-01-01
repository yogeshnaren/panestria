"""Pretend that the machine has other hardware."""

from __future__ import annotations

import pytest

from panestria.api import local_server
from panestria.contracts.hardware import HardwareManifest


def pretend_hardware(monkeypatch: pytest.MonkeyPatch, manifest: HardwareManifest) -> None:
    """For the start of the server, which runs the pinned probe, and for each Ask, which reads directly."""
    monkeypatch.setattr(local_server.HardwareProbe, "collect_cpu", lambda self: manifest)
    monkeypatch.setattr(local_server, "local_model_refusal", lambda: None)
    monkeypatch.setattr(local_server, "read_host_capacity", lambda: manifest)
