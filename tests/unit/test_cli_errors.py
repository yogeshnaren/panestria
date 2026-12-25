"""What every command does when something it needs is missing: one JSON line, a known exit code, no traceback.

``COMMANDS`` has one row for each command, with arguments that are valid in form. ``{file}`` stands for a file
the command needs. No row gives consent to a run, and PATH is empty, so nothing is started or downloaded.
See docs/testing/CLI_EXIT_CODES.md.
"""

from __future__ import annotations

import curses
import errno
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import psycopg
import pytest
import typer
from typer.testing import CliRunner

from panestria.api.db import DatabaseUnavailable
from panestria.cli import main as entry
from panestria.cli.main import app
from panestria.config_local import LocalApplicationRejected
from panestria.kernel.errors import KernelDenied

ROOT = Path(__file__).resolve().parents[2]
TOKEN = "t" * 43
ID = "00000000-0000-4000-8000-000000000001"
SHA = "a" * 64
SCOPE = f"{ID} {ID}"
SERVER = "--base-url http://127.0.0.1:{port} --token-file {token}"
DECISION = f"{ID} --effect-digest {SHA} --expected-version 1 --idempotency-key key {SERVER}"
DECLARATION = f"--config {{file}} --task-id {ID} --proposal-id {ID} --output {{new}}"

