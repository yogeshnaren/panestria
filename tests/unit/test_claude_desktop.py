"""The extension for the Claude desktop app: its file, its key, and how it speaks. No server and no Claude."""

from __future__ import annotations

import http.server
import io
import json
import socket
import stat
import sys
import threading
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from panestria.cli import claude_desktop
from panestria.cli.claude_desktop_server import LINE_BYTES, MODERN, TOOLS, NotDone, Panestria, Server, _told, serve
from panestria.cli.main import app
from panestria.contracts.handover import HandoverStatus
from panestria.fsutil import write_private

HEADER = {"jsonrpc": "2.0", "id": 1}
META = {
    "io.modelcontextprotocol/protocolVersion": MODERN,
    "io.modelcontextprotocol/clientCapabilities": {},
}


def nowhere() -> tuple[str, int, str]:
    raise NotDone("not connected")


def answer(method: str, params: Any = None, *, where: Any = nowhere, **more: Any) -> Any:
    line = HEADER | {"method": method} | ({} if params is None else {"params": params}) | more
    return Server(Panestria(where), "1.2").answer(json.dumps(line).encode())


@pytest.mark.parametrize(
    ("wanted", "given"), [("2025-06-18", "2025-06-18"), ("1999-01-01", "2025-11-25"), (1, "2025-11-25")]
)
def test_an_older_app_begins_with_a_handshake(wanted: Any, given: str) -> None:
    result = answer("initialize", {"protocolVersion": wanted, "capabilities": {}, "clientInfo": {}})["result"]
    assert result["protocolVersion"] == given and result["capabilities"] == {"tools": {}}
    assert result["serverInfo"] == {"name": "panestria", "title": "Panestria", "version": "1.2"}
    assert answer("ping")["result"] == {}
    assert answer("tools/list")["result"] == {"tools": TOOLS}
    assert answer("server/discover")["error"]["code"] == -32601  # Only the newer version has it.


def test_a_newer_app_says_its_version_with_each_request() -> None:
    found = answer("server/discover", {"_meta": META})["result"]
    assert (found["supportedVersions"], found["resultType"], found["cacheScope"]) == ([MODERN], "complete", "private")
    assert isinstance(found["ttlMs"], int)
    listed = answer("tools/list", {"_meta": META})["result"]
    assert listed["tools"] == TOOLS and listed["resultType"] == "complete" and "ttlMs" in listed
    called = answer("tools/call", {"_meta": META, "name": "work_status"})["result"]
    assert (called["resultType"], called["isError"]) == ("complete", True)
    for method in ("initialize", "ping"):
        assert answer(method, {"_meta": META})["error"]["code"] == -32601
    other = answer("tools/list", {"_meta": META | {"io.modelcontextprotocol/protocolVersion": "2030-01-01"}})["error"]
    assert (other["code"], other["data"]) == (-32022, {"supported": [MODERN], "requested": "2030-01-01"})
    alone = {"io.modelcontextprotocol/protocolVersion": MODERN}
    assert answer("tools/list", {"_meta": alone})["error"]["code"] == -32602


@pytest.mark.parametrize(
    ("line", "code"),
    [
        (b"{", -32700),
        (b"\xff", -32700),
        (b"[" * 100_000, -32700),
        (b"[]", -32600),
        (b'{"id":1,"method":"ping"}', -32600),
        (b'{"jsonrpc":"2.0","id":null,"method":"ping"}', -32600),
        (b'{"jsonrpc":"2.0","id":true,"method":"ping"}', -32600),
        (b'{"jsonrpc":"2.0","id":1,"method":"ping","params":[]}', -32602),
        (b'{"jsonrpc":"2.0","id":1,"method":"approve"}', -32601),
        (b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"approve"}}', -32602),
        (b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"work_status","arguments":[1]}}', -32602),
    ],
)
def test_a_wrong_line_gets_an_error_and_ends_nothing(line: bytes, code: int) -> None:
    write = io.BytesIO()
    serve(Server(Panestria(nowhere), "1"), io.BytesIO(line + b'\n\n{"jsonrpc":"2.0","id":9,"method":"ping"}\n'), write)
    first, second = map(json.loads, write.getvalue().splitlines())
    assert first["error"]["code"] == code and second == {"jsonrpc": "2.0", "id": 9, "result": {}}


