"""The extension for the Claude desktop app: its file, its key, and how it speaks. No server and no Claude."""

from __future__ import annotations

import http.server
import io
import json
import os
import socket
import stat
import sys
import threading
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from typer.testing import CliRunner

from panestria.cli import claude_desktop
from panestria.cli.claude_desktop_server import LINE_BYTES, MODERN, TOOLS, NotDone, Panestria, Server, _told, serve
from panestria.cli.main import app
from panestria.config_local import extension_key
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


@pytest.mark.parametrize("more", [1, LINE_BYTES, LINE_BYTES + 5])
def test_a_line_that_is_too_long_ends_nothing(more: int) -> None:
    write = io.BytesIO()
    read = io.BytesIO(b"x" * (LINE_BYTES + more) + b'\n{"jsonrpc":"2.0","id":9,"method":"ping"}\n')
    serve(Server(Panestria(nowhere), "1"), read, write)
    first, second = map(json.loads, write.getvalue().splitlines())
    assert first["error"]["code"] == -32600 and second["id"] == 9
    write = io.BytesIO()
    serve(Server(Panestria(nowhere), "1"), io.BytesIO(b"x" * (LINE_BYTES + more)), write)  # The app ended meanwhile.
    assert len(write.getvalue().splitlines()) == 1


def test_a_very_long_task_gets_a_useful_answer() -> None:
    given = {"title": "x", "task": "x" * 2_000_000}
    result = answer("tools/call", {"name": "hand_over_work", "arguments": given})["result"]
    assert result["isError"] and "at most 32768 characters" in result["content"][0]["text"]


@pytest.mark.parametrize(("task", "words"), [("日" * 22_000, "Do not split it"), ("a\ud800", "damaged character")])
def test_what_cannot_be_sent_is_said_before_it_is_sent(task: str, words: str) -> None:
    result = answer("tools/call", {"name": "hand_over_work", "arguments": {"title": "x", "task": task}})["result"]
    assert result["isError"] and words in result["content"][0]["text"]


def test_a_mistake_in_one_call_ends_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    def broken() -> tuple[str, int, str]:
        raise RuntimeError("private")

    error = answer("tools/call", {"name": "work_status"}, where=broken)["error"]
    assert error == {"code": -32603, "message": "Internal error"}
    assert capsys.readouterr() == ("", "panestria: unexpected RuntimeError\n")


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
        (200, b"{}", "nobody knows whether this arrived"),
        (200, b'{"handed_over":[],"more":false}', "nobody knows whether this arrived"),
        (200, b"[" * 100_000, "nobody knows whether this arrived"),
        (500, b"[" * 100_000, "nobody knows whether this arrived"),
        (307, b"[]", "nobody knows whether this arrived"),
    ],
)
def test_a_refusal_is_said_in_plain_words(status: int, body: bytes, words: str) -> None:
    with replying(status, body) as (port, seen):
        given = {"name": "hand_over_work", "arguments": {"title": "x", "task": "x"}}
        result = answer("tools/call", given, where=lambda: ("127.0.0.1", port, "key"))["result"]
    assert result["isError"] and words in result["content"][0]["text"]
    assert seen == [("POST", "/v1/handover", "Bearer key")]  # Once, and to no other place.


@pytest.mark.parametrize("body", [b"{}", b"[" * 100_000, b'{"handed_over":[{"state":"NEW"}],"more":false}'])
def test_a_status_that_it_does_not_understand_is_said(body: bytes) -> None:
    with replying(200, body) as (port, _):
        result = answer("tools/call", {"name": "work_status"}, where=lambda: ("127.0.0.1", port, "key"))["result"]
    assert result["isError"] and "restart the Claude app" in result["content"][0]["text"]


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
        item = HandoverStatus(
            id=str(uuid4()),
            title='A "b"\n',
            handed_over_at=datetime(2027, 1, 1, 1, tzinfo=timezone(timedelta(hours=2))),
            state="TAKEN",
            agent="codex",
            agent_state=state,
            agent_started=True,
        )
        said = _told(item)
        assert "Codex" in said and "2026-12-31 23:00 UTC" in said and "\n" not in said and "{}" not in said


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
    assert not (installed / "agents").exists()  # No key for an extension that is not there.


@pytest.mark.parametrize("kind", ["encrypted", "corrupt", "pipe", "folder", "link"])
def test_add_does_not_touch_what_it_cannot_read(installed: Path, tmp_path: Path, kind: str) -> None:
    target = tmp_path / "panestria.mcpb"
    with zipfile.ZipFile(tmp_path / "zip", "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps({"name": "panestria", "more": "text " * 50}))
    body = bytearray((tmp_path / "zip").read_bytes())
    if kind == "encrypted":
        body[6] |= 1
        body[body.index(b"PK\x01\x02") + 8] |= 1
    else:
        body[45:60] = b"\xff" * 15
    if kind == "pipe":
        os.mkfifo(target)
    elif kind == "folder":
        target.mkdir()
    elif kind == "link":
        target.symlink_to(tmp_path / "none")
    else:
        target.write_bytes(body)
    before = target.lstat()
    done = run("add", "--to", str(tmp_path))
    assert (done.exit_code, json.loads(done.stderr)) == (2, {"code": "extension_file_exists"})
    assert target.lstat().st_ino == before.st_ino


@pytest.mark.parametrize("damage", [b"short\n", b"\n", b"\xff" * 43, b"a" * 20 + b"\n" + b"b" * 22, "open", "link"])
def test_add_replaces_a_key_that_cannot_work(installed: Path, tmp_path: Path, damage: bytes | str) -> None:
    key = installed / "agents/claude-desktop.key"
    key.parent.mkdir(mode=0o700)
    write_private(key, damage if isinstance(damage, bytes) else b"k" * 43)
    if damage == "open":
        key.chmod(0o644)
    elif damage == "link":
        key.rename(tmp_path / "elsewhere")
        key.symlink_to(tmp_path / "elsewhere")
    call = json.dumps(HEADER | {"method": "tools/call", "params": {"name": "work_status"}}) + "\n"
    said = json.loads(CliRunner().invoke(app, ["claude-desktop", "run"], input=call).stdout)["result"]
    assert "not connected" in said["content"][0]["text"]
    assert run("add", "--to", str(tmp_path)).exit_code == 0
    assert extension_key(key) != "k" * 43 and not key.is_symlink()
    if damage == "link":
        assert (tmp_path / "elsewhere").read_bytes() == b"k" * 43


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
