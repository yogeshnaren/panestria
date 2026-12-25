"""`panestria setup` and `panestria model pull` without Docker: the model comes from a small registry in this test."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from click import unstyle
from typer.testing import CliRunner

from panestria import installation
from panestria.cli import setup
from panestria.cli.main import app
from panestria.fsutil import exclusive_lock, staged, write_private
from panestria.inference import runtime
from panestria.ops import database, doctor, model_files
from panestria.ops.doctor import Check
from panestria.ops.folder import LOCK, RECORD, SetupStopped, open_folder
from panestria.resources.storage import GIB, Capacity

WEIGHTS = bytes(range(256)) * 4000  # 1 MB, so that it comes in more than one piece.
PARTS = [b'{"settings": 1}', WEIGHTS, b"license"]


def sha256(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


class Registry:
    """What the registry of Ollama does with files. ``answers`` replaces the usual answer, one after the other."""

    def __init__(self) -> None:
        self.files = {sha256(part): part for part in PARTS}
        self.requests: list[tuple[str, str | None]] = []
        self.answers: list[Callable[[BaseHTTPRequestHandler], None]] = []
        registry = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                registry.requests.append((self.path, self.headers["Range"]))
                if registry.answers:
                    registry.answers.pop(0)(self)
                else:
                    registry.send(self)

            def log_message(self, *_: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.address = f"http://127.0.0.1:{self.server.server_port}"

    def send(self, request: BaseHTTPRequestHandler, *, stop_after: int | None = None, ranges: bool = True) -> None:
        body = self.files[request.path.rsplit("sha256:")[1]]
        asked = re.fullmatch(r"bytes=(\d+)-", request.headers["Range"] or "")
        start = int(asked[1]) if asked and ranges else 0
        request.send_response(206 if start else 200)
        if start:
            request.send_header("Content-Range", f"bytes {start}-{len(body) - 1}/{len(body)}")
        request.send_header("Content-Length", str(len(body) - start))
        request.end_headers()
        request.wfile.write(body[start:][:stop_after])

    def weights(self) -> list[str | None]:
        """The ranges in which the large file was asked for."""
        return [asked for path, asked in self.requests if path.endswith(sha256(WEIGHTS))]


def status(code: int, **headers: str) -> Callable[[BaseHTTPRequestHandler], None]:
    def answer(request: BaseHTTPRequestHandler) -> None:
        request.send_response(code)
        for name, value in headers.items():
            request.send_header(name, value)
        request.send_header("Content-Length", "0")
        request.end_headers()

    return answer


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty installation on a computer without any model. The pinned model is a very small one."""
    entries = [{"digest": f"sha256:{sha256(part)}", "size": len(part)} for part in PARTS]
    manifest = json.dumps({"config": entries[0], "layers": entries[1:]}).encode()
    monkeypatch.setattr(model_files, "MANIFEST", manifest)
    monkeypatch.setattr(runtime, "MODEL_DIGEST", sha256(manifest))
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    monkeypatch.setattr(model_files, "_ollama_folders", lambda: [tmp_path / "ollama"])
    monkeypatch.setenv("PANESTRIA_HOME", str(tmp_path / "home"))
    monkeypatch.delenv(installation.DATABASE_URL, raising=False)
    return tmp_path / "home"


