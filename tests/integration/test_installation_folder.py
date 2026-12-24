"""Commands find the installation of this computer, and everything given explicitly comes first."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import UUID, uuid4

import httpx2 as httpx
import pytest
from typer.testing import CliRunner

from panestria import installation
from panestria.cli.main import app
from panestria.config_local import LocalApplicationSettings

ADDRESS = "postgresql://someone:synthetic-password@127.0.0.1:1/nothing"


def run(home: Path, *arguments: str, **environment: str) -> subprocess.CompletedProcess[str]:
    """In a process of its own, because the command changes its environment."""
    clean = {key: value for key, value in os.environ.items() if not key.startswith("PANESTRIA_")}
    command = [sys.executable, "-m", "panestria.cli.main", *arguments]
    variables = {**clean, "PANESTRIA_HOME": str(home), **environment}
    return subprocess.run(command, env=variables, capture_output=True, text=True, timeout=60, check=False)


def store(home: Path, address: str = ADDRESS, mode: int = 0o600) -> Path:
    file = home / "database.url"
    file.write_text(address + "\n")
    file.chmod(mode)
    return file


@pytest.fixture
def installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LocalApplicationSettings:
    """The files of an installation, without a server or a database."""
    local, models = tmp_path / "local", tmp_path / "models"
    local.mkdir(mode=0o700)
    for part in ("blobs", "manifests"):
        (models / part).mkdir(parents=True)
    token = local / "local.token"
    token.write_text("synthetic-loopback-token-not-an-api-key")
    token.chmod(0o600)
    settings = LocalApplicationSettings(
        schema_version=1,
        owner_id=uuid4(),
        project_id=uuid4(),
        bind_port=8799,
        token_file=token,
        model_cache=models,
        runtime_directory=local / "runtime",
    )
    (local / "local.json").write_text(settings.model_dump_json())
    (local / "local.json").chmod(0o600)
    monkeypatch.setenv("PANESTRIA_HOME", str(tmp_path))
    return settings


def test_the_folder_follows_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PANESTRIA_HOME", "/somewhere/else")
    assert installation.folder() == Path("/somewhere/else")
    monkeypatch.delenv("PANESTRIA_HOME")
    monkeypatch.setenv("XDG_DATA_HOME", "/data")
    assert installation.folder() == Path("/data/panestria")
    monkeypatch.setenv("XDG_DATA_HOME", "relative/is/invalid")
    monkeypatch.setenv("HOME", "/home/someone")
    assert installation.folder() == Path("/home/someone/.local/share/panestria")


def test_a_command_uses_the_stored_database(tmp_path: Path) -> None:
    assert json.loads(run(tmp_path, "db", "status").stderr) == {"code": "invalid_database_url"}
    store(tmp_path)
    # The address is accepted now, and nothing listens there.
    result = run(tmp_path, "db", "status")
    assert (result.returncode, json.loads(result.stderr)) == (2, {"code": "database_unavailable"})
    assert "synthetic-password" not in result.stdout + result.stderr


def test_the_environment_comes_first(tmp_path: Path) -> None:
    store(tmp_path)
    result = run(tmp_path, "db", "status", PANESTRIA_DATABASE_URL="not an address")
    assert json.loads(result.stderr) == {"code": "invalid_database_url"}


@pytest.mark.parametrize("problem", ["readable by others", "a link", "a folder", "empty", "not text"])
def test_an_unsafe_address_is_not_used(tmp_path: Path, problem: str) -> None:
    file = store(tmp_path)
    if problem == "readable by others":
        file.chmod(0o640)
    elif problem == "a link":
        file.rename(tmp_path / "elsewhere")
        file.symlink_to(tmp_path / "elsewhere")
    elif problem == "a folder":
        file.unlink()
        file.mkdir()
    else:
        file.write_bytes(b"" if problem == "empty" else b"\xff\xfe")
    notice, answer = run(tmp_path, "db", "status").stderr.splitlines()
    assert json.loads(notice) == {"notice": "stored_database_address_not_private_or_invalid"}
    assert json.loads(answer) == {"code": "invalid_database_url"}
    # A command that needs no database still works.
    assert run(tmp_path, "version").returncode == 0


@pytest.mark.parametrize("command", [["serve"], ["pair-code", "--scope", "ask"], ["ask", "Say READY"]])
def test_without_an_installation_a_command_asks_for_setup(tmp_path: Path, command: list[str]) -> None:
    result = run(tmp_path, *command)
    assert result.returncode == 2 and "setup_required" in result.stderr and "Traceback" not in result.stderr


def test_ask_finds_project_address_and_token(
    installed: LocalApplicationSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        request_id = json.loads(request.content)["request_id"]
        return httpx.Response(200, json={"request_id": request_id, "state": "COMPLETED", "text": "READY"})

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **options: client(transport=httpx.MockTransport(answer), **options))
    result = CliRunner().invoke(app, ["ask", "Say READY"])
    assert result.exit_code == 0, result.output
    assert str(seen[0].url) == "http://127.0.0.1:8799/v1/ask"
    assert UUID(json.loads(seen[0].content)["project_id"]) == installed.project_id
    assert seen[0].headers["authorization"] == "Bearer " + installed.token_file.read_text()


@pytest.mark.parametrize("given", [["--project", str(uuid4())], ["--base-url", "http://127.0.0.1:8799"]])
def test_ask_never_mixes_an_explicit_target_with_the_installation(
    installed: LocalApplicationSettings, given: list[str]
) -> None:
    result = CliRunner().invoke(app, ["ask", "Say READY", *given])
    assert result.exit_code == 2 and "ask_input_or_api_unavailable" in result.output
