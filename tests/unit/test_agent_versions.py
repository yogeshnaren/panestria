"""The tool that tests a new version of an agent. The vendor is a server of this test, and its programs are text."""

from __future__ import annotations

import hashlib
import http.server
import importlib.util
import io
import json
import re
import subprocess
import tarfile
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location("agent_versions", ROOT / "tools/agent_versions.py")
assert _SPEC and _SPEC.loader
tool = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(tool)

PROGRAMS = {"bin/codex": b"new codex", "bin/codex-code-mode-host": b"new host"}


def package(members: dict[str, bytes], link: str = "") -> bytes:
    made = io.BytesIO()
    with tarfile.open(fileobj=made, mode="w:gz") as archive:
        for name, text in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(text)
            if name == link:
                info.type, info.linkname, info.size = tarfile.SYMTYPE, "/etc/passwd", 0
            archive.addfile(info, io.BytesIO(text))
    return made.getvalue()


class Vendor(http.server.BaseHTTPRequestHandler):
    packages: dict[str, bytes] = {}
    digests: dict[str, str | None] = {}

    def log_message(self, *_: Any) -> None:
        pass

    def do_GET(self) -> None:
        what, version = self.path.strip("/").split("/")
        body = self.packages.get(version)
        if what == "release" and body is not None:
            address = f"http://{self.headers['host']}/package/{version}"
            digest = self.digests.get(version, f"sha256:{hashlib.sha256(body).hexdigest()}")
            asset = {"name": tool.PACKAGE, "digest": digest, "browser_download_url": address}
            body = json.dumps({"assets": [{"name": "another"}, asset]}).encode()
        self.send_response(200 if body is not None else 404)
        self.end_headers()
        self.wfile.write(body or b"")


@pytest.fixture
def vendor() -> Iterator[Any]:
    kind = type("OneVendor", (Vendor,), {"packages": {}, "digests": {}})
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), kind) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        kind.address = f"http://127.0.0.1:{server.server_address[1]}/release/"  # type: ignore[attr-defined]
        yield kind
        server.shutdown()


def test_what_is_new() -> None:
    released = ["0.9.0", "0.163.0", "0.164.0", "0.170.1", "0.180.0", "0.181.0-alpha.1", "", "0.99999999.0"]
    accepted = {"0.163.0": {}, "0.100.0": {}}
    assert tool.wanted(released, accepted, []) == ["0.180.0", "0.170.1", "0.164.0"]
    reported = ["Codex 0.180.0: passed\n", "Codex 0.164.0: not passed", "Codex 0.170.1 does not start", "Nightly"]
    assert tool.wanted(released, accepted, reported) == ["0.170.1"]
    assert tool.wanted(released, {"0.180.0": {}}, []) == []


@pytest.mark.parametrize("problems", [[], ["a test"]])
def test_a_report_is_found_again(problems: list[str]) -> None:
    title, text = tool.report("0.164.0", {"codex": "1" * 64}, 41, problems)
    assert tool.wanted(["0.164.0"], {"0.163.0": {}}, [title]) == []
    if problems:
        assert "a test" in text and "```" not in text
    else:
        entry = re.search("```json\n(.+)```", text, re.S)
        assert entry and json.loads("{" + entry[1] + "}") == {"0.164.0": {"codex": "1" * 64}}


def test_the_two_programs_come_out_of_the_package(vendor: Any, tmp_path: Path) -> None:
    vendor.packages["0.164.0"] = package({**PROGRAMS, "../outside": b"x", "bin/another": b"x"})
    tool.download("0.164.0", tmp_path, vendor.address)
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == {
        "codex": b"new codex",
        "codex-code-mode-host": b"new host",
    }
    assert (tmp_path / "codex").stat().st_mode & 0o777 == 0o755


@pytest.mark.parametrize("wrong", ["another digest", "no digest", "too big", "no host", "a link", "no release"])
def test_a_package_that_is_not_as_it_should_be(
    vendor: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wrong: str
) -> None:
    members = {"bin/codex": b"x"} if wrong == "no host" else PROGRAMS
    if wrong != "no release":
        vendor.packages["0.164.0"] = package(members, "bin/codex" if wrong == "a link" else "")
    if "digest" in wrong:
        vendor.digests["0.164.0"] = None if wrong == "no digest" else "sha256:" + "0" * 64
    if wrong == "too big":
        monkeypatch.setattr(tool, "MOST_BYTES", 10)
    of_the_version = wrong in ("no host", "a link")  # The rest can be right tomorrow.
    with pytest.raises(tool.Problem if of_the_version else tool.NotNow):
        tool.download("0.164.0", tmp_path, vendor.address)
    if "digest" in wrong or wrong in ("too big", "a link"):
        assert not (tmp_path / "codex").exists()


