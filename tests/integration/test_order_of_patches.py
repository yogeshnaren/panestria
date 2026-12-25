"""The fixtures that every test uses must not set up the shared ``monkeypatch`` first: it would then be undone last."""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest


@pytest.fixture
def cleans_up() -> Iterator[None]:
    yield
    assert "PANESTRIA_TEST_PATCH" not in os.environ


def test_a_patch_of_the_test_is_undone_before_other_fixtures_clean_up(
    cleans_up: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PANESTRIA_TEST_PATCH", "1")
