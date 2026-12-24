"""tools/install.sh: what it installs, what it leaves alone, and what it refuses."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
VERSION = re.search(r'^version = "(.+)"$', (ROOT / "pyproject.toml").read_text(), re.MULTILINE)[1]  # type: ignore[index]

# Makes a program that prints the version, as the real one does. UV_FAILS stops at that step.
UV = f"""#!/bin/sh
echo "$*" >>"$UV_LOG"
case "$*" in *"${{UV_FAILS:-nothing}}"*) exit 1 ;; esac
for last; do :; done
[ "$1" = venv ] || exit 0
mkdir -p "$last/bin"
printf '#!/bin/sh\\necho {VERSION}\\n' >"$last/bin/panestria"
chmod +x "$last/bin/panestria"
"""


class Computer:
    def __init__(self, folder: Path) -> None:
        self.home, self.programs, self.release = folder / "a home", folder / "programs", folder / "release files"
        self.home.mkdir()
        self.programs.mkdir()
        self.program("uv", UV)
        built = folder / "dist"
        built.mkdir()
        (built / f"panestria-{VERSION}-py3-none-any.whl").write_bytes(b"synthetic wheel")
        subprocess.run([sys.executable, ROOT / "tools/release_files.py", built, self.release], check=True)

    def program(self, name: str, text: str) -> None:
        (self.programs / name).write_text(text)
        (self.programs / name).chmod(0o755)

    def install(self, *arguments: str, **environment: str) -> subprocess.CompletedProcess[str]:
        path = f"{self.programs}{os.pathsep}/usr/bin{os.pathsep}/bin"
        variables = {"HOME": str(self.home), "PATH": path, "UV_LOG": str(self.home / "uv.log"), **environment}
        command = ["sh", str(self.release / "install.sh"), *(arguments or ("--from", str(self.release)))]
        return subprocess.run(command, env=variables, capture_output=True, text=True, timeout=60, check=False)

    @property
    def versions(self) -> Path:
        return self.home / ".local/share/panestria/versions"

    @property
    def link(self) -> Path:
        return self.home / ".local/bin/panestria"

    def uses_uv(self) -> int:
        log = self.home / "uv.log"
        return len(log.read_text().splitlines()) if log.exists() else 0


@pytest.fixture
def computer(tmp_path: Path) -> Computer:
    if os.geteuid() == 0:
        pytest.skip("the installer refuses root")
    return Computer(tmp_path)


def test_it_installs_once_and_can_be_repeated(computer: Computer) -> None:
    first = computer.install()
    assert first.returncode == 0, first.stderr
    assert "Next: panestria setup" in first.stdout and "add it to PATH" in first.stdout
    assert os.readlink(computer.link) == str(computer.versions / VERSION / "bin/panestria")
    assert subprocess.check_output([computer.link], text=True) == VERSION + "\n"
    log = (computer.home / "uv.log").read_text()
    assert "--require-hashes -r runtime.txt" in log and log.count("--no-deps") == 2
    assert computer.uses_uv() == 3
    assert computer.install().returncode == 0 and computer.uses_uv() == 3


def test_an_upgrade_switches_the_link_and_keeps_the_rest(computer: Computer) -> None:
    older = computer.versions / "0.0.0.dev1/bin/panestria"
    older.parent.mkdir(parents=True)
    older.write_text("older")
    data = computer.versions.parent / "database.url"
    data.write_text("private")
    computer.link.parent.mkdir(parents=True)
    computer.link.symlink_to(older)
    result = computer.install()
    assert result.returncode == 0 and "panestria db upgrade" in result.stdout
    assert os.readlink(computer.link) == str(computer.versions / VERSION / "bin/panestria")
    assert older.read_text() == "older" and data.read_text() == "private"


@pytest.mark.parametrize("step", ["venv", "runtime.txt", "py3-none-any.whl"])
def test_an_interrupted_installation_is_repeated(computer: Computer, step: str) -> None:
    stopped = computer.install(UV_FAILS=step)
    assert stopped.returncode == 1 and "Panestria was not installed: uv could not" in stopped.stderr
    assert not computer.link.exists()
    (computer.versions / VERSION).mkdir(exist_ok=True)
    (computer.versions / VERSION / "left over").touch()
    assert computer.install().returncode == 0
    assert not (computer.versions / VERSION / "left over").exists()


@pytest.mark.parametrize("name", [f"panestria-{VERSION}-py3-none-any.whl", "runtime.txt"])
@pytest.mark.parametrize("problem", ["changed", "missing", "not in the list", "twice in the list"])
def test_a_file_that_is_not_the_released_one_is_refused(computer: Computer, name: str, problem: str) -> None:
    file, sums = computer.release / name, computer.release / "SHA256SUMS"
    if problem == "changed":
        file.write_bytes(file.read_bytes() + b"\n")
    elif problem == "missing":
        file.unlink()
    elif problem == "not in the list":
        sums.write_text("".join(line for line in sums.read_text().splitlines(True) if name not in line))
    else:
        sums.write_text(sums.read_text() + f"{hashlib.sha256(b'other').hexdigest()}  {name}\n")
    result = computer.install()
    assert result.returncode == 1 and "Panestria was not installed" in result.stderr
    assert computer.uses_uv() == 0 and not computer.link.exists()


@pytest.mark.parametrize("kind", ["file", "link", "dangling link"])
def test_a_foreign_command_with_this_name_stays(computer: Computer, kind: str) -> None:
    computer.link.parent.mkdir(parents=True)
    if kind == "file":
        computer.link.write_text("mine")
    else:
        computer.link.symlink_to("/usr/bin/true" if kind == "link" else "/nowhere")
    before = os.lstat(computer.link)
    result = computer.install()
    assert result.returncode == 1 and "Move it away first" in result.stderr
    assert os.lstat(computer.link) == before and computer.uses_uv() == 0


def test_it_downloads_over_https_only_and_from_its_own_release(computer: Computer) -> None:
    computer.program(
        "curl",
        '#!/bin/sh\necho "$*" >>"$HOME/curl.log"\n'
        'while [ "$1" != --output ]; do shift; done\n'
        'cp "$RELEASE/$(basename "$2")" "$2"\n',
    )
    command = ["sh", str(computer.release / "install.sh")]
    variables = {
        "HOME": str(computer.home),
        "PATH": f"{computer.programs}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "UV_LOG": str(computer.home / "uv.log"),
        "RELEASE": str(computer.release),
    }
    result = subprocess.run(command, env=variables, capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    requests = (computer.home / "curl.log").read_text().splitlines()
    assert len(requests) == 3
    for request in requests:
        assert request.startswith("--proto =https --tlsv1.2 --fail ")
        assert f"https://github.com/yogeshnaren/panestria/releases/download/v{VERSION}/" in request


def test_what_it_refuses_at_once(computer: Computer, tmp_path: Path) -> None:
    for arguments in (["--from"], ["--from", str(tmp_path / "nowhere")], ["--other"], [""]):
        assert computer.install(*arguments).returncode == 1
    unreleased = subprocess.run(["sh", ROOT / "tools/install.sh"], capture_output=True, text=True, check=False)
    assert unreleased.returncode == 1 and "belongs to no release" in unreleased.stderr
    computer.program("uname", "#!/bin/sh\necho Darwin arm64\n")
    assert "only on Linux" in computer.install().stderr
    (computer.programs / "uname").unlink()
    (computer.programs / "uv").unlink()
    if shutil.which("uv", path="/usr/bin:/bin") is None:
        assert "needs the program uv" in computer.install().stderr
    assert not computer.versions.exists()
