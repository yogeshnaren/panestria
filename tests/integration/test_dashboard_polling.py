"""E23: when the dashboard reads again. A change must not slip in that lets a busy page hold up a running Build."""

from __future__ import annotations

import subprocess

import pytest

from browser_support import APP, browser_node


@pytest.mark.requires_browser
def test_the_dashboard_reads_when_something_changed_and_never_too_often() -> None:
    done = subprocess.run(
        [browser_node(), "--disable-warning=ExperimentalWarning", "tests/poll.mjs"],
        cwd=APP,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert (done.returncode, done.stdout) == (0, "OK\n"), done.stderr
