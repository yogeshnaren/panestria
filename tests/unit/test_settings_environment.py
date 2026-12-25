"""How the settings of the process are read from the environment."""

from __future__ import annotations

import os

import pytest
from pydantic import ValidationError

from panestria.config import Settings

ADDRESS = "postgresql://owner:long-password@127.0.0.1/panestria"


@pytest.fixture(autouse=True)
def no_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.upper().startswith("PANESTRIA_"):
            monkeypatch.delenv(name)


def test_the_caller_wins_over_the_environment_and_that_over_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PANESTRIA_DATABASE_URL", ADDRESS)
    assert (Settings().bind_port, Settings().database_url.get_secret_value()) == (8765, ADDRESS)
    monkeypatch.setenv("PANESTRIA_BIND_PORT", "8001")
    assert Settings().bind_port == 8001
    assert Settings(bind_port=8002).bind_port == 8002


@pytest.mark.parametrize("name", ["panestria_bind_port", "Panestria_Bind_Port"])
def test_a_name_counts_in_any_case(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv(name, "8001")
    assert Settings(database_url=ADDRESS).bind_port == 8001


@pytest.mark.parametrize(
    ("name", "value"), [("PANESTRIA_BIND_PORT", ""), ("PANESTRIA_BIND_PORT", "true"), ("PANESTRIA_SCHEMA_VERSION", "x")]
)
def test_a_wrong_value_is_refused_without_a_word_about_it(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError) as refused:
        Settings(database_url=ADDRESS)
    assert "input_value" not in str(refused.value) and ADDRESS not in str(refused.value)


def test_an_unknown_argument_is_refused_and_another_variable_is_not_a_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PANESTRIA_HOME", "/somewhere")
    assert Settings(database_url=ADDRESS).profile == "SYNTHETIC_DEV"
    with pytest.raises(ValidationError):
        Settings(database_url=ADDRESS, home="/somewhere")