def test_what_needs_no_reply_gets_none() -> None:
    write, read = (
        io.BytesIO(),
        io.BytesIO(b'{"jsonrpc":"2.0","method":"other"}\n{"jsonrpc":"2.0","id":1,"result":{}}\n'),
    )
    serve(Server(Panestria(nowhere), "1"), read, write)
    assert write.getvalue() == b""
    serve(Server(Panestria(nowhere), "1"), io.BytesIO(b" " * (LINE_BYTES + 1) + b"\n"), write)
    assert write.getvalue() == b""


def test_only_two_tools_and_none_that_decides() -> None:
    assert [(tool["name"], tool["annotations"]["readOnlyHint"]) for tool in TOOLS] == [
        ("hand_over_work", False),
        ("work_status", True),
    ]


@pytest.mark.parametrize(
    "given",
    [
        {},
        {"title": "x"},
        {"title": " ", "task": "x"},
        {"title": "x", "task": 1},
        {"title": "x" * 201, "task": "x"},
        {"title": "x", "task": "x" * 32769},
        {"title": "x", "task": "x", "agent": "other"},
        {"title": "x", "task": "x", "approve": True},
        {"title": "x", "task": "x", "project_folder": 1},
    ],
)
def test_a_wrong_input_is_said_before_anything_is_sent(given: dict[str, Any]) -> None:
    result = answer("tools/call", {"name": "hand_over_work", "arguments": given})["result"]
    assert result["isError"] and result["content"][0]["text"] != "not connected"


@contextmanager
def replying(status: int, body: bytes) -> Iterator[tuple[int, list[Any]]]:
    seen: list[Any] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append((self.command, self.path, self.headers["Authorization"]))
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(status)
            self.send_header("Location", "/elsewhere")
            self.end_headers()
            self.wfile.write(body)

        do_POST = do_GET

        def log_message(self, *args: Any) -> None:
            pass

    with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield server.server_port, seen
        server.shutdown()


@pytest.mark.parametrize(
    ("status", "body", "words"),
    [
        (409, b'{"code":"too_many_handovers"}', "waits on the page already"),
        (404, b'{"code":"not_found"}', "cannot run agents"),
        (401, b'{"code":"unauthorized"}', "panestria claude-desktop add"),
        (500, b'{"code":"brand_new"}', "brand_new"),
        (200, b"<html>", "nobody knows whether this arrived"),
        (307, b"[]", "nobody knows whether this arrived"),
    ],
)
def test_a_refusal_is_said_in_plain_words(status: int, body: bytes, words: str) -> None:
    with replying(status, body) as (port, seen):
        given = {"name": "hand_over_work", "arguments": {"title": "x", "task": "x"}}
        result = answer("tools/call", given, where=lambda: ("127.0.0.1", port, "key"))["result"]
    assert result["isError"] and words in result["content"][0]["text"]
    assert seen == [("POST", "/v1/handover", "Bearer key")]  # Once, and to no other place.


def test_without_a_server_it_says_how_to_start_it() -> None:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        port = taken.getsockname()[1]
        given = {"name": "hand_over_work", "arguments": {"title": "x", "task": "x"}}
        result = answer("tools/call", given, where=lambda: ("127.0.0.1", port, "key"))["result"]
    assert result["isError"] and "panestria serve" in result["content"][0]["text"]


def test_every_state_has_a_sentence() -> None:
    fields = HandoverStatus.model_json_schema()["properties"]
    states = fields["agent_state"]["anyOf"][0]["enum"]
    for state in states:
        item = {"title": 'A "b"\n', "handed_over_at": "now", "state": "TAKEN", "agent": "codex", "agent_started": True}
        said = _told(item | {"agent_state": state})
        assert "Codex" in said and "\n" not in said and "{}" not in said


