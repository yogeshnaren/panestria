"""``make perf`` works: every part except the model runs with tiny amounts, and nothing is left behind."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
pytestmark = [pytest.mark.docker_boundary, pytest.mark.requires_nonroot]
# These two need the local model, which CI does not have.
WITH_MODEL = {"answer", "answer_cpu", "answer_after_break", "answer_after_break_cpu"}


def documented() -> set[str]:
    table = (ROOT / "docs/testing/BENCHMARK.md").read_text().split("|---|---|\n")[1].split("\n\n")[0]
    return {name for line in table.splitlines() for name in re.findall(r"`(\w+)`", line.split("|")[1])}


def test_every_part_runs_and_every_documented_measure_is_taken(tmp_path: Path) -> None:
    output = tmp_path / "perf.json"
    ran = subprocess.run(
        [sys.executable, "tools/perf", "--quick", "--output", str(output)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=400,
        check=False,
    )
    assert ran.returncode == 0, ran.stdout + ran.stderr
    body = json.loads(output.read_text())
    values = {result["name"]: result["value"] for result in body["results"]}
    assert set(values) == documented() - WITH_MODEL
    # The health check's cost is a small difference between two noisy numbers, so it can be 0 in a quick run.
    assert all(value > 0 for name, value in values.items() if name != "health_check"), values
    # A result can be shown to others: it holds no path, and so no name of a person or a folder.
    assert "/home/" not in output.read_text() and str(tmp_path) not in output.read_text()


def test_a_failed_measurement_removes_its_container() -> None:
    spec = importlib.util.spec_from_file_location("perf_common", ROOT / "tools/perf/common.py")
    assert spec is not None and spec.loader is not None
    common = sys.modules["perf_common"] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(common)
    service = common.compose_database()
    environment = [f"--env={key}={value}" for key, value in service["environment"].items()]
    with pytest.raises(ZeroDivisionError):
        with common.container(*environment, service["image"], purpose="test") as identity:
            raise ZeroDivisionError
    assert subprocess.run(["docker", "inspect", identity], capture_output=True, check=False).returncode != 0
