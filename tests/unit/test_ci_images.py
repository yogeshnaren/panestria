"""CI prepares its pinned images through one retrying step."""

from __future__ import annotations

import importlib.util
import re
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/ci.yml"
DIGEST_A = "postgres@sha256:" + "a" * 64
DIGEST_B = "postgres@sha256:" + "b" * 64


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"tools/{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ci_images = _load("ci_images")


class Runner:
    """Replays scripted exit statuses and records every command and timeout."""

    def __init__(self, statuses: Sequence[int]) -> None:
        self.statuses = list(statuses)
        self.calls: list[tuple[list[str], float]] = []

    def __call__(self, command: Sequence[str], timeout: float) -> int:
        self.calls.append((list(command), timeout))
        return self.statuses.pop(0)


def _fixtures(tmp_path: Path, conftest_pin: str, compose_pin: str) -> tuple[Path, Path]:
    conftest = tmp_path / "conftest.py"
    conftest.write_text(f'ROOT = 1\nIMAGE = "{conftest_pin}"\n', encoding="utf-8")
    compose = tmp_path / "compose.yaml"
    compose.write_text(f"services:\n  postgres:\n    image: {compose_pin}\n", encoding="utf-8")
    return conftest, compose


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
    assert ci_images.retry("worker image", ["true"], run=runner, sleep=waits.append) == 0
    assert runner.calls == [(["true"], ci_images.ATTEMPT_TIMEOUT_SECONDS)]
    assert waits == []


def test_transient_failures_back_off_then_succeed(capsys: pytest.CaptureFixture[str]) -> None:
    runner, waits = Runner([1, 124, 0]), []
    assert ci_images.retry("test database image", ["pull"], run=runner, sleep=waits.append) == 0
    assert len(runner.calls) == 3
    assert waits == [10.0, 30.0]
    assert capsys.readouterr().err.splitlines() == [
        "ci_images: test database image failed (attempt 1 of 4, exit 1)",
        "ci_images: test database image failed (attempt 2 of 4, exit 124)",
    ]


def test_a_persistent_failure_stops_after_four_attempts_with_its_last_status() -> None:
    runner, waits = Runner([1, 1, 1, 125]), []
    assert ci_images.retry("worker image", ["pull"], run=runner, sleep=waits.append) == 125
    assert len(runner.calls) == 4
    # No wait after the last attempt: the step fails as soon as it is known.
    assert waits == [10.0, 30.0, 60.0]


def test_a_hung_or_missing_command_is_a_failed_attempt_not_a_crash() -> None:
    hung = [sys.executable, "-c", "import time; time.sleep(30)"]
    assert ci_images._run(hung, 0.2) == 124
    assert ci_images._run(["panestria-no-such-command"], 5) == 127
    assert ci_images._run([sys.executable, "-c", "raise SystemExit(3)"], 30) == 3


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
    assert waits == [10.0]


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
    assert all(command[-1] == "prepare-image" for command, _ in runner.calls)


def test_every_lane_that_prepares_images_uses_the_retrying_step() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")
    # The behavioral and hermeticity jobs each prepare images once.
    assert workflow.count("uv run --frozen python tools/ci_images.py") == 2
    # A bare pull would bring back the single-attempt failure.
    assert "panestria sandbox prepare-image" not in workflow
    assert "docker pull" not in workflow