@pytest.fixture
def registry(home: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Registry]:
    registry = Registry()
    monkeypatch.setattr(model_files, "REGISTRY", registry.address)
    monkeypatch.setattr(model_files, "_SCHEMES", ("http",))
    monkeypatch.setattr(model_files, "_WAITS", (0.0, 0.0))
    for name in ("HTTP_PROXY", "ALL_PROXY", "http_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    thread = threading.Thread(target=registry.server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    yield registry
    registry.server.shutdown()
    registry.server.server_close()


def pull(*options: str) -> tuple[int, dict[str, object]]:
    result = CliRunner().invoke(app, ["model", "pull", "--json", *options])
    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    return result.exit_code, json.loads(result.stdout)


def is_complete(home: Path) -> bool:
    """As the start of Ask looks at it."""
    return all(sha256(path.read_bytes()) == wanted for path, wanted in runtime.model_files(home / "models"))


def files(folder: Path) -> set[str]:
    return {path.name for path in folder.rglob("*") if not path.is_dir()} - {RECORD, LOCK}


def test_the_manifest_in_the_package_is_the_pinned_one() -> None:
    assert sha256(model_files.MANIFEST) == runtime.MODEL_DIGEST
    assert model_files.REGISTRY.startswith("https://") and model_files._SCHEMES == ("https",)


def test_the_model_is_downloaded_and_then_nothing_more(home: Path, registry: Registry) -> None:
    assert pull("--yes") == (0, {"schema_version": 1, "status": "READY", "model": runtime.MODEL, "files_added": 3})
    assert is_complete(home) and len(files(home)) == len(PARTS) + 1
    assert {path for path, _ in registry.requests} == {f"/v2/library/qwen2.5/blobs/sha256:{sha256(p)}" for p in PARTS}
    for path in (home, *home.rglob("*")):
        assert path.name == LOCK or not path.stat().st_mode & 0o077, path
    before = len(registry.requests)
    assert pull()[1]["files_added"] == 0  # It needs no yes, because it loads nothing.
    assert len(registry.requests) == before


def test_a_lost_connection_goes_on_where_it_was(home: Path, registry: Registry) -> None:
    lose = lambda request: registry.send(request, stop_after=300_000)  # noqa: E731
    registry.answers = [registry.send, lose, lose]
    assert pull("--yes")[0] == 0 and is_complete(home)
    first, *later = registry.weights()
    assert first is None and len(later) == 2
    starts = [int(re.fullmatch(r"bytes=(\d+)-", asked or "")[1]) for asked in later]  # type: ignore[index]
    assert 0 < starts[0] < starts[1] < len(WEIGHTS)


def test_the_next_run_goes_on_where_the_last_one_stopped(home: Path, registry: Registry) -> None:
    lose = lambda request: registry.send(request, stop_after=300_000)  # noqa: E731
    registry.answers = [registry.send, lose, status(503), status(429), status(503)]
    code, stopped = pull("--yes")
    assert code == 2 and "does not answer" in str(stopped["found"])
    assert files(home) == {f"sha256-{sha256(PARTS[0])}", f"sha256-{sha256(WEIGHTS)}-partial"}
    assert pull("--yes")[1]["files_added"] == 2 and is_complete(home)
    assert registry.weights()[-1] not in (None, "bytes=0-")


def test_a_server_that_cannot_go_on_in_the_middle(home: Path, registry: Registry) -> None:
    whole = lambda request: registry.send(request, ranges=False)  # noqa: E731
    registry.answers = [registry.send, lambda request: registry.send(request, stop_after=300_000), whole]
    assert pull("--yes")[0] == 0 and is_complete(home)


def test_a_damaged_piece_is_loaded_again(home: Path, registry: Registry) -> None:
    """A power loss can leave a file with its size, but without its content."""
    with open_folder() as folder:
        piece = model_files.blob(home / "models", sha256(WEIGHTS) + "-partial")
        folder.will_make(piece)
        piece.parent.mkdir(parents=True, mode=0o700)
        piece.write_bytes(bytes(500_000))
    assert pull("--yes")[0] == 0 and is_complete(home)
    assert registry.weights() == ["bytes=500000-", None]


@pytest.mark.parametrize("other", [bytes(len(WEIGHTS)), WEIGHTS + b"more"], ids=["other", "longer"])
def test_other_content_never_gets_the_final_name(home: Path, registry: Registry, other: bytes) -> None:
    registry.files[sha256(WEIGHTS)] = other
    code, stopped = pull("--yes")
    assert code == 2 and stopped["code"] == "model_download_failed"
    assert ("sends more" in str(stopped["found"])) == (len(other) > len(WEIGHTS))  # It does not go on until the end.
    assert f"sha256-{sha256(WEIGHTS)}" not in files(home) and "1.5b-instruct" not in files(home)


def test_only_https(home: Path, registry: Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    for place in ("file:///etc/hostname", "ftp://127.0.0.1/", "https://127.0.0.1:1/"):
        registry.requests.clear()
        registry.answers = [status(307, Location=place)]
        code, stopped = pull("--yes")
        assert code == 2 and "without encryption" in str(stopped["found"]), place
        assert len(registry.requests) == 1
    monkeypatch.undo()
    # Now with what the package ships, apart from the address.
    monkeypatch.setenv("PANESTRIA_HOME", str(home))
    monkeypatch.setattr(model_files, "REGISTRY", registry.address)
    monkeypatch.setattr(model_files, "_ollama_folders", lambda: [])
    registry.requests.clear()
    code, stopped = pull("--yes")
    assert code == 2 and "without encryption" in str(stopped["found"]) and registry.requests == []


def test_redirects(home: Path, registry: Registry) -> None:
    """The real registry sends every download on to another host."""
    elsewhere = registry.address.replace("127.0.0.1", "localhost") + f"/other/sha256:{sha256(PARTS[0])}"
    registry.answers = [status(307, Location=elsewhere)]
    assert pull("--yes")[0] == 0 and is_complete(home)
    assert registry.requests[1][0].startswith("/other/")


def test_a_circle_and_a_refusal_end(home: Path, registry: Registry) -> None:
    registry.answers = [status(307, Location="/again")] * 50
    assert "circle" in str(pull("--yes")[1]["found"]) and len(registry.requests) < 10
    registry.requests.clear()
    registry.answers = [status(404)]
    assert "HTTP 404" in str(pull("--yes")[1]["found"]) and len(registry.requests) == 1


def put_into(folder: Path, parts: list[bytes]) -> None:
    (folder / "blobs").mkdir(parents=True, exist_ok=True)
    for part in parts:
        (folder / "blobs" / f"sha256-{sha256(part)}").write_bytes(part)


def test_the_model_of_ollama_is_copied(home: Path, registry: Registry, tmp_path: Path) -> None:
    theirs = tmp_path / "ollama"
    put_into(theirs, PARTS)
    weights = model_files.blob(theirs, sha256(WEIGHTS))
    before = {path: (path.stat().st_ino, path.stat().st_ctime_ns) for path in theirs.rglob("*")}
    assert pull()[1]["files_added"] == 3 and is_complete(home)  # Without a download, it needs no yes.
    assert registry.requests == []
    assert {path: (path.stat().st_ino, path.stat().st_ctime_ns) for path in theirs.rglob("*")} == before
    copy = model_files.blob(home / "models", sha256(WEIGHTS))
    assert not copy.is_symlink() and copy.stat().st_ino != weights.stat().st_ino


def test_a_damaged_file_of_ollama_is_not_used(home: Path, registry: Registry, tmp_path: Path) -> None:
    put_into(tmp_path / "ollama", PARTS)
    model_files.blob(tmp_path / "ollama", sha256(WEIGHTS)).write_bytes(bytes(len(WEIGHTS)))
    assert pull("--yes")[0] == 0 and is_complete(home)
    assert len(registry.weights()) == len(registry.requests) == 1


def test_files_of_the_owner_are_never_replaced(home: Path, registry: Registry) -> None:
    put_into(home / "models", [PARTS[0]])
    damaged = model_files.blob(home / "models", sha256(WEIGHTS))
    damaged.write_bytes(b"something")
    code, stopped = pull("--yes")
    assert code == 2 and stopped["code"] == "model_file_damaged" and str(damaged) in str(stopped["advice"])
    assert damaged.read_bytes() == b"something" and registry.requests == []
    damaged.unlink()
    assert pull("--yes")[0] == 0 and is_complete(home)
    damaged.write_bytes(bytes(len(WEIGHTS)))  # Now it is one that setup has made.
    assert pull("--yes")[0] == 0 and is_complete(home)


def test_a_folder_that_ask_would_refuse(home: Path, registry: Registry, tmp_path: Path) -> None:
    home.mkdir()
    (home / "models").symlink_to(tmp_path)
    assert pull("--yes")[1]["code"] == "model_folder_invalid"
    (home / "models").unlink()
    (home / "models/blobs").mkdir(parents=True)
    (home / "models/blobs/link").symlink_to(tmp_path)
    assert pull("--yes")[1]["code"] == "model_folder_invalid"
    (home / "models/blobs/link").unlink()
    (home / "models/letter.txt").write_text("private")
    assert pull("--yes")[1]["code"] == "model_folder_invalid"
    assert registry.requests == [] and (home / "models/letter.txt").read_text() == "private"


def test_nothing_is_downloaded_without_a_yes(home: Path, registry: Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    result = CliRunner().invoke(app, ["model", "pull"])
    assert result.exit_code == 2 and "--yes" in result.stderr
    assert f"{runtime.MODEL}: about 1 MB from {registry.address}" in result.stderr
    monkeypatch.setattr(setup, "_somebody_is_here", lambda: True)
    assert CliRunner().invoke(app, ["model", "pull"], input="n\n").exit_code == 2
    assert CliRunner().invoke(app, ["model", "pull"], input="\n").exit_code == 2
    assert registry.requests == []
    assert CliRunner().invoke(app, ["model", "pull"], input="y\n").exit_code == 0 and is_complete(home)


def test_a_full_disk_is_seen_before_the_download(
    home: Path, registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(doctor, "capacity", lambda _: Capacity("OBSERVED", available_bytes=2 * GIB))
    assert pull("--yes")[1]["code"] == "disk_space_required" and registry.requests == []


def test_the_folder_of_an_installation(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home.mkdir()
    home.chmod(0o775)  # As `uv venv` leaves it with the umask of Ubuntu.
    with open_folder() as folder:
        assert stat.S_IMODE(home.stat().st_mode) == 0o755
        assert folder.made() == []
    with exclusive_lock(home / LOCK), pytest.raises(SetupStopped, match="setup_already_running"), open_folder():
        pass
    for name, problem in (("/none/with,comma", "Docker cannot use"), (str(home / ("x" * 100)), "too long")):
        monkeypatch.setenv("PANESTRIA_HOME", name)
        with pytest.raises(SetupStopped, match="installation_folder_name_invalid") as stopped, open_folder():
            pass
        assert problem in stopped.value.found and not Path(name).exists()
    monkeypatch.setenv("PANESTRIA_HOME", str(home / "none"))
    with pytest.raises(SetupStopped, match="setup_required"), open_folder(create=False):
        pass
    assert not (home / "none").exists()


def test_only_what_setup_has_made_is_deleted(home: Path, tmp_path: Path) -> None:
    (home / "local").mkdir(parents=True)
    (home / "database.url").write_text("of the owner")
    precious = tmp_path / "precious"
    precious.write_text("keep")
    with open_folder() as folder:
        new = [home / "database.url", home / "local", home / "models", home / "models/a", home / "models/b"]
        folder.will_make(*new)
        (home / "models").mkdir()
        (home / "models/a").write_text("made")
        (home / "models/b").symlink_to(precious)
        staged(home / "models/a").write_text("left over")
    with open_folder() as folder:
        assert folder.made() == [home / "models", home / "models/a", home / "models/b"]
        assert folder.delete_made() == []
    assert files(home) == {"database.url"} and (home / "local").is_dir() and precious.read_text() == "keep"


def test_files_of_the_owner_in_a_folder_of_setup_stay(home: Path) -> None:
    with open_folder() as folder:
        folder.will_make(home / "models", home / "models/a")
        (home / "models").mkdir()
        for name in ("a", "mine"):
            (home / "models" / name).write_text(name)
        assert folder.delete_made() == [home / "models"]
    assert files(home) == {"mine"}


def test_a_changed_record_names_nothing_outside(home: Path, tmp_path: Path) -> None:
    home.mkdir()
    (tmp_path / "precious").write_text("keep")
    write_private(home / RECORD, json.dumps({"made": ["../precious", str(tmp_path / "precious"), "", "."]}).encode())
    with open_folder() as folder:
        assert folder.made() in ([], [home])
    (home / RECORD).chmod(0o644)
    with pytest.raises(SetupStopped, match="setup_record_invalid"), open_folder():
        pass


def test_a_private_file_is_replaced_as_a_whole(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "file"
    write_private(path, b"old")
    staged(path).write_bytes(b"of an interrupted run")
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", lambda *_: (_ for _ in ()).throw(OSError("interrupted")))
        with pytest.raises(OSError, match="interrupted"):
            write_private(path, b"new")
    assert path.read_bytes() == b"old"
    write_private(path, b"new")
    assert path.read_bytes() == b"new" and stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not staged(path).exists()


@pytest.fixture
def ready(home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A computer without problems, on which setup must not get as far as Docker."""
    monkeypatch.setattr(doctor, "BEFORE_SETUP", (("system", lambda: Check("system", "OK", "")),))
    monkeypatch.setattr(doctor, "port_check", lambda *_: Check("port", "OK", ""))
    monkeypatch.setattr(database, "_docker", lambda *_, **__: pytest.fail("Docker was used"))
    monkeypatch.setattr(doctor, "missing_images", lambda: pytest.fail("Docker was used"))
    return home


def set_up(*options: str) -> dict[str, object]:
    result = CliRunner().invoke(app, ["setup", "--json", "--yes", *options])
    assert result.exit_code == 2, result.output
    return json.loads(result.stdout)


def test_setup_stops_at_problems_that_it_cannot_repair(ready: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    checks = [Check("docker", "PROBLEM", "No Docker", "Install it."), Check("power", "PROBLEM", "Battery", "Charge.")]
    monkeypatch.setattr(doctor, "BEFORE_SETUP", tuple((c.name, lambda c=c: c) for c in checks))
    stopped = set_up()
    assert stopped["code"] == "computer_not_ready" and not ready.exists()
    assert "No Docker" in str(stopped["found"]) and "Battery" in str(stopped["found"])
    shown = CliRunner().invoke(app, ["setup"])
    assert shown.exit_code == 2 and shown.stdout == ""
    assert "Install it." in shown.stderr and "Charge." in shown.stderr


def test_setup_does_not_mix_two_databases(ready: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(installation.DATABASE_URL, "postgresql://someone:synthetic-password@127.0.0.1:1/other")
    stopped = set_up()
    assert stopped["code"] == "database_address_exported" and "synthetic-password" not in str(stopped)
    monkeypatch.setenv(installation.DATABASE_URL, "")
    assert set_up()["code"] == "database_address_exported"
    monkeypatch.delenv(installation.DATABASE_URL)
    (ready / "database.url").write_text("postgresql://someone:synthetic-password@127.0.0.1:1/other")
    (ready / "database.url").chmod(0o644)
    stopped = set_up()
    assert stopped["code"] == "stored_database_address_not_private_or_invalid" and "synthetic-password" not in str(
        stopped
    )


def test_a_folder_must_have_its_whole_path(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PANESTRIA_HOME", "a/folder")
    for command in (["setup"], ["model", "pull"], ["uninstall"]):
        result = CliRunner().invoke(app, command)
        assert result.exit_code == 2 and "unset PANESTRIA_HOME" in result.stderr, command


@pytest.mark.parametrize("command", [["setup"], ["model", "pull"], ["uninstall"]])
def test_the_help(command: list[str]) -> None:
    """The installer sends new users to `panestria setup --help`."""
    result = CliRunner().invoke(app, [*command, "--help"])
    assert result.exit_code == 0 and "--yes" in unstyle(result.stdout)  # GitHub's CI gets it in colours.


def test_the_text_for_people_goes_to_stderr(home: Path, registry: Registry) -> None:
    result = CliRunner().invoke(app, ["model", "pull", "--yes"])
    assert result.stdout == f"The local model {runtime.MODEL} is complete.\n"
    assert "Together about 1 MB" in result.stderr