COMMANDS = {
    "activity init": f"--directory {{contract}} --owner-id {ID} --project-id {ID}",
    "activity serve": "--config {file}",
    "activity tui": "--config {file}",
    "approvals": SERVER,
    "approve": DECISION,
    "artifact show": f"{ID} {SERVER}",
    "ask": f"question --project {ID} {SERVER}",
    "background account": f"--config {{file}} {ID}",
    "background draft": f"--config {{file}} {ID} {ID} --output {{new}}",
    "background enqueue": f"--config {{file}} --request {{file}} {SHA}",
    "background link-account": f"--config {{file}} {ID} {SHA} {SHA}",
    "background list": "--config {file}",
    "background next": "--config {file}",
    "background prepare": "--config {file} --request {file}",
    "background probe-account": f"--config {{file}} {ID}",
    "background reconcile-run": f"--config {{file}} {ID} {SHA}",
    "background run": f"--config {{file}} {ID}",
    "background run-next": "--config {file}",
    "background runs": f"--config {{file}} {ID}",
    "background show": f"--config {{file}} {ID}",
    "background withdraw": f"--config {{file}} {ID} {SHA}",
    "background work": "--config {file} --ticks 1",
    "build approve": f"--config {{file}} {ID} {SHA} 1 key",
    "build cancel": f"--config {{file}} {ID} 1",
    "build capture-reference": f"--config {{file}} {ID}",
    "build confirm-policy": f"--config {{file}} {ID} {SHA}",
    "build goals": "--config {file}",
    "build metrics": f"--config {{file}} {ID}",
    "build prepare-policy": "--config {file} --allow-public-native-build",
    "build prepare-recall": f"--config {{file}} {SHA}",
    "build progress": f"--config {{file}} {ID}",
    "build reference": f"--config {{file}} {SHA}",
    "build remember-reference": f"--config {{file}} {SHA} {SHA}",
    "build status": f"--config {{file}} {ID}",
    "build storage-preview": "--config {file}",
    "build submit": f"--config {{file}} --contract {{file}} --select a.py --expected-base {SHA} --idempotency-key key",
    "build suppress-recall": f"--config {{file}} {SHA} {ID} 1",
    "build tui": "--config {file}",
    "connections init": f"--directory {{contract}} --owner-id {ID} --project-id {ID}",
    "connections native-template": f"{DECLARATION} --build-config {{file}} --account-ref {ID}",
    "connections prepare-public-fetch": f"{DECLARATION} --research-config {{file}} --origin https://example.test",
    "connections propose": "--config {file} --request-file {file}",
    "connections review": f"--config {{file}} --proposal-id {ID}",
    "connections revoke": f"--config {{file}} --grant-id {ID} --task-id {ID} --proposal-id {ID}",
    "connections scope": "--config {file}",
    "connections serve": "--config {file}",
    "connections show": f"--config {{file}} --grant-id {ID}",
    "db status": "",
    "db upgrade": "",
    "deny": DECISION,
    "examples export": f"--config {{file}} --review {SHA} {{new}}",
    "examples inspect": f"--config {{file}} {SHA}",
    "examples prepare": "--config {file} {file}",
    "examples record": f"--config {{file}} {{file}} {SHA}",
    "examples validate-export": "--config {file} {file}",
    "examples withdraw": f"--config {{file}} {SHA}",
    "goal cancel": f"{ID} --expected-version 1 --reason reason {SERVER}",
    "goal events": f"{ID} {SERVER}",
    "goal status": f"{ID} {SERVER}",
    "goal submit": f"--contract {{contract}} --idempotency-key key {SERVER}",
    "health": "",
    "local init": "--directory {file} --model-cache {file} --offline-ask",
    "local model-manifest": "--config {file} --output {new}",
    "local pair-code": "--config {file}",
    "local serve": "--config {file}",
    "local setup": f"--owner-id {ID} --project-id {ID} --offline-ask",
    "local token-create": "--token-file {token}",
    "metrics ask-eval": "--golden {file} --results {file}",
    "metrics capture": "--evidence-root {file} --directory {contract}",
    "metrics capture-ask": f"--config {{file}} --request-id {ID} --directory {{file}}",
    "metrics capture-research": f"--config {{file}} --request-id {ID} --directory {{file}}",
    "metrics overview": "--directory {file}",
    "metrics show": "--directory {file}",
    "mission-control pair-code": "--config {file}",
    "mission-control serve": "--config {file} --assets {file}",
    "native inspect": f"--binary {{file}} --expected-sha256 {SHA} --config-dir {{file}} --skills-archive {{file}}",
    "native qualify-build": "--evidence-directory {file}",
    "pair-code": "--config {file} --scope ask",
    "phone devices": "--config {file}",
    "phone pair-code": "--config {file}",
    "phone revoke": f"--config {{file}} {ID}",
    "phone serve": "--config {file} --assets {file}",
    "plan accept": f"{SCOPE} {ID} {SHA}",
    "plan cancel": f"{SCOPE} {ID} {SHA}",
    "plan claim": f"{SCOPE} {ID} --evidence-store {{file}} --skills-archive {{file}}",
    "plan claims": f"{SCOPE} {ID}",
    "plan complete-node": f"{SCOPE} {ID} {ID} --evidence-store {{file}}",
    "plan handoff": f"{SCOPE} --submission {{file}} --evidence-store {{file}}",
    "plan inspect": f"{SCOPE} {ID} --output {{new}}",
    "plan inspect-handoff": f"{SCOPE} {ID} --evidence-store {{file}} --output {{new}}",
    "plan integrate": f"--config {{file}} {ID} {ID} 1",
    "plan inventory": f"--config {{file}} {SHA} --output {{new}}",
    "plan prepare": f"{SCOPE} --proposal {{file}} --inventory {{file}}",
    "plan progress": f"{SCOPE} {ID} --evidence-store {{file}} --output {{new}}",
    "plan propose": "--config {file} --contract {file} --inventory {file} --output-directory {new}",
    "plan propose-repair": (
        f"{ID} {SHA} {SHA} --build-config {{file}} --model-config {{file}} --output-directory {{new}}"
    ),
    "plan queue": f"{SCOPE} {ID} --evidence-store {{file}}",
    "plan release-final": f"{SCOPE} {ID} {ID} {SHA} {ID} --evidence-store {{file}}",
    "plan release-returned": f"{SCOPE} {ID} {ID} --evidence-store {{file}}",
    "plan repair-turns": f"{ID} --config {{file}}",
    "plan revise": f"{SCOPE} {ID} {SHA} {SHA} --proposal {{file}} --inventory {{file}}",
    "plan run": f"--config {{file}} {ID}",
    "plan stage": f"{SCOPE} --contract {{file}} --proposal {{file}} --inventory {{file}} --idempotency-key key",
    "plan validate": f"{SCOPE} --proposal {{file}} --contract {{file}} --inventory {{file}}",
    "profile ask-tui": "--config {file} --selection {file}",
    # Not a valid ID on purpose: these two would otherwise ask the key store of the desktop.
    "profile key-check": f"--owner-id none --project-id {ID} --profile-id {ID} --key-id {ID}",
    "profile key-create": f"--owner-id none --project-id {ID}",
    "profile qualify": "--directory {file} --model-cache {file}",
    "profile serve": "--config {file}",
    "profile style-tui": f"--config {{file}} --profile-id {ID}",
    "quota current": f"--account-ref {ID} --window session {SERVER}",
    "quota report": f"--input-file {{file}} {SERVER}",
    "quota show": f"{ID} {SERVER}",
    "research check-draft-review": f"{ID} --config {{file}} --review {{file}}",
    "research collect": f"{ID} --config {{file}} --queries {{file}} --output {{new}}",
    "research confirm-policy": f"{ID} {SHA} --config {{file}}",
    "research guide": f"{ID} --config {{file}}",
    "research inspect": f"{SCOPE} {ID} {ID} --store {{file}} --output {{new}}",
    "research inspect-draft": f"{ID} --config {{file}} --output {{new}}",
    "research inspect-draft-review": f"{ID} --config {{file}} --output {{new}}",
    "research plan-queries": f"{ID} --config {{file}} --output {{new}} --key key",
    "research prepare-draft-review": f"{ID} --config {{file}} --output {{new}}",
    "research prepare-policy": "--config {file}",
    "research query-plan": f"{ID} --config {{file}} --output {{new}}",
    "research record-draft-review": f"{ID} --config {{file}} --review {{file}} --sha256 {SHA}",
    "research review-draft": f"{ID} --config {{file}}",
    "research stage": f"{SCOPE} --contract {{file}} --question {{file}} --limits {{file}} --store {{file}} --key key",
    "research synthesize": f"{ID} --config {{file}} --key key --output {{new}}",
    "sandbox prepare-image": "",
    "serve": "--config {file}",
    "storage inspect": "--config {file}",
    "storage watch": "--config {file}",
    "tui": "--config {file}",
    "version": "",
}
# These need nothing that a row takes away.
WORK_WITHOUT = {"version"}
# These print a report that says what is not ready, on stdout, and exit with 1.
REPORTS = {"native qualify-build"}