class Tries:
    """`check` without the vendor and without the tests."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.failed: dict[str, list[str]] = {}
        self.ran: dict[str, int] = {}
        self.says: dict[str, str] = {}
        self.tried: list[tuple[str, str]] = []
        monkeypatch.setattr(tool, "download", self.download)
        monkeypatch.setattr(tool, "tests_of", self.tests_of)
        monkeypatch.setattr(tool, "said_version", lambda folder: self.says.get(self.of(folder), self.of(folder)))
        files = {name: hashlib.sha256(f"{name} 0.163.0".encode()).hexdigest() for name in tool.PROGRAMS}
        monkeypatch.setattr(tool, "tested", lambda _agent: {"0.163.0": files, "0.100.0": {}})

    def of(self, folder: Path) -> str:
        return (folder / "codex").read_text().split()[1]

    def download(self, version: str, folder: Path) -> None:
        if version == "0.404.0":
            raise tool.NotNow("not found")
        for name in tool.PROGRAMS:
            (folder / name).write_text(f"{name} {version}")

    def tests_of(self, folder: Path, before: Path) -> tuple[int, list[str]]:
        self.tried.append((self.of(folder), self.of(before)))
        return self.ran.get(self.of(folder), 41), [*self.failed.get(self.of(folder), [])]


def test_every_version_gets_a_report(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    tries = Tries(monkeypatch)
    tries.failed["0.165.0"], tries.says["0.166.0"] = ["test_a", "test_b"], "0.999.0"
    versions = ["0.404.0", "0.166.0", "0.165.0", "0.164.0"]
    assert tool.main(["check", *versions, "--results", str(tmp_path / "results")]) == 0
    assert tries.tried == [("0.163.0", "0.163.0"), ("0.165.0", "0.163.0"), ("0.164.0", "0.163.0")]
    titles = {path.stem: path.read_text() for path in (tmp_path / "results").glob("*.title")}
    assert titles == {
        "0.166.0": "Codex 0.166.0: not passed",
        "0.165.0": "Codex 0.165.0: not passed",
        "0.164.0": "Codex 0.164.0: passed",
    }
    assert (tmp_path / "results/not-downloaded.txt").read_text() == "0.404.0: not found\n"  # Tomorrow again.
    texts = {path.stem: path.read_text() for path in (tmp_path / "results").glob("*.md")}
    assert "'0.999.0'" in texts["0.166.0"] and "- test_b\n" in texts["0.165.0"]
    assert hashlib.sha256(b"codex 0.164.0").hexdigest() in texts["0.164.0"]


def test_three_versions_at_most_and_none_with_fewer_tests(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    tries = Tries(monkeypatch)
    tries.ran["0.168.0"] = 18
    tool.check(["0.404.0", "0.168.0", "0.167.0", "0.166.0", "0.165.0"], tmp_path)
    titles = sorted(path.read_text() for path in tmp_path.glob("*.title"))
    assert titles == ["Codex 0.166.0: passed", "Codex 0.167.0: passed", "Codex 0.168.0: not passed"]
    assert "18 tests ran, and not 41" in (tmp_path / "0.168.0.md").read_text()


def test_a_new_version_is_not_blamed_for_a_fault_of_the_job(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    tries = Tries(monkeypatch)
    tries.failed["0.163.0"] = ["test_a"]
    with pytest.raises(SystemExit, match="says nothing"):
        tool.check(["0.164.0"], tmp_path)
    monkeypatch.setattr(tool, "tested", lambda _agent: {"0.163.0": {"codex": "0" * 64}})
    with pytest.raises(SystemExit, match="is not the one"):
        tool.check(["0.164.0"], tmp_path)
    for wrong in ([], ["../0.1.0"], ["0.164.0", "latest"]):
        with pytest.raises(SystemExit, match="Name the versions"):
            tool.check(wrong, tmp_path)
    assert not list(tmp_path.iterdir()) and tries.tried == [("0.163.0", "0.163.0")]


def test_the_job_finds_its_own_reports() -> None:
    """`gh issue list --app github-actions` finds none of them. This asks for the user that the job writes as."""
    text = (ROOT / ".github/workflows/agent-versions.yml").read_text()
    assert text.count("issues?creator=github-actions%5Bbot%5D&state=") == 2 and "issue list" not in text


@pytest.mark.parametrize("result", ["passed", "failed", "skipped", "none", "broken"])
def test_only_tests_that_ran_and_passed_count(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, result: str) -> None:
    inside = {"failed": "<failure/>", "skipped": "<properties/><skipped/>"}.get(result, "")
    case = "" if result == "none" else f'<testcase name="test_a">{inside}</testcase>'
    seen: dict[str, Any] = {}

    def run(command: list[str], env: dict[str, str], **_: Any) -> Any:
        seen.update(env)
        (path,) = [word.partition("=")[2] for word in command if word.startswith("--junitxml=")]
        Path(path).write_text(f"<testsuites><testsuite>{case}</testsuite></testsuites>")
        return subprocess.CompletedProcess(command, {"passed": 0, "skipped": 0}.get(result, 1))

    monkeypatch.setattr(tool.subprocess, "run", run)
    monkeypatch.setenv("GH_TOKEN", "secret")
    monkeypatch.setenv("ACTIONS_RUNTIME_URL", "secret")
    ran, failed = tool.tests_of(tmp_path / "new", tmp_path / "before")
    assert failed == {"passed": [], "none": ["the tests as a whole"], "broken": ["the tests as a whole"]}.get(
        result, ["test_a"]
    )
    assert ran == (0 if result == "none" else 1) and "secret" not in seen.values()
    assert {Path(name).name for name in tool.TESTS} == {"test_codex_threads_live.py", "test_codex_container_live.py"}
    assert seen["PANESTRIA_TEST_CODEX"].endswith("/new") and seen["PANESTRIA_TEST_CODEX_BEFORE"].endswith("/before")


def test_the_guide_names_a_version_that_is_accepted() -> None:
    guide = (ROOT / "docs/user/GETTING-STARTED.md").read_text()
    newest = next(iter(tool.tested("codex")))
    assert f"--release {newest}\n" in guide and f"The newest one is {newest} now." in guide
