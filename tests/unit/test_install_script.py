"""tools/install.sh: what it installs, what it leaves alone, and what it refuses."""

from __future__ import annotations

import fcntl
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
VERSION = re.search(r'^version = "(.+)"$', (ROOT / "pyproject.toml").read_text(), re.MULTILINE)[1]  # type: ignore[index]
WHEEL = f"panestria-{VERSION}-py3-none-any.whl"

# Makes a program that prints the version, as the real one does. UV_FAILS stops at that step.
UV = f"""#!/bin/sh
echo "$PWD: $*" >>"$HOME/uv.log"
case "$*" in *"${{UV_FAILS:-no such step}}"*) exit 1 ;; *"${{UV_STOPS:-no such step}}"*) kill "$PPID" ;; esac
for last; do :; done
[ "$1" = venv ] || exit 0
mkdir -p "$last/bin"
printf '#!/bin/sh\\necho %s\\n' "${{UV_MAKES:-{VERSION}}}" >"$last/bin/panestria"
chmod +x "$last/bin/panestria"
"""
UNAME = """#!/bin/sh
case "$1" in -s) echo {} ;; *) echo {} ;; esac
"""
CURL = """#!/bin/sh
echo "$*" >>"$HOME/curl.log"
while [ "$1" != --output ]; do shift; done
cp "$RELEASE/$(basename "$2")" "$2"
"""


class Computer:
    def __init__(self, folder: Path) -> None:
        self.home, self.programs, self.release = folder / "a home", folder / "programs", folder / "release files"
        self.temporary = folder / "temporary"
        for new in (self.home, self.programs, self.temporary):
            new.mkdir()
        # Only these programs exist here, so a missing one can be tested, and nothing real is called.
        for (
            name
        ) in "sh awk basename chmod cp dirname env flock id ln mkdir mktemp mv readlink rm sha256sum sync".split():
            found = shutil.which(name, path="/usr/bin:/bin")
            assert found, name
            (self.programs / name).symlink_to(found)
        self.program("uname", UNAME.format("Linux", "x86_64"))
        self.program("uv", UV)
        self.program("curl", CURL)
        built = folder / "dist"
        built.mkdir()
        (built / WHEEL).write_bytes(b"synthetic wheel")
        (built / "sbom-python.json").write_text("{}")
        subprocess.run([sys.executable, ROOT / "tools/release_files.py", built, self.release], check=True)

    def program(self, name: str, text: str) -> None:
        (self.programs / name).unlink(missing_ok=True)
        (self.programs / name).write_text(text)
        (self.programs / name).chmod(0o755)

    def install(
        self, *arguments: str, script: Path | None = None, cwd: Path | None = None, **environment: str
    ) -> subprocess.CompletedProcess[str]:
        """Downloads, unless the arguments say something else."""
        variables = {
            "HOME": str(self.home),
            "PATH": str(self.programs),
            "TMPDIR": str(self.temporary),
            "RELEASE": str(self.release),
            **environment,
        }
        command = [str(self.programs / "sh"), str(script or self.release / "install.sh"), *arguments]
        return subprocess.run(command, env=variables, cwd=cwd, capture_output=True, text=True, timeout=60, check=False)

    @property
    def versions(self) -> Path:
        return self.home / ".local/share/panestria/versions"

    @property
    def link(self) -> Path:
        return self.home / ".local/bin/panestria"

    def log(self, program: str) -> list[str]:
        file = self.home / f"{program}.log"
        return file.read_text().splitlines() if file.exists() else []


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
    environment, dependencies, package = computer.log("uv")
    assert "venv --quiet --no-config --managed-python --python 3.12" in environment
    assert "--compile-bytecode --no-deps --only-binary :all: --require-hashes -r runtime.txt" in dependencies
    assert package.endswith(f"--compile-bytecode --no-deps ./{WHEEL}")
    for call in (environment, dependencies, package):
        # A project or settings in the user's current folder have no effect.
        assert call.startswith(str(computer.temporary)) and "--no-config" in call
    assert list(computer.temporary.iterdir()) == [] and len(list(computer.link.parent.iterdir())) == 1

    again = computer.install(PATH=f"{computer.programs}:{computer.link.parent}")
    assert again.returncode == 0 and "add it to PATH" not in again.stdout
    assert len(computer.log("uv")) == 3 and len(computer.log("curl")) == 2


