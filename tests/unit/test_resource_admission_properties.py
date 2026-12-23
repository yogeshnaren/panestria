"""Property tests for coarse Ask admission: what may be admitted, and what cannot decide it."""

from __future__ import annotations

from datetime import UTC, datetime

from hypothesis import given
from hypothesis import strategies as st

from panestria.contracts.hardware import Accelerator, HardwareManifest
from panestria.resources.admission import admit
from panestria.resources.hardware import PROBE_SHA256

GIB_VALUES = st.none() | st.floats(min_value=0, max_value=128, allow_nan=False)
ACCELERATORS = st.lists(
    st.builds(Accelerator, vendor=st.just("fixture"), name=st.just("fixture"), free_gib=GIB_VALUES),
    max_size=2,
).map(tuple)
MANIFESTS = st.builds(
    HardwareManifest,
    observed_at=st.just(datetime(2026, 12, 1, tzinfo=UTC)),
    simulated=st.just(False),
    os=st.just("Linux"),
    arch=st.just("fixture"),
    kernel=st.just("fixture"),
    cpu=st.just("fixture"),
    logical_cores=st.none() | st.integers(min_value=1, max_value=64),
    ram_available_gib=GIB_VALUES,
    disk_free_gib=GIB_VALUES,
    accelerators=ACCELERATORS,
    on_ac_power=st.none() | st.booleans(),
    thermal_state=st.sampled_from(("UNKNOWN", "NORMAL", "HOT")),
    gpu_status=st.just("OBSERVED"),
    probe_sha256=st.just(PROBE_SHA256),
    catalog_version=st.just("property-fixture"),
)
DECISIONS = {"PERMIT", "WAIT", "UNAVAILABLE"}


@given(MANIFESTS, st.booleans(), st.booleans(), st.booleans())
def test_a_permit_keeps_every_coarse_cap_and_never_runs_on_battery(manifest, gpu, foreground, require_ac_power):
    decision = admit(manifest, gpu=gpu, foreground_active=foreground, require_ac_power=require_ac_power)
    assert decision.decision in DECISIONS and len(decision.reasons) == 1
    assert not decision.gpu_partition_guaranteed
    if decision.decision != "PERMIT":
        return
    assert manifest.ram_available_gib is not None
    assert manifest.ram_available_gib >= 2.5 + (2.0 if foreground else 1.0)
    assert manifest.disk_free_gib is not None and manifest.disk_free_gib >= 2.0
    assert manifest.logical_cores is not None and manifest.logical_cores >= 4
    assert manifest.on_ac_power is not False
    assert manifest.on_ac_power is True or not require_ac_power
    if gpu:
        assert any(g.free_gib is not None and g.free_gib >= 3.5 for g in manifest.accelerators)


@given(MANIFESTS, st.booleans(), st.booleans())
def test_unknown_power_is_treated_as_mains_unless_ac_power_is_required(manifest, gpu, foreground):
    unknown = manifest.model_copy(update={"on_ac_power": None})
    mains = manifest.model_copy(update={"on_ac_power": True})
    assert admit(unknown, gpu=gpu, foreground_active=foreground) == admit(mains, gpu=gpu, foreground_active=foreground)
    strict = admit(unknown, gpu=gpu, foreground_active=foreground, require_ac_power=True)
    assert strict.decision != "PERMIT"
    if admit(mains, gpu=gpu, foreground_active=foreground).decision == "PERMIT":
        assert (strict.decision, strict.reasons) == ("UNAVAILABLE", ("power_unknown_ac_required",))


@given(MANIFESTS, st.booleans(), st.booleans(), st.booleans())
def test_observed_battery_is_never_admitted(manifest, gpu, foreground, require_ac_power):
    battery = manifest.model_copy(update={"on_ac_power": False})
    decision = admit(battery, gpu=gpu, foreground_active=foreground, require_ac_power=require_ac_power)
    assert decision.decision != "PERMIT"


@given(MANIFESTS, st.booleans(), st.booleans(), st.booleans())
def test_the_unobserved_thermal_state_never_changes_a_decision(manifest, gpu, foreground, require_ac_power):
    decisions = {
        admit(
            manifest.model_copy(update={"thermal_state": state}),
            gpu=gpu,
            foreground_active=foreground,
            require_ac_power=require_ac_power,
        )
        for state in ("UNKNOWN", "NORMAL", "HOT")
    }
    assert len(decisions) == 1