SECRET = "SECRET-IN-A-FILE"
FILES: dict[str, Callable[[Path], object]] = {
    "missing": lambda path: None,
    "a folder": lambda path: path.mkdir(mode=0o700),
    "empty": lambda path: path.write_bytes(b""),
    "not text": lambda path: path.write_bytes(b"\x00\xff" + SECRET.encode()),
    "not JSON": lambda path: path.write_text(f'{{"{SECRET}": '),
    "another JSON": lambda path: path.write_text(f'["{SECRET}"]'),
    "deep JSON": lambda path: path.write_text('{"a":' + "[" * 5000 + "]" * 5000 + "}"),
    "wrong values": lambda path: path.write_text(json.dumps({"schema_version": SECRET, "bind_port": -1})),
}


def _leaves(command: Any, path: str = "") -> Iterator[tuple[str, Any]]:
    commands = getattr(command, "commands", None)
    if commands is None:
        yield path, command
    else:
        for name, found in commands.items():
            yield from _leaves(found, f"{path} {name}".strip())


LEAVES = dict(_leaves(typer.main.get_command(app)))


def _closed_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


@pytest.fixture
def owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Any]:
    """Runs a command as an owner without a database, a server, a configuration or another program."""
    port = _closed_port()
    for name in [name for name in os.environ if name.startswith("PANESTRIA_") or name.lower().endswith("_proxy")]:
        monkeypatch.delenv(name)
    (tmp_path / "home").mkdir()
    for name in ("HOME", "PATH", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR", "TMPDIR"):
        monkeypatch.setenv(name, str(tmp_path / "home"))
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "disabled:")
    monkeypatch.setenv("PANESTRIA_DATABASE_URL", f"postgresql://owner:{SECRET}@127.0.0.1:{_closed_port()}/none")
    _private(tmp_path / "token", TOKEN)
    _private(tmp_path / "contract", "{}")
    places = {name: tmp_path / name for name in ("token", "contract", "file", "new")}

    def run(command: str, arguments: str | None = None, **values: object) -> Any:
        given = COMMANDS[command] if arguments is None else arguments
        return CliRunner().invoke(app, [*command.split(), *given.format(**{"port": port, **places, **values}).split()])

    return run