def test_it_downloads_over_https_and_from_its_own_release(computer: Computer) -> None:
    assert computer.install().returncode == 0
    for request, name in zip(computer.log("curl"), (WHEEL, "runtime.txt"), strict=True):
        assert request.startswith("--proto =https --tlsv1.2 --fail ") and "--location" in request
        assert request.endswith(f"https://github.com/yogeshnaren/panestria/releases/download/v{VERSION}/{name}")


@pytest.mark.parametrize("name", ["release files", "-dash", "relative/folder"])
def test_it_takes_the_files_from_a_folder(computer: Computer, tmp_path: Path, name: str) -> None:
    (tmp_path / name).parent.mkdir(exist_ok=True)
    computer.release.rename(tmp_path / name)
    script = tmp_path / name / "install.sh"
    result = computer.install("--from", name, script=script, cwd=tmp_path, CDPATH="/usr")
    assert result.returncode == 0, result.stderr
    assert computer.log("curl") == [] and computer.link.exists()


def test_the_data_folder_of_the_user_counts(computer: Computer, tmp_path: Path) -> None:
    assert computer.install(XDG_DATA_HOME=str(tmp_path / "data")).returncode == 0
    assert os.readlink(computer.link) == str(tmp_path / "data/panestria/versions" / VERSION / "bin/panestria")
    # A relative one is invalid and has to be ignored, says its specification.
    computer.link.unlink()
    assert computer.install(XDG_DATA_HOME="relative").returncode == 0 and computer.versions.exists()


def test_an_upgrade_switches_the_link_and_keeps_the_rest(computer: Computer) -> None:
    older = computer.versions / "0.0.0.dev1/bin/panestria"
    older.parent.mkdir(parents=True)
    older.write_text("older")
    data = computer.versions.parent / "database.url"
    data.write_text("private")
    computer.link.parent.mkdir(parents=True)
    computer.link.symlink_to(older)
    move = shutil.which("mv", path="/usr/bin:/bin")
    computer.program("mv", f'#!/bin/sh\n[ -L "$3" ] || exit 1 # Never a moment without a command.\nexec {move} "$@"\n')
    for _ in range(2):  # Also somebody who repeats it reads what to do.
        result = computer.install()
        assert result.returncode == 0 and "panestria setup" not in result.stdout
        advice = [
            result.stdout.index(step) for step in ("stop it", "make a backup", "panestria db upgrade", "start it")
        ]
        assert advice == sorted(advice)
        assert os.readlink(computer.link) == str(computer.versions / VERSION / "bin/panestria")
    assert older.read_text() == "older" and data.read_text() == "private"


@pytest.mark.parametrize("step", ["venv", "runtime.txt", "py3-none-any.whl"])
def test_an_interrupted_installation_is_repeated(computer: Computer, step: str) -> None:
    stopped = computer.install(UV_FAILS=step)
    assert stopped.returncode == 1 and "Panestria was not installed: uv could not" in stopped.stderr
    assert not computer.link.exists() and list(computer.temporary.iterdir()) == []
    (computer.versions / VERSION).mkdir(exist_ok=True)
    (computer.versions / VERSION / "left over").touch()
    assert computer.install().returncode == 0
    assert not (computer.versions / VERSION / "left over").exists()


def test_a_program_that_does_not_start_is_never_called_installed(computer: Computer) -> None:
    broken = computer.install(UV_MAKES="another version")
    assert broken.returncode == 1 and "does not start" in broken.stderr and not computer.link.exists()
    assert computer.install().returncode == 0
    # Later, for example because its Python was removed. Then the script repairs it.
    (computer.versions / VERSION / "bin/panestria").write_text("#!/nowhere/python\n")
    before = len(computer.log("uv"))
    assert computer.install().returncode == 0
    assert len(computer.log("uv")) == before + 3
    assert subprocess.check_output([computer.link], text=True) == VERSION + "\n"


def test_a_signal_leaves_nothing_behind(computer: Computer) -> None:
    assert computer.install(UV_STOPS="runtime.txt").returncode == 130
    assert not computer.link.exists() and list(computer.temporary.iterdir()) == []
    assert computer.install(PYTHONHOME="/another", PYTHONPATH="/another").returncode == 0


