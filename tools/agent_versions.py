"""Test a new version of an agent's program, before Panestria accepts it.

`.github/workflows/agent-versions.yml` runs this every day.

    python tools/agent_versions.py new REPORTED      the versions to test: a file with the titles of earlier reports
    python tools/agent_versions.py check VERSION... --results FOLDER

`check` downloads each version from the vendor, compares it with the checksum that the vendor's release names, and runs
the tests of the adapter with it. They have a stand-in for the vendor's servers: no account, no model, no network. For
every version it writes a report, with the lines for `agent_versions.json` if all tests passed. A person adds them.

The newest version that is already accepted is tested first. If that one fails, the fault is not in the new version. A
version that cannot be downloaded gets no report, so the next day tries it again.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import xml.etree.ElementTree as ElementTree
from collections.abc import Collection, Iterable
from pathlib import Path
from typing import Any

from panestria.execution.agent_programs import by_number, tested

ROOT = Path(__file__).resolve().parents[1]
TAGS = "https://github.com/openai/codex"
RELEASE = "https://api.github.com/repos/openai/codex/releases/tags/rust-v"
PACKAGE = "codex-package-x86_64-unknown-linux-musl.tar.gz"
PROGRAMS = ("codex", "codex-code-mode-host")
TESTS = ("tests/integration/test_codex_threads_live.py", "tests/integration/test_codex_container_live.py")
MOST = 3  # Reports of one run, because each one is a download of about 160 MB.
MOST_BYTES = 1024**3
_VERSION = re.compile(r"\d{1,6}\.\d{1,6}\.\d{1,6}")  # Nothing that the vendor calls a preview.


class Problem(Exception):
    """The version is not as Panestria needs it."""


class NotNow(Exception):
    """It could not be downloaded, or not completely. That says nothing about the version."""


def released() -> list[str]:
    said = subprocess.run(
        ["git", "ls-remote", "--tags", "--refs", TAGS, "refs/tags/rust-v*"], capture_output=True, text=True, check=True
    )
    return [line.rpartition("/rust-v")[2] for line in said.stdout.splitlines()]


def wanted(released: Iterable[str], accepted: Collection[str], reported: Iterable[str]) -> list[str]:
    """The newest ones first. Nothing older than what is accepted, and nothing twice."""
    oldest, known = min(map(by_number, accepted)), {*accepted}
    known |= {found[1] for title in reported if (found := re.fullmatch(r"Codex (\S+): .+", title.strip()))}
    new = {version for version in released if _VERSION.fullmatch(version) and version not in known}
    return sorted((version for version in new if by_number(version) > oldest), key=by_number, reverse=True)


def download(version: str, folder: Path, release: str = RELEASE) -> None:
    """The two programs that Panestria uses, from the package that the vendor's own installer takes."""
    package = folder / "package"
    try:
        _fetch(release + version, package)
    except (OSError, http.client.HTTPException, ValueError, LookupError, TypeError) as error:
        raise NotNow(f"{type(error).__name__}: {error}") from None
    with tarfile.open(package) as archive:
        for name in PROGRAMS:
            found = [one for one in archive if one.name.removeprefix("./") == f"bin/{name}"]
            if len(found) != 1 or not found[0].isfile() or found[0].size > MOST_BYTES:
                raise Problem(f"The package has no program with the name {name}.")
            with (folder / name).open("xb") as program:
                program.write(archive.extractfile(found[0]).read())  # type: ignore[union-attr]
            (folder / name).chmod(0o755)
    package.unlink()


def _fetch(release: str, package: Path) -> None:
    with _open(release) as answer:
        assets = [asset for asset in json.load(answer)["assets"] if asset["name"] == PACKAGE]
    if len(assets) != 1 or not re.fullmatch("sha256:[0-9a-f]{64}", str(assets[0].get("digest"))):
        raise NotNow("The release has no such package, or no checksum for it.")
    digest, size = hashlib.sha256(), 0
    with _open(assets[0]["browser_download_url"]) as answer, package.open("xb") as file:
        while block := answer.read(1024 * 1024):
            digest.update(block)
            file.write(block)
            if (size := size + len(block)) > MOST_BYTES:
                raise NotNow("The package is too big.")
    if f"sha256:{digest.hexdigest()}" != assets[0]["digest"]:
        raise NotNow("The package has another checksum than the release says.")


def _open(address: str) -> Any:
    asked = urllib.request.Request(address, headers={"User-Agent": "agent-versions"})
    return urllib.request.urlopen(asked, timeout=60)