def _private(path: Path, text: str) -> Path:
    path.write_text(text)
    path.chmod(0o600)
    return path


def _one_error(result: Any) -> str:
    """The reason in the one line of a failure, after a check of its form."""
    assert result.exit_code in {1, 2}, (result.exit_code, result.output, result.exception)
    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    assert result.stdout == "", result.stdout
    lines = result.stderr.splitlines()
    assert len(lines) == 1, result.stderr
    error = json.loads(lines[0])
    reason = error.get("code", error.get("reason"))
    assert isinstance(reason, str) and re.fullmatch(r"[a-z0-9_]+", reason), error
    assert SECRET not in result.output and TOKEN not in result.output
    return reason


def test_the_table_has_every_command() -> None:
    assert sorted(COMMANDS) == sorted(LEAVES), "add a new command to COMMANDS in this file"


@pytest.mark.parametrize(
    ("command", "content"),
    [
        (command, content)
        for command in COMMANDS
        for content in FILES
        if content == "missing" or "{file}" in COMMANDS[command]
    ],
)
def test_a_command_without_what_it_needs_gives_one_reason(
    owner: Callable[..., Any], tmp_path: Path, command: str, content: str
) -> None:
    path = tmp_path / "file"
    FILES[content](path)
    if path.is_file():
        path.chmod(0o600)
    result = owner(command)
    if command in WORK_WITHOUT:
        assert (result.exit_code, result.stderr) == (0, "")
    elif command in REPORTS or (command == "health" and result.stdout):
        assert result.exit_code == 1 and result.stderr == "" and isinstance(json.loads(result.stdout), dict)
    else:
        assert _one_error(result) != "unexpected_error"


@pytest.mark.parametrize(
    "address", [None, "", "none", "mysql://127.0.0.1/none", "postgresql://[::1/none", "postgresql://h:port/none"]
)
@pytest.mark.parametrize("command", ["db status", "db upgrade", "health", "local setup", "plan claims"])
def test_a_command_with_a_wrong_database_address_gives_one_reason(
    owner: Callable[..., Any], monkeypatch: pytest.MonkeyPatch, command: str, address: str | None
) -> None:
    monkeypatch.delenv("PANESTRIA_DATABASE_URL")
    if address is not None:
        monkeypatch.setenv("PANESTRIA_DATABASE_URL", address)
    assert _one_error(owner(command)) not in {"unexpected_error", "database_unavailable"}


@pytest.mark.parametrize("arguments", ["serve", "ask question", "pair-code --scope ask"])
def test_a_command_without_an_installation_says_so(owner: Callable[..., Any], arguments: str) -> None:
    command, _, rest = arguments.partition(" ")
    result = owner(command, rest)
    assert (result.exit_code, _one_error(result)) == (2, "setup_required")


# The commands that ask a running server. A file is the private configuration that names the server.
CLIENTS = {
    **{command: None for command, arguments in COMMANDS.items() if "{port}" in arguments},
    "connections review": "activity",
    "connections revoke": "activity",
    "connections scope": "activity",
    "connections show": "activity",
    "local model-manifest": "local",
    "local pair-code": "local",
    "metrics capture-ask": "activity",
    "mission-control pair-code": "activity",
    "pair-code": "local",
}
ANSWERS: dict[str, tuple[int, bytes] | None] = {
    "no answer": None,
    "a page": (200, b"<html>"),
    "a list": (200, b"[]"),
    "an empty object": (200, b"{}"),
    "invalid UTF-8": (200, b'{"code": "\xff"}'),
    "deep JSON": (200, b"[" * 100_000),
    "an error page": (502, b"<html>"),
    "a list as error": (500, b"[]"),
    "a refusal": (401, b'{"code": "authentication_required"}'),
}


