"""Prepare the pinned images a CI lane needs, retrying a registry timeout.

Trusted setup that runs before any sandbox or database test. Workers launch with
``pull=never`` and the database fixtures start their image by digest, so a
missing image fails every test at setup. A registry timeout is transient: on
2026-12-11 one failed the worker-image step in three lanes of the nightly run
and all 506 database-backed tests of a fourth, while other lanes pulled the same
images seconds apart. Each pull is retried with a backoff inside one time
budget, then the step fails with one line naming the image.

No reference is repeated here. The worker image is the one
``panestria sandbox prepare-image`` pins. The test database image is read from
the two fixture files, which must name the same digest.
"""

from __future__ import annotations

import os
import re
import signal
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

# Waits between attempts: up to four attempts for each image. The failed attempts
# of 2026-12-11 took about 18 seconds each, so all four fit inside the budget.
BACKOFF_SECONDS = (10.0, 20.0, 40.0)
# One attempt. A pull on a hosted runner takes 5 to 15 seconds. One still running
# after 90 is stuck, and its whole process group is stopped.
ATTEMPT_TIMEOUT_SECONDS = 90.0
# Both images share this budget, a fifth of the shortest lane's 15 minutes. The
# slowest such lane ran for about 620 seconds in the nightly of 2026-12-14, so a
# spent budget still leaves the tests their time, and a long outage fails here
# with its own line instead of the job being cut off part-way through the tests.
BUDGET_SECONDS = 180.0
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
        process = subprocess.Popen(list(command), start_new_session=True)
    except FileNotFoundError:
        return 127
    try:
        return process.wait(timeout=timeout)
    except BaseException as error:
        # The whole group: a pull started by a child must not outlive its attempt.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()
        if isinstance(error, subprocess.TimeoutExpired):
            return 124
        raise


def retry(
    label: str,
    command: Sequence[str],
    *,
    deadline: float,
    run: Runner = _run,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    backoff: Sequence[float] = BACKOFF_SECONDS,
    timeout: float = ATTEMPT_TIMEOUT_SECONDS,
) -> int:
    """Run ``command`` until it succeeds, the attempts run out or ``deadline`` passes.

    Returns 0 on success, otherwise the last attempt's status (1 if none could start).
    """
    attempts = len(backoff) + 1
    status = 1
    for attempt in range(1, attempts + 1):
        remaining = deadline - clock()
        if remaining <= 0:
            print(f"ci_images: {label} stopped: the image budget is spent", file=sys.stderr)
            break
        status = run(command, min(timeout, remaining))
        if status == 0:
            return 0
        print(f"ci_images: {label} failed (attempt {attempt} of {attempts}, exit {status})", file=sys.stderr)
        if attempt == attempts:
            break
        wait = backoff[attempt - 1]
        if clock() + wait >= deadline:
            print(f"ci_images: {label} stopped: no time left for another attempt", file=sys.stderr)
            break
        sleep(wait)
    return status


def prepare(
    *,
    run: Runner = _run,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    budget: float = BUDGET_SECONDS,
) -> int:
    """Prepare the worker image, then the test database image. Return 0 only if both are present."""
    deadline = clock() + budget
    worker = [sys.executable, "-m", "panestria.cli.main", "sandbox", "prepare-image"]
    status = retry("worker image", worker, deadline=deadline, run=run, sleep=sleep, clock=clock)
    if status != 0:
        return status
    database = database_image()
    # Already present means no registry call at all, as with the worker image.
    if run(["docker", "image", "inspect", "--format", "{{.Id}}", database], INSPECT_TIMEOUT_SECONDS) == 0:
        return 0
    print("ci_images: test database image is not present; pulling it", file=sys.stderr)
    pull = ["docker", "pull", database]
    return retry("test database image", pull, deadline=deadline, run=run, sleep=sleep, clock=clock)


def main() -> int:
    try:
        return prepare()
    except ImagePinError as error:
        print(f"ci_images: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
