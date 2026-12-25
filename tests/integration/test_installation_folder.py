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
from panestria.cli import tui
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
    monkeypatch.setenv("PANESTRIA_HOME", "relative/is/another/one/in/every/folder")
    with pytest.raises(installation.NoFolder, match="^panestria_home_must_be_absolute$"):
        installation.folder()


def test_commands_without_a_usable_folder(tmp_path: Path) -> None:
    relative = run(Path("relative"), "version")
    assert relative.returncode == 0
    assert json.loads(relative.stderr) == {"notice": "panestria_home_must_be_absolute"}
    assert "panestria_home_must_be_absolute" in run(Path("relative"), "ask", "Say READY").stderr.splitlines()[-1]
    # As in a container with a user that nobody has created.
    code = (
        "import os, pathlib, sys; os.environ.pop('PANESTRIA_HOME'); os.environ.pop('XDG_DATA_HOME', None)\n"
        "def unknown(): raise RuntimeError('Could not determine home directory.')\n"
        "pathlib.Path.home = unknown\n"
        "from panestria.cli.main import app; app(sys.argv[1:])"
    )
    environment = {**os.environ, "PANESTRIA_HOME": str(tmp_path)}
    refused = '{"code": "home_folder_unknown"}\n'
    for arguments, status, text in ((["version"], 0, ""), (["ask", "Say READY"], 2, refused)):
        command = [sys.executable, "-c", code, *arguments]
        result = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=60, check=False)
        assert (result.returncode, result.stderr) == (status, text)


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
    # An empty one means no database.
    assert json.loads(run(tmp_path, "db", "status", PANESTRIA_DATABASE_URL="").stderr) == {
        "code": "invalid_database_url"
    }


def test_health_accepts_the_folder_and_the_stored_address(tmp_path: Path) -> None:
    store(tmp_path)
    result = run(tmp_path, "health")
    assert result.returncode == 1 and "settings rejected" not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "command",
    [
        ["db", "upgrade"],
        ["local", "setup", "--owner-id", str(uuid4()), "--project-id", str(uuid4()), "--offline-ask"],
        ["local", "init", "--directory", "{local}", "--model-cache", "{models}", "--offline-ask"],
    ],
)
def test_a_command_that_changes_the_stored_database_says_so(tmp_path: Path, command: list[str]) -> None:
    store(tmp_path)
    for part in ("blobs", "manifests"):
        (tmp_path / "models" / part).mkdir(parents=True)
    command = [part.format(local=tmp_path / "local", models=tmp_path / "models") for part in command]
    notice, answer = run(tmp_path, *command).stderr.splitlines()
    assert json.loads(notice) == {"notice": "stored_database_address_used", "folder": str(tmp_path)}
    assert json.loads(answer)["code"] == "database_unavailable"
    named = run(tmp_path, *command, PANESTRIA_DATABASE_URL=ADDRESS)
    assert "notice" not in named.stderr and json.loads(named.stderr)["code"] == "database_unavailable"


@pytest.mark.parametrize("command", [["serve"], ["local", "serve"]])
def test_other_settings_need_the_address_of_their_database(tmp_path: Path, command: list[str]) -> None:
    store(tmp_path)
    other = tmp_path / "another installation" / "local.json"
    refused = run(tmp_path, *command, "--config", str(other))
    assert json.loads(refused.stderr) == {"code": "database_address_required_for_these_settings"}
    own = tmp_path / "local" / ".." / "local" / "local.json"
    for result in (
        run(tmp_path, *command, "--config", str(own)),
        run(tmp_path, *command, "--config", str(other), PANESTRIA_DATABASE_URL=ADDRESS),
    ):
        # Neither file exists, so this is the next refusal.
        assert result.returncode == 2 and "database_address_required" not in result.stderr


@pytest.mark.parametrize("command", [["serve"], ["local", "serve"]])
def test_a_link_to_itself_names_no_settings(tmp_path: Path, command: list[str]) -> None:
    store(tmp_path)
    link = tmp_path / "local.json"
    link.symlink_to(link)
    refused = run(tmp_path, *command, "--config", str(link))
    assert json.loads(refused.stderr) == {"code": "local_file_unavailable"}


def test_local_init_does_not_put_other_settings_into_the_stored_database(tmp_path: Path) -> None:
    """`local serve` would then refuse what `local init` has just made."""
    store(tmp_path)
    for part in ("blobs", "manifests"):
        (tmp_path / "models" / part).mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    command = ["local", "init", "--directory", str(elsewhere), "--model-cache", str(tmp_path / "models")]
    refused = run(tmp_path, *command, "--offline-ask")
    assert refused.returncode == 2 and not elsewhere.exists()
    answer = {"code": "database_address_required_for_these_settings", "files_preserved": True}
    assert json.loads(refused.stderr) == answer  # And no notice, because no database is used.
    named = run(tmp_path, *command, "--offline-ask", PANESTRIA_DATABASE_URL=ADDRESS)
    assert json.loads(named.stderr)["code"] == "database_unavailable"