class _Server:
    """Another program on the port of Panestria. ``seen`` has the token of each request."""

    def __init__(self) -> None:
        self.answer: tuple[int, bytes] | None = None
        self.location, self.wait = "", threading.Event()
        self.seen: list[str | None] = []
        self.asked, outer = threading.Event(), self
        self.wait.set()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                outer.seen.append(self.headers.get("Authorization"))
                outer.asked.set()
                outer.wait.wait(30)
                if outer.answer is None:
                    return
                status, body = outer.answer
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                if outer.location:
                    self.send_header("Location", outer.location)
                self.end_headers()
                self.wfile.write(body)

            do_POST = do_GET

            def log_message(self, *_: object) -> None:
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.http.server_address[1])
        threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def close(self) -> None:
        self.wait.set()
        self.http.shutdown()
        self.http.server_close()


@pytest.fixture
def server() -> Iterator[_Server]:
    running = _Server()
    yield running
    running.close()


def _settings(folder: Path, kind: str | None, port: int) -> Path:
    """A valid private configuration for a server on ``port``."""
    if kind is None:
        return folder / "file"
    home = folder / "settings"
    home.mkdir(mode=0o700)
    values: dict[str, object] = {"schema_version": 1, "owner_id": ID, "project_id": ID, "bind_port": port}
    values["token_file"] = str(_private(home / "activity.token", TOKEN))
    if kind == "local":
        for name in ("cache", "cache/blobs", "cache/manifests", "run"):
            (home / name).mkdir(mode=0o700)
        values |= {"model_cache": str(home / "cache"), "runtime_directory": str(home / "run")}
    return _private(home / f"{kind}.json", json.dumps(values))


@pytest.mark.parametrize("answer", ANSWERS)
@pytest.mark.parametrize("command", CLIENTS)
def test_a_command_gives_one_reason_when_another_program_answers(
    owner: Callable[..., Any], server: _Server, tmp_path: Path, command: str, answer: str
) -> None:
    server.answer = ANSWERS[answer]
    result = owner(command, port=server.port, file=_settings(tmp_path, CLIENTS[command], server.port))
    assert _one_error(result) != "unexpected_error"


@pytest.mark.parametrize("command", [command for command, kind in CLIENTS.items() if kind is not None])
def test_a_command_gives_one_reason_when_its_server_does_not_run(
    owner: Callable[..., Any], tmp_path: Path, command: str
) -> None:
    result = owner(command, file=_settings(tmp_path, CLIENTS[command], _closed_port()))
    assert _one_error(result) != "unexpected_error"


@pytest.mark.parametrize(
    ("error", "exit_code", "code"),
    [
        (RuntimeError(SECRET), 1, "unexpected_error"),
        (AssertionError(), 1, "unexpected_error"),
        (psycopg.OperationalError(SECRET), 2, "database_unavailable"),
        (DatabaseUnavailable(), 2, "database_unavailable"),
        (psycopg.errors.UndefinedTable(SECRET), 2, "database_schema_not_current"),
        (KernelDenied("reason_of_the_kernel"), 2, "reason_of_the_kernel"),
        (LocalApplicationRejected("local_bind_unavailable"), 2, "local_bind_unavailable"),
        (OSError(errno.ENOSPC, "No space left", SECRET), 2, "operating_system_error"),
        (curses.error(SECRET), 2, "terminal_unavailable_check_setup"),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, Exception) else None,
)
def test_an_error_that_a_command_does_not_handle_becomes_one_line(
    owner: Callable[..., Any], monkeypatch: pytest.MonkeyPatch, error: Exception, exit_code: int, code: str
) -> None:
    def fail() -> None:
        raise error

    monkeypatch.setattr(entry, "version_command", fail)
    result = owner("version")
    assert (result.exit_code, _one_error(result)) == (exit_code, code)
    if code in {"unexpected_error", "operating_system_error"}:  # Where to look, without the message.
        assert re.fullmatch(r"panestria/cli/main\.py:[0-9]+", json.loads(result.stderr)["at"])


