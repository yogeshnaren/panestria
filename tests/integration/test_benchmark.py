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
# These need the local model, which CI does not have.
WITH_MODEL = {
    name + end
    for name in ("answer", "answer_after_break", "answer_after_writing")
    for end in ("", "_first_text", "_cpu")
}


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
    # The health check costs so little that a quick run can miss it. An idle stream should need no new connection.
    may_be_zero = {"health_check", "stream_connections"}
    assert all(value > 0 for name, value in values.items() if name not in may_be_zero), values
    # A result can be shown to others: it holds no path, and so no name of a person or a folder.
    assert "/home/" not in output.read_text() and str(tmp_path) not in output.read_text()


def test_a_failed_measurement_removes_its_container() -> None:
    spec = importlib.util.spec_from_file_location("perf_common", ROOT / "tools/perf/common.py")
    assert spec is not None and spec.loader is not None
    common = sys.modules["perf_common"] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(common)
    service = common.compose_database()
    with pytest.raises(ZeroDivisionError):
        with common.container(*common.run_arguments(service), purpose="test") as identity:
            raise ZeroDivisionError
    assert subprocess.run(["docker", "inspect", identity], capture_output=True, check=False).returncode != 0


def test_each_question_for_the_model_gets_its_own_three_memories(tmp_path: Path) -> None:
    code = (
        "import sys; sys.path.insert(0, 'tools/perf')\n"
        "import ask, common, pathlib\n"
        "with common.database() as db: ask.prepare(db.url, pathlib.Path(sys.argv[1]))"
    )
    ran = subprocess.run([sys.executable, "-c", code, str(tmp_path)], cwd=ROOT, capture_output=True, text=True)
    assert ran.returncode == 0, ran.stderr
