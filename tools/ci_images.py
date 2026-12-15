"""Prepare the pinned images a CI lane needs, retrying a registry timeout.

Trusted setup that runs before any sandbox or database test. Workers launch with
``pull=never`` and the database fixtures start their image by digest, so a
missing image fails every test at setup. A registry timeout is transient: on
2026-12-11 one failed the worker-image step in three lanes of the nightly run
and all 506 database-backed tests of a fourth. Each pull is retried with a
backoff, then the step fails with one line naming the image step.

No reference is repeated here. The worker image is the one
``panestria sandbox prepare-image`` pins. The test database image is read from
the two fixture files, which must name the same digest.
"""

from __future__ import annotations

import re
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFTEST = ROOT / "tests/integration/conftest.py"
COMPOSE = ROOT / "tests/fixtures/compose.r0-tests.yaml"

_REFERENCE = r"postgres@sha256:[0-9a-f]{64}"
_CONFTEST_PIN = re.compile(rf'^IMAGE = "({_REFERENCE})"$', re.MULTILINE)
_COMPOSE_PIN = re.compile(rf"^\s+image: ({_REFERENCE})$", re.MULTILINE)

# Waits between attempts. Four attempts span about 100 seconds of backoff.
BACKOFF_SECONDS = (10.0, 30.0, 60.0)
ATTEMPT_TIMEOUT_SECONDS = 300.0
INSPECT_TIMEOUT_SECONDS = 10.0

Runner = Callable[[Sequence[str], float], int]


class ImagePinError(Exception):
    """The fixtures do not name one digest-pinned database image."""


def database_image(conftest: Path = CONFTEST, compose: Path = COMPOSE) -> str:
    """Return the database image both fixtures pin, or refuse if they disagree."""
    pins = []
    for path, pattern in ((conftest, _CONFTEST_PIN), (compose, _COMPOSE_PIN)):
        found = pattern.findall(path.read_text(encoding="utf-8"))
        if len(found) != 1:
            raise ImagePinError(f"{path.name}: expected one digest-pinned postgres image, found {len(found)}")
        pins.append(found[0])
    if pins[0] != pins[1]:
        raise ImagePinError("test fixtures pin different database images")
    return str(pins[0])


def _run(command: Sequence[str], timeout: float) -> int:
    """Exit status of one attempt. A hung or missing command is a failed attempt."""
    try:
        return subprocess.run(list(command), timeout=timeout, check=False).returncode
    except subprocess.TimeoutExpired:
        return 124
    except FileNotFoundError:
        return 127


def retry(
    label: str,
    command: Sequence[str],
    *,
    run: Runner = _run,
    sleep: Callable[[float], None] = time.sleep,
    backoff: Sequence[float] = BACKOFF_SECONDS,
    timeout: float = ATTEMPT_TIMEOUT_SECONDS,
) -> int:
    """Run ``command`` until it succeeds or the attempts run out; return its last status."""
    attempts = len(backoff) + 1
    status = 1
    for attempt in range(1, attempts + 1):
        status = run(command, timeout)
        if status == 0:
            return 0
        print(f"ci_images: {label} failed (attempt {attempt} of {attempts}, exit {status})", file=sys.stderr)
        if attempt < attempts:
            sleep(backoff[attempt - 1])
    return status


def prepare(*, run: Runner = _run, sleep: Callable[[float], None] = time.sleep) -> int:
    """Prepare the worker image, then the test database image. Return 0 only if both are present."""
    worker = [sys.executable, "-m", "panestria.cli.main", "sandbox", "prepare-image"]
    status = retry("worker image", worker, run=run, sleep=sleep)
    if status != 0:
        return status
    database = database_image()
    # Already present means no registry call at all, as with the worker image.
    if run(["docker", "image", "inspect", "--format", "{{.Id}}", database], INSPECT_TIMEOUT_SECONDS) == 0:
        return 0
    return retry("test database image", ["docker", "pull", database], run=run, sleep=sleep)


def main() -> int:
    try:
        return prepare()
    except ImagePinError as error:
        print(f"ci_images: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