@pytest.mark.parametrize(("stop", "exit_code"), [(KeyboardInterrupt(), 130), (BrokenPipeError(errno.EPIPE, "x"), 1)])
def test_a_command_that_is_stopped_says_nothing(
    owner: Callable[..., Any], monkeypatch: pytest.MonkeyPatch, stop: BaseException, exit_code: int
) -> None:
    def fail() -> None:
        raise stop

    monkeypatch.setattr(entry, "version_command", fail)
    result = owner("version")
    assert (result.exit_code, result.output) == (exit_code, "")


def _start(command: str, arguments: str = "", **values: object) -> subprocess.Popen[str]:
    """The real program, in the environment that ``owner`` prepared."""
    given = [*command.split(), *arguments.format(**values).split()]
    program = [sys.executable, "-m", "panestria.cli.main", *given]
    return subprocess.Popen(
        program, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )


def test_a_closed_pipe_ends_a_command_without_a_message(owner: Callable[..., Any]) -> None:
    child = _start("version")
    assert child.stdout is not None and child.stderr is not None
    child.stdout.close()  # As `panestria version | true` does.
    assert (child.stderr.read(), child.wait(30)) == ("", 1)
    child.stderr.close()


def test_control_c_ends_a_waiting_command_without_a_message(
    owner: Callable[..., Any], server: _Server, tmp_path: Path
) -> None:
    server.wait.clear()
    child = _start("goal status", COMMANDS["goal status"], port=server.port, token=tmp_path / "token")
    try:
        assert server.asked.wait(30)
        child.send_signal(signal.SIGINT)
        assert (*child.communicate(timeout=30), child.returncode) == ("", "", 130)
    finally:
        child.kill()
        child.communicate()


SERVERS = {
    "activity serve": ("activity", "--config {file}"),
    "connections serve": ("activity", "--config {file}"),
    "local serve": ("local", "--config {file}"),
    "mission-control serve": ("activity", "--config {file} --assets {file}"),
    "serve": ("local", "--config {file} --assets {file}"),
}