def test_the_files_are_on_the_disk_before_the_version_counts_as_complete(computer: Computer) -> None:
    computer.program("sync", '#!/bin/sh\n[ -e "$2/.complete" ] || echo "$*" >>"$HOME/sync.log"\n')
    assert computer.install().returncode == 0
    assert computer.log("sync") == [f"-f {computer.versions / VERSION}"]


def test_a_file_that_changes_while_it_is_copied_is_refused(computer: Computer) -> None:
    copy = shutil.which("cp", path="/usr/bin:/bin")
    computer.program("cp", f'#!/bin/sh\n{copy} "$1" "$2"\necho >>"$2"\n')
    result = computer.install("--from", str(computer.release))
    assert result.returncode == 1 and "is damaged or was changed" in result.stderr and computer.log("uv") == []


@pytest.mark.parametrize("source", ["download", "folder"])
@pytest.mark.parametrize("name", [WHEEL, "runtime.txt"])
@pytest.mark.parametrize("problem", ["changed", "missing"])
def test_a_file_that_is_not_the_released_one_is_refused(
    computer: Computer, name: str, problem: str, source: str
) -> None:
    file = computer.release / name
    if problem == "changed":
        file.write_bytes(file.read_bytes() + b"\n")
        # A changed list of checksums does not help. The hashes are in the script.
        (computer.release / "SHA256SUMS").write_text("")
    else:
        file.unlink()
    result = computer.install(*([] if source == "download" else ["--from", str(computer.release)]))
    assert result.returncode == 1 and name in result.stderr and "Panestria was not installed" in result.stderr
    assert computer.log("uv") == [] and not computer.link.exists() and list(computer.temporary.iterdir()) == []


@pytest.mark.parametrize("kind", ["file", "link", "dangling link"])
def test_a_foreign_command_with_this_name_stays(computer: Computer, kind: str) -> None:
    computer.link.parent.mkdir(parents=True)
    if kind == "file":
        computer.link.write_text("mine")
    else:
        computer.link.symlink_to("/usr/bin/true" if kind == "link" else "/nowhere")
    before = os.lstat(computer.link).st_ino
    result = computer.install()
    assert result.returncode == 1 and "move it away and try again" in result.stderr
    assert os.lstat(computer.link).st_ino == before and computer.log("uv") == []


def test_only_one_installation_at_a_time(computer: Computer) -> None:
    computer.versions.mkdir(parents=True)
    with (computer.versions / ".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert "another installation is running" in computer.install().stderr
    assert computer.log("uv") == [] and computer.install().returncode == 0


@pytest.mark.parametrize("tool", ["uv", "curl", "flock", "mktemp", "readlink", "sha256sum"])
def test_it_names_the_program_that_is_missing(computer: Computer, tool: str) -> None:
    (computer.programs / tool).unlink()
    result = computer.install()
    assert result.returncode == 1 and f"it needs the program {tool}." in result.stderr
    assert not computer.versions.exists()


def test_what_it_refuses_at_once(computer: Computer, tmp_path: Path) -> None:
    for arguments in (["--from"], ["--from", str(tmp_path / "nowhere")], ["--other"], [""]):
        assert computer.install(*arguments).returncode == 1
    assert "belongs to no release" in computer.install(script=ROOT / "tools/install.sh").stderr
    computer.program("id", "#!/bin/sh\necho 0\n")
    assert "not as root" in computer.install().stderr
    computer.program("uname", UNAME.format("Darwin", "arm64"))
    assert "only on Linux" in computer.install().stderr
    assert not computer.versions.exists() and computer.log("uv") == []


def test_the_checksums_name_every_file_of_the_release(computer: Computer) -> None:
    names = {path.name for path in computer.release.iterdir()}
    assert names == {WHEEL, "runtime.txt", "install.sh", "SHA256SUMS", "sbom-python.json"}
    subprocess.run(["sha256sum", "--check", "--strict", "SHA256SUMS"], cwd=computer.release, check=True)
    listed = {line.split("  ")[1] for line in (computer.release / "SHA256SUMS").read_text().splitlines()}
    assert listed == names - {"SHA256SUMS"}