@pytest.mark.parametrize(
    "problem",
    ["readable by others", "a link", "a folder", "a pipe", "empty", "not text", "with a NUL byte", "too long"],
)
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
    elif problem == "a pipe":  # A command that opened it as usual would wait forever.
        file.unlink()
        os.mkfifo(file, 0o600)
    else:
        content = {
            "empty": b"\n",
            "not text": ADDRESS.encode() + b"\xff",
            "with a NUL byte": ADDRESS.encode() + b"\0",
            "too long": ADDRESS.encode() + b"?" + b"x" * 4096,  # Cut off, it would be another address.
        }
        file.write_bytes(content[problem])
    notice, answer = run(tmp_path, "db", "status").stderr.splitlines()
    assert json.loads(notice) == {"notice": "stored_database_address_not_private_or_invalid"}
    assert json.loads(answer) == {"code": "invalid_database_url"}
    # A command that needs no database still works.
    assert run(tmp_path, "version").returncode == 0


def test_the_address_file_of_another_user_is_not_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store(tmp_path)
    monkeypatch.setenv("PANESTRIA_HOME", str(tmp_path))
    assert installation.stored_database() == ADDRESS
    owner = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: owner + 1)
    with pytest.raises(ValueError, match="^stored_database_address_not_private_or_invalid$"):
        installation.stored_database()


@pytest.mark.parametrize("command", [["serve"], ["pair-code", "--scope", "ask"], ["ask", "Say READY"]])
def test_without_an_installation_a_command_asks_for_setup(tmp_path: Path, command: list[str]) -> None:
    result = run(tmp_path, *command)
    assert result.returncode == 2 and "setup_required" in result.stderr and "Traceback" not in result.stderr


@pytest.fixture
def requests(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """Every request that a command sends. The answer is always READY."""
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        request_id = json.loads(request.content)["request_id"]
        return httpx.Response(200, json={"request_id": request_id, "state": "COMPLETED", "text": "READY"})

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **options: client(transport=httpx.MockTransport(answer), **options))
    return seen


def test_ask_finds_project_address_and_token(
    installed: LocalApplicationSettings, requests: list[httpx.Request]
) -> None:
    result = CliRunner().invoke(app, ["ask", "Say READY"])
    assert result.exit_code == 0, result.output
    assert str(requests[0].url) == "http://127.0.0.1:8799/v1/ask"
    assert UUID(json.loads(requests[0].content)["project_id"]) == installed.project_id
    assert requests[0].headers["authorization"] == "Bearer " + installed.token_file.read_text()


@pytest.mark.parametrize(
    ("given", "code"),
    [
        (["--project"], "project_and_token_file_required"),
        (["--base-url"], "project_and_token_file_required"),
        (["--token-file"], "project_and_token_file_required"),
        (["--project", "--base-url"], "project_and_token_file_required"),
        (["--base-url", "--token-file"], "project_and_token_file_required"),
        (["--project", "--token-file", "no address"], "ask_input_or_api_unavailable"),
    ],
)
def test_ask_never_mixes_an_explicit_target_with_the_installation(
    installed: LocalApplicationSettings, requests: list[httpx.Request], tmp_path: Path, given: list[str], code: str
) -> None:
    token = tmp_path / "another.token"
    token.write_text("another-synthetic-token-not-an-api-key")
    token.chmod(0o600)
    values = {
        "--project": ["--project", str(uuid4())],
        "--base-url": ["--base-url", "http://127.0.0.1:8798"],
        "--token-file": ["--token-file", str(token)],
        "no address": ["--base-url", ""],
    }
    result = CliRunner().invoke(app, ["ask", "Say READY", *(part for name in given for part in values[name])])
    assert (result.exit_code, result.output) == (2, json.dumps({"code": code}) + "\n")
    assert requests == []


def test_the_terminal_application_finds_its_settings(
    installed: LocalApplicationSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[Path] = []
    monkeypatch.setattr(tui, "LocalAskClient", opened.append)
    monkeypatch.setattr(tui, "run_terminal", lambda client: client())
    assert CliRunner().invoke(app, ["tui"]).exit_code == 0
    assert CliRunner().invoke(app, ["tui", "--config", "/another/local.json"]).exit_code == 0
    assert opened == [tmp_path / "local/local.json", Path("/another/local.json")]