@pytest.mark.parametrize("problem", ["port taken", "no database address"])
@pytest.mark.parametrize("command", SERVERS)
def test_a_server_that_cannot_start_gives_one_reason(
    owner: Callable[..., Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str, problem: str
) -> None:
    if problem == "no database address":
        monkeypatch.delenv("PANESTRIA_DATABASE_URL")
    kind, arguments = SERVERS[command]
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        # Its own process: a server changes limits of the process that it runs in.
        child = _start(command, arguments, file=_settings(tmp_path, kind, listener.getsockname()[1]))
        out, err = child.communicate(timeout=60)
    lines = err.splitlines()
    assert (child.returncode, out, len(lines)) == (2, "", 1), err
    expected = "local_bind_unavailable" if problem == "port taken" else "invalid_database_url"
    assert json.loads(lines[0])["code"] == expected


def test_control_c_stops_a_server_that_has_no_database(owner: Callable[..., Any], tmp_path: Path) -> None:
    child = _start("activity serve", "--config {file}", file=_settings(tmp_path, "activity", _closed_port()))
    try:
        assert child.stdout is not None and json.loads(child.stdout.readline())["status"] == "STARTING"
        time.sleep(1)
        child.send_signal(signal.SIGINT)
        _, err = child.communicate(timeout=30)
        assert child.returncode == 130 and "Traceback" not in err
    finally:
        child.kill()
        child.communicate()


TOKEN_COMMANDS = [name for name, command in LEAVES.items() if any(p.name == "token" for p in command.params)]


def test_every_token_has_a_source_outside_the_command_line() -> None:
    assert len(TOKEN_COMMANDS) == 8
    for name, command in LEAVES.items():
        options = {option: param for param in command.params for option in param.opts}
        for option, param in options.items():
            if re.search(r"token|secret|password", option) and param.type.name not in {"path", "file"}:
                assert option == "--token" and "--token-file" in options, (name, option)
                assert not param.required and param.help.startswith("Discouraged"), (name, option)


@pytest.mark.parametrize("command", TOKEN_COMMANDS)
def test_a_token_comes_from_a_file_the_environment_or_the_old_option(
    owner: Callable[..., Any], server: _Server, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str
) -> None:
    server.answer = (401, b'{"code": "authentication_required"}')
    without = COMMANDS[command].replace("--token-file {token}", "")
    other = _private(tmp_path / "other", "from-the-file\n")
    assert _one_error(owner(command, without, port=server.port)) == "api_token_required"
    assert _one_error(owner(command, f"{without} --token old --token-file {other}")) == "choose_one_token_source"
    assert server.seen == []
    monkeypatch.setenv("PANESTRIA_TOKEN", "from-the-environment")
    owner(command, without, port=server.port)
    owner(command, f"{without} --token-file {other}", port=server.port)
    owner(command, f"{without} --token old", port=server.port)
    assert server.seen == ["Bearer from-the-environment", "Bearer from-the-file", "Bearer old"]


def test_an_exported_token_does_not_disturb_other_commands(
    owner: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PANESTRIA_TOKEN", TOKEN)
    result = owner("health")
    assert result.exit_code == 1 and json.loads(result.stdout)["status"] == "not_ready"


def test_a_token_must_be_private_and_fit_a_header(owner: Callable[..., Any], server: _Server, tmp_path: Path) -> None:
    given = f"{ID} --base-url http://127.0.0.1:{server.port}"
    open_file = _private(tmp_path / "open", TOKEN)
    open_file.chmod(0o644)
    odd = tmp_path / "odd"
    odd.write_bytes(b"\xff\x00 two words")
    odd.chmod(0o600)
    assert _one_error(owner("goal status", f"{given} --token-file {open_file}")) == "local_file_must_be_private"
    assert _one_error(owner("goal status", f"{given} --token-file {odd}")) == "invalid_api_token"
    assert _one_error(owner("goal status", f"{given} --token-file {tmp_path / 'none'}")) == "local_file_unavailable"
    assert server.seen == []


def test_a_request_goes_to_the_given_server_only(
    owner: Callable[..., Any], server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = _Server()
    try:
        monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{other.port}")
        server.answer, server.location = (307, b""), f"http://127.0.0.1:{other.port}/"
        assert _one_error(owner("goal status", port=server.port)) == "invalid_api_answer"
        assert len(server.seen) == 1 and other.seen == []
    finally:
        other.close()


@pytest.mark.parametrize(
    ("option", "value", "code"),
    [
        ("--base-url", "http://example.test", "invalid_loopback_url"),
        ("--base-url", "http://127.0.0.1:port", "invalid_loopback_url"),
        ("--base-url", "http://[::1", "invalid_loopback_url"),
        ("--base-url", "http://127.0.0.1:1/\u00e9", "invalid_loopback_url"),
        ("--idempotency-key", "\u20ac", "invalid_request_value"),
    ],
)
def test_a_value_that_cannot_be_sent_gives_one_reason(
    owner: Callable[..., Any], option: str, value: str, code: str
) -> None:
    result = owner("goal submit", f"{COMMANDS['goal submit']} {option} {value}")
    assert (result.exit_code, _one_error(result)) == (2, code)


def test_an_identifier_stays_one_part_of_the_address(owner: Callable[..., Any], server: _Server) -> None:
    server.answer = (404, b'{"code": "goal_not_found"}')
    arguments = SERVER.replace("{port}", str(server.port))
    for identifier in ("../approvals", "a?after=1", "a\u00e9", "a#b"):
        assert _one_error(owner("goal status", f"{identifier} {arguments}")) == "goal_not_found"


def test_the_document_has_every_exit_code() -> None:
    text = (ROOT / "docs/testing/CLI_EXIT_CODES.md").read_text()
    documented = {int(code) for code in re.findall(r"^\| ([0-9]+) \|", text, re.MULTILINE)}
    sources = "".join(path.read_text() for path in (ROOT / "src/panestria/cli").glob("*.py"))
    used = {int(code) for code in re.findall(r"Exit\((?:code=)?([0-9]+)\)", sources)}
    assert documented == {0, 1, 2, 130} and used <= documented
