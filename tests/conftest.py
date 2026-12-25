"""Load test-only stack helpers before integration/e2e collection."""

import os
import subprocess
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
from hypothesis import HealthCheck, settings

import stack_support
from browser_support import browser_node
from panestria.inference import shared
from panestria.sandbox import compiled
from panestria.sandbox.docker_socket import docker_socket
from stack_support import COMPOSE, DATABASE_URL, TEST_DATABASE_PORT

# Importing from this directory also makes stack_support available when pytest
# collects only an e2e or integration node. Neither application imports this file.
assert "panestria-r0-tests-" in COMPOSE[-1] and f":{TEST_DATABASE_PORT}/" in DATABASE_URL

# Subprocesses that run `uv` or `make` must use the same pinned uv that started
# this test session (`uv run` exports UV), not whatever uv is first on PATH.
if os.environ.get("UV"):
    os.environ["PATH"] = f"{Path(os.environ['UV']).parent}{os.pathsep}{os.environ.get('PATH', '')}"

# Property tests: deterministic in CI (reproducible failures), deeper nightly.
settings.register_profile("ci", derandomize=True, max_examples=100, deadline=None)
settings.register_profile("nightly", max_examples=2000, deadline=None, suppress_health_check=[HealthCheck.too_slow])
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "ci"))

_LAYER_MARKERS = {"unit": "unit", "contract": "contract"}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Mark unit/contract tests by directory so `-m unit` selects the whole lane."""
    for item in items:
        layer = _LAYER_MARKERS.get(Path(str(item.fspath)).parent.name)
        if layer and not item.get_closest_marker(layer):
            item.add_marker(layer)


def pytest_runtest_setup(item: pytest.Item) -> None:
    """Skip tests whose host prerequisite is missing locally; never let CI skip them silently."""
    nonroot = item.get_closest_marker("requires_nonroot") or item.get_closest_marker("docker_boundary")
    if nonroot and os.geteuid() == 0:
        if os.environ.get("CI"):
            pytest.fail("requires_nonroot test cannot run as root in CI", pytrace=False)
        pytest.skip("requires_nonroot: the product refuses euid 0; run as a normal user")
    if item.get_closest_marker("requires_browser"):
        # Before database, plan and server fixtures start; skips locally, fails in CI.
        browser_node()


@pytest.fixture(scope="session", autouse=True)
def _no_library_in_the_home_folder() -> None:
    """A Build prepares the sandbox's Python library in the background. A test must not do that for the developer."""
    compiled._background.append(threading.Thread())


@pytest.fixture(scope="session", autouse=True)
def _no_installation_of_the_developer(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Commands find the database and settings of this computer's installation. A test must never touch those."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PANESTRIA_HOME", str(tmp_path_factory.mktemp("no-installation")))
        yield


@pytest.fixture(autouse=True)
def _no_stored_address_for_the_next_test() -> Iterator[None]:
    """A command puts the stored address into its process. In a test, that is the process of all tests."""
    before = os.environ.get("PANESTRIA_DATABASE_URL")
    yield
    if before is None:
        os.environ.pop("PANESTRIA_DATABASE_URL", None)
    else:
        os.environ["PANESTRIA_DATABASE_URL"] = before


@pytest.fixture(scope="session", autouse=True)
def _no_model_of_the_running_app(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Planning and research ask the app that is open on this computer. A test must not use the developer's."""
    nowhere = tmp_path_factory.mktemp("no-app")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(shared, "state_directory", lambda: nowhere)
        yield


@pytest.fixture(scope="session", autouse=True)
def _cleanup_regression_stack(request: pytest.FixtureRequest) -> Iterator[None]:
    uses_stack = any(getattr(item.module, "COMPOSE", None) == COMPOSE for item in request.session.items)
    try:
        yield
    finally:
        if uses_stack or stack_support.started:
            subprocess.run([*COMPOSE, "down", "-v"], check=True, capture_output=True, timeout=30)


@pytest.fixture
def docker_program(monkeypatch: pytest.MonkeyPatch) -> None:
    """The sandbox runner starts the ``docker`` program, because the test imitates it."""
    monkeypatch.setenv("PANESTRIA_DOCKER_PROGRAM", "1")


@pytest.fixture(params=["socket", "program"])
def docker_way(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """Run a test with real containers both ways: over Docker's socket, and with the ``docker`` program."""
    monkeypatch.setenv("PANESTRIA_DOCKER_PROGRAM", "1" if request.param == "program" else "0")
    if request.param == "socket" and docker_socket() is None:
        assert not os.environ.get("CI"), "CI has a Docker that the runner can talk to directly"
        pytest.skip("Docker has no socket that the runner can use here")
    return str(request.param)