def tests_of(folder: Path, before: Path) -> tuple[int, list[str]]:
    """How many tests ran, and those that did not pass. One that was skipped did not pass."""
    with tempfile.TemporaryDirectory() as place:
        results = Path(place, "results.xml")
        named = {"PANESTRIA_TEST_CODEX": str(folder), "PANESTRIA_TEST_CODEX_BEFORE": str(before)}
        # A new program gets nothing of what the job has.
        env = {name: value for name, value in os.environ.items() if not re.search("TOKEN|SECRET|KEY|ACTIONS_", name)}
        command = [sys.executable, "-m", "pytest", "-q", "-m", "live", f"--junitxml={results}", *TESTS]
        ended = subprocess.run(command, cwd=ROOT, env=env | named, stdin=subprocess.DEVNULL, timeout=1200).returncode
        cases = [*ElementTree.parse(results).iter("testcase")] if results.exists() else []
    wrong = {"failure", "error", "skipped"}
    failed = [str(case.get("name")) for case in cases if any(part.tag in wrong for part in case)]
    if ended and not failed or not cases:
        failed.append("the tests as a whole")
    return len(cases), failed


def said_version(folder: Path) -> str:
    """Without a network, and in a home of its own."""
    with tempfile.TemporaryDirectory() as home:
        env = {"PATH": os.environ["PATH"], "HOME": home, "CODEX_HOME": home}
        command = ["unshare", "-rn", str(folder / "codex"), "--version"]
        said = subprocess.run(command, capture_output=True, text=True, env=env, timeout=60)
    return said.stdout.strip().removeprefix("codex-cli ")


def report(version: str, files: dict[str, str], ran: int, problems: list[str]) -> tuple[str, str]:
    """A title and a text. `wanted` finds the version in the title again."""
    if problems:
        text = "Panestria does not accept this version. What did not pass:\n\n"
        return f"Codex {version}: not passed", text + "".join(f"- {problem}\n" for problem in problems)
    entry = json.dumps({version: files}, indent=2)[2:-2]
    text = f"All {ran} tests of the adapter passed with it, without an account and without a real model.\n\n"
    text += "To accept it, add this to `src/panestria/execution/agent_versions.json` in a pull request:\n\n"
    return f"Codex {version}: passed", f"{text}```json\n{entry}\n```\n"


def check(versions: list[str], results: Path) -> int:
    accepted = tested("codex")
    if not versions or not all(_VERSION.fullmatch(version) for version in versions):
        raise SystemExit("Name the versions, like 1.2.3.")
    results.mkdir(parents=True, exist_ok=True)
    known, not_now, reports = next(iter(accepted)), list[str](), 0
    with tempfile.TemporaryDirectory() as place:
        before = Path(place, "accepted")
        before.mkdir()
        download(known, before)
        if _files(before) != accepted[known]:
            raise SystemExit(f"Codex {known} is not the one that Panestria accepts any more.")
        all_of_them, failed = tests_of(before, before)
        if failed:
            raise SystemExit(f"Codex {known} is accepted and does not pass here, so this says nothing: {failed}")
        for version in versions:
            if reports == MOST:
                break
            with tempfile.TemporaryDirectory(dir=place) as new:
                folder, ran, files = Path(new), 0, dict[str, str]()
                try:
                    download(version, folder)
                    files = _files(folder)
                    if (said := said_version(folder)) != version:
                        raise Problem(f"The program says that it is {said[:100]!r}.")
                    ran, problems = tests_of(folder, before)
                    if ran != all_of_them:
                        problems.append(f"{ran} tests ran, and not {all_of_them}")
                except NotNow as error:
                    not_now.append(f"{version}: {error}\n")
                    continue
                except (Problem, OSError, tarfile.TarError, subprocess.SubprocessError) as error:
                    problems = [str(error)]
            title, text = report(version, files, ran, problems)
            print(title, text, sep="\n")
            (results / f"{version}.title").write_text(title)
            (results / f"{version}.md").write_text(text)
            reports += 1
    print("Not downloaded, so not tested:", *not_now or ["none"], sep="\n")
    (results / "not-downloaded.txt").write_text("".join(not_now))
    return 0


def _files(folder: Path) -> dict[str, str]:
    return {name: hashlib.sha256((folder / name).read_bytes()).hexdigest() for name in PROGRAMS}


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("new").add_argument("reported", type=Path)
    one = commands.add_parser("check")
    one.add_argument("versions", nargs="+")
    one.add_argument("--results", type=Path, required=True)
    asked = parser.parse_args(arguments)
    if asked.command == "check":
        return check(asked.versions, asked.results)
    print(*wanted(released(), tested("codex"), asked.reported.read_text().splitlines()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
