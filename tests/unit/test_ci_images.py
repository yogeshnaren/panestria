"""CI prepares its pinned images through one retrying, time-boxed step."""

from __future__ import annotations

import importlib.util
import re
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/ci.yml"
DIGEST_A = "postgres@sha256:" + "a" * 64
DIGEST_B = "postgres@sha256:" + "b" * 64
FAR = 1e9  # A deadline no scripted run reaches.
# An explicit schedule, so the tests of the loop do not move with the shipped numbers.
WAITS = (10.0, 30.0, 60.0)
LIMIT = 300.0


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"tools/{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ci_images = _load("ci_images")


class Clock:
    """A monotonic clock that only moves when an attempt or a wait says so."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class Runner:
    """Replays scripted exit statuses and records every command and timeout.

    With a clock, each command takes ``seconds`` or its timeout, whichever is shorter.
    """

    def __init__(self, statuses: Sequence[int], *, clock: Clock | None = None, seconds: float = 0.0) -> None:
        self.statuses = list(statuses)
        self.calls: list[tuple[list[str], float]] = []
        self.clock, self.seconds = clock, seconds

    def __call__(self, command: Sequence[str], timeout: float) -> int:
        self.calls.append((list(command), timeout))
        if self.clock is not None:
            self.clock.now += min(self.seconds, timeout)
        return self.statuses.pop(0)


def _retry(label: str, runner: Runner, **overrides: Any) -> int:
    settings: dict[str, Any] = {"deadline": FAR, "run": runner, "backoff": WAITS, "timeout": LIMIT}
    return ci_images.retry(label, ["pull"], **{**settings, **overrides})


def _fixtures(tmp_path: Path, conftest_pin: str, compose_pin: str) -> tuple[Path, Path]:
    conftest = tmp_path / "conftest.py"
    conftest.write_text(f'ROOT = 1\nIMAGE = "{conftest_pin}"\n', encoding="utf-8")
    compose = tmp_path / "compose.yaml"
    compose.write_text(f"services:\n  postgres:\n    image: {compose_pin}\n", encoding="utf-8")
    return conftest, compose


def _alive(pid: int) -> bool:
    """False once the process is gone, a zombie awaiting its reaper (Z) or just being removed after that (X)."""
    try:
        return Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0] not in {"Z", "X"}
    except (FileNotFoundError, ProcessLookupError):
        return False


def test_the_real_fixtures_pin_one_database_image_by_digest() -> None:
    image = ci_images.database_image()
    assert re.fullmatch(r"postgres@sha256:[0-9a-f]{64}", image)
    assert f'IMAGE = "{image}"' in ci_images.CONFTEST.read_text(encoding="utf-8")
    assert f"image: {image}" in ci_images.COMPOSE.read_text(encoding="utf-8")


def test_fixtures_that_pin_different_images_are_refused(tmp_path: Path) -> None:
    conftest, compose = _fixtures(tmp_path, DIGEST_A, DIGEST_B)
    with pytest.raises(ci_images.ImagePinError, match="different database images"):
        ci_images.database_image(conftest, compose)
    assert ci_images.database_image(*_fixtures(tmp_path, DIGEST_A, DIGEST_A)) == DIGEST_A


@pytest.mark.parametrize("unpinned", ["postgres:16", "postgres@sha256:abc", "postgres"])
def test_a_reference_without_a_full_digest_is_refused(tmp_path: Path, unpinned: str) -> None:
    conftest, compose = _fixtures(tmp_path, unpinned, DIGEST_A)
    with pytest.raises(ci_images.ImagePinError, match=r"conftest\.py: expected one digest-pinned"):
        ci_images.database_image(conftest, compose)
    conftest, compose = _fixtures(tmp_path, DIGEST_A, unpinned)
    with pytest.raises(ci_images.ImagePinError, match=r"compose\.yaml: expected one digest-pinned"):
        ci_images.database_image(conftest, compose)


def test_a_first_success_runs_once_and_never_waits() -> None:
    runner, waits = Runner([0]), []
    assert _retry("worker image", runner, sleep=waits.append) == 0
    assert runner.calls == [(["pull"], LIMIT)]
    assert waits == []


def test_transient_failures_back_off_then_succeed(capsys: pytest.CaptureFixture[str]) -> None:
    runner, waits = Runner([1, 124, 0]), []
    assert _retry("test database image", runner, sleep=waits.append) == 0
    assert len(runner.calls) == 3
    assert waits == [10.0, 30.0]
    assert capsys.readouterr().err.splitlines() == [
        "ci_images: test database image failed (attempt 1 of 4, exit 1)",
        "ci_images: test database image failed (attempt 2 of 4, exit 124)",
    ]


def test_a_persistent_failure_stops_after_its_attempts_with_the_last_status() -> None:
    runner, waits = Runner([1, 1, 1, 125]), []
    assert _retry("worker image", runner, sleep=waits.append) == 125
    assert len(runner.calls) == 4
    # No wait after the last attempt: the step fails as soon as it is known.
    assert waits == [10.0, 30.0, 60.0]


def test_retries_stop_when_the_budget_cannot_fit_another_wait(capsys: pytest.CaptureFixture[str]) -> None:
    # Each attempt takes 50 seconds: 50, wait 10, 110. A 30 second wait would pass 120.
    clock = Clock()
    runner = Runner([1, 1, 1, 1], clock=clock, seconds=50.0)
    assert _retry("worker image", runner, deadline=120.0, sleep=clock.sleep, clock=clock) == 1
    assert len(runner.calls) == 2
    assert clock.now == 110.0
    assert capsys.readouterr().err.splitlines()[-1] == (
        "ci_images: worker image stopped: no time left for another attempt"
    )


def test_an_attempt_gets_no_more_time_than_the_budget_has_left() -> None:
    clock = Clock()
    runner = Runner([1, 0], clock=clock, seconds=150.0)
    assert _retry("worker image", runner, deadline=450.0, sleep=clock.sleep, clock=clock) == 0
    # First attempt: the full limit. Second: 450 - 150 - 10 = 290 seconds are left.
    assert [timeout for _, timeout in runner.calls] == [LIMIT, 290.0]


def test_a_spent_budget_starts_no_attempt_and_fails(capsys: pytest.CaptureFixture[str]) -> None:
    clock = Clock()
    clock.now = 5.0
    runner = Runner([])
    assert _retry("test database image", runner, deadline=5.0, clock=clock) == 1
    assert runner.calls == []
    assert capsys.readouterr().err == "ci_images: test database image stopped: the image budget is spent\n"


def test_the_shipped_schedule_gives_the_recorded_outage_every_attempt() -> None:
    # On 2026-12-11 each failed pull took about 18 seconds. A pull that works takes 5 to 15.
    clock = Clock()
    runner = Runner([1, 1, 1, 0], clock=clock, seconds=18.0)
    status = ci_images.retry(
        "worker image", ["pull"], deadline=ci_images.BUDGET_SECONDS, run=runner, sleep=clock.sleep, clock=clock
    )
    assert status == 0
    assert len(runner.calls) == len(ci_images.BACKOFF_SECONDS) + 1 == 4
    assert runner.calls[-1][1] >= 30.0


def test_a_registry_that_never_answers_cannot_run_past_the_budget() -> None:
    clock = Clock()
    runner = Runner([124] * 8, clock=clock, seconds=FAR)
    assert ci_images.prepare(run=runner, sleep=clock.sleep, clock=clock) == 124
    assert len(runner.calls) >= 2
    assert clock.now <= ci_images.BUDGET_SECONDS
    assert all(timeout <= ci_images.ATTEMPT_TIMEOUT_SECONDS for _, timeout in runner.calls)


def test_the_image_budget_is_a_small_share_of_the_shortest_lane() -> None:
    lanes = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    shortest = min(lanes[name]["timeout-minutes"] for name in ("behavioral", "hermeticity")) * 60
    # The tests need the rest: the slowest lane used about two thirds of its limit.
    assert ci_images.BUDGET_SECONDS <= shortest / 5


def test_a_hung_or_missing_command_is_a_failed_attempt_not_a_crash() -> None:
    hung = [sys.executable, "-c", "import time; time.sleep(30)"]
    assert ci_images._run(hung, 0.2) == 124
    assert ci_images._run(["panestria-no-such-command"], 5) == 127
    assert ci_images._run([sys.executable, "-c", "raise SystemExit(3)"], 30) == 3


def test_a_timed_out_attempt_takes_its_child_processes_with_it(tmp_path: Path) -> None:
    # Like the worker step: a parent that starts the real pull as its own child.
    record = tmp_path / "child.pid"
    parent = f"sleep 60 & echo $! > '{record}'; wait"
    assert ci_images._run(["sh", "-c", parent], 2.0) == 124
    child = int(record.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 10
    while _alive(child) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _alive(child)


def test_prepare_pulls_the_worker_image_then_the_pinned_database_image() -> None:
    # Worker image prepared, database image absent, pull fails once then succeeds.
    runner, waits = Runner([0, 1, 1, 0]), []
    assert ci_images.prepare(run=runner, sleep=waits.append) == 0
    image = ci_images.database_image()
    assert [command for command, _ in runner.calls] == [
        [sys.executable, "-m", "panestria.cli.main", "sandbox", "prepare-image"],
        ["docker", "image", "inspect", "--format", "{{.Id}}", image],
        ["docker", "pull", image],
        ["docker", "pull", image],
    ]
    assert waits == [ci_images.BACKOFF_SECONDS[0]]


def test_prepare_makes_no_registry_call_for_a_database_image_already_present() -> None:
    runner = Runner([0, 0])
    assert ci_images.prepare(run=runner, sleep=lambda _: None) == 0
    assert [command[:3] for command, _ in runner.calls] == [
        [sys.executable, "-m", "panestria.cli.main"],
        ["docker", "image", "inspect"],
    ]


def test_prepare_stops_at_a_worker_image_that_cannot_be_prepared() -> None:
    runner = Runner([2, 2, 2, 2])
    assert ci_images.prepare(run=runner, sleep=lambda _: None) == 2
    assert len(runner.calls) == 4
    assert all(command[-1] == "prepare-image" for command, _ in runner.calls)


def test_both_images_share_one_budget() -> None:
    # Each command takes 30 seconds, well under the attempt limit. The worker image
    # fails once and then succeeds, and the check for the database image takes its
    # 10 seconds. That leaves the pull 20 seconds and no second attempt.
    wait = ci_images.BACKOFF_SECONDS[0]
    budget = 30.0 + wait + 30.0 + ci_images.INSPECT_TIMEOUT_SECONDS + 20.0
    clock = Clock()
    runner = Runner([1, 0, 1, 1], clock=clock, seconds=30.0)
    assert ci_images.prepare(run=runner, sleep=clock.sleep, clock=clock, budget=budget) == 1
    assert runner.calls[-1] == (["docker", "pull", ci_images.database_image()], 20.0)
    assert len(runner.calls) == 4
    assert clock.now == budget


def test_every_lane_that_runs_container_tests_prepares_images_through_the_tool() -> None:
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    commands = {name: [step.get("run", "") for step in job.get("steps", [])] for name, job in jobs.items()}
    for lane in ("behavioral", "hermeticity"):
        assert sum("tools/ci_images.py" in run for run in commands[lane]) == 1, lane
    # A bare, single-attempt pull in any job's commands would bring the failure back.
    for name, runs in commands.items():
        for run in runs:
            assert "sandbox prepare-image" not in run, name
            assert "docker pull" not in run, name