@pytest.fixture
def installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    (home / "local").mkdir(parents=True, mode=0o700)
    settings = {
        "schema_version": 1,
        "owner_id": "00000000-0000-4000-8000-0000000000a1",
        "project_id": "00000000-0000-4000-8000-0000000000a2",
        "bind_port": 8799,
        "token_file": str(home / "local/local.token"),
        "model_cache": str(home / "models"),
        "runtime_directory": str(home / "run"),
    }
    write_private(home / "local/local.json", json.dumps(settings).encode())
    monkeypatch.setenv("PANESTRIA_HOME", str(home))
    monkeypatch.setattr(claude_desktop, "program", lambda: Path("/opt/pan estria/bin/panestria"))
    return home


def run(*arguments: str) -> Any:
    return CliRunner().invoke(app, ["claude-desktop", *arguments])


def test_add_makes_the_file_and_a_private_key(installed: Path, tmp_path: Path) -> None:
    done = run("add", "--to", str(tmp_path))
    assert done.exit_code == 0, done.stderr
    target, key = tmp_path / "panestria.mcpb", installed / "agents/claude-desktop.key"
    assert json.loads(done.stdout) == {"file": str(target)}
    assert stat.S_IMODE(key.stat().st_mode) == 0o600 and len(key.read_text().strip()) == 43
    with zipfile.ZipFile(target) as archive:
        assert archive.namelist() == ["manifest.json", "server/panestria"]
        manifest = json.loads(archive.read("manifest.json"))
        assert all(key.read_bytes().strip() not in archive.read(name) for name in archive.namelist())
    assert manifest["server"]["mcp_config"] == {
        "command": "/opt/pan estria/bin/panestria",
        "args": ["claude-desktop", "run"],
        "env": {"PANESTRIA_HOME": str(installed)}
        | ({"XDG_DATA_HOME": xdg} if (xdg := claude_desktop.os.environ.get("XDG_DATA_HOME")) else {}),
    }
    assert manifest["compatibility"] == {"platforms": [sys.platform]}
    for name in ("manifest_version", "name", "version", "description", "author"):
        assert manifest[name]
    assert [tool["name"] for tool in manifest["tools"]] == [tool["name"] for tool in TOOLS]
    before = key.read_bytes()
    assert run("add", "--to", str(tmp_path)).exit_code == 0 and key.read_bytes() == before  # The app stays connected.


def test_add_replaces_no_other_file(installed: Path, tmp_path: Path) -> None:
    target = tmp_path / "panestria.mcpb"
    target.write_text("of somebody else")
    done = run("add", "--to", str(tmp_path))
    assert (done.exit_code, json.loads(done.stderr)) == (2, {"code": "extension_file_exists"})
    assert target.read_text() == "of somebody else" and not (installed / "agents").exists()
    done = run("add", "--to", str(tmp_path / "none"))
    assert (done.exit_code, json.loads(done.stderr)) == (2, {"code": "extension_file_not_written"})


def test_add_needs_an_installation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PANESTRIA_HOME", str(tmp_path / "none"))
    done = run("add", "--to", str(tmp_path))
    assert (done.exit_code, json.loads(done.stderr)) == (2, {"code": "setup_required"})
    assert list(tmp_path.iterdir()) == []


def test_remove_takes_the_key_away(installed: Path, tmp_path: Path) -> None:
    run("add", "--to", str(tmp_path))
    assert json.loads(run("remove").stdout) == {"removed": True}
    assert not (installed / "agents/claude-desktop.key").exists()
    assert json.loads(run("remove").stdout) == {"removed": False}
    call = HEADER | {"method": "tools/call", "params": {"name": "work_status"}}
    listed = CliRunner().invoke(app, ["claude-desktop", "run"], input=json.dumps(call) + "\n")
    result = json.loads(listed.stdout)["result"]
    assert result["isError"] and "not connected" in result["content"][0]["text"]


def test_the_extension_never_opens_the_owners_token(installed: Path, tmp_path: Path) -> None:
    """It has none to open here, and still finds its server."""
    run("add", "--to", str(tmp_path))
    assert not (installed / "local/local.token").exists()
    call = HEADER | {"method": "tools/call", "params": {"name": "work_status"}}
    listed = CliRunner().invoke(app, ["claude-desktop", "run"], input=json.dumps(call) + "\n")
    assert "panestria serve" in json.loads(listed.stdout)["result"]["content"][0]["text"]
