"""E11 with the real image: the copy is what the image holds, sandboxes use it, and nobody can change it."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from panestria.sandbox import compiled
from panestria.sandbox.compiled import LIBRARY, compiled_library, prepare_compiled_library
from panestria.sandbox.profiles import DEFAULT_IMAGE, SandboxProfile
from panestria.sandbox.runner import DockerSandbox, SandboxLaunchUncertain, SandboxRejected

pytestmark = pytest.mark.usefixtures("docker_way")

PYTHON = "/usr/local/bin/python"
# Every file that is not a compiled one, with its hash.
SOURCES = f"""
import hashlib, json, os
found = {{}}
for folder, _, names in os.walk({LIBRARY!r}):
    for name in names:
        path = os.path.join(folder, name)
        if "/__pycache__/" not in path:
            found[os.path.relpath(path, {LIBRARY!r})] = hashlib.sha256(open(path, "rb").read()).hexdigest()
print(hashlib.sha256(json.dumps(found, sort_keys=True).encode()).hexdigest(), len(found))
"""


@pytest.fixture(scope="module")
def made(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Compiled here and now. The pinned hash shows that every computer gets the same files."""
    folder = tmp_path_factory.mktemp("worker-python") / "state" / "library"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(compiled, "library_directory", lambda: folder)
        patch.setattr(compiled, "_verified", {})
        assert prepare_compiled_library() == "compiled"
        yield folder
        compiled.remove_copy(folder)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    folder = tmp_path / "attempts" / "worker"
    folder.mkdir(parents=True)
    folder.chmod(0o777)  # The profile's user need not be the one who runs the test.
    return folder


def run(workspace: Path, code: str, *options: str) -> str:
    receipt = DockerSandbox(workspace.parent).run(workspace, (PYTHON, *options, "-c", code), SandboxProfile())
    assert (receipt.reason, receipt.exit_code) == ("completed", 0), receipt.output
    return receipt.output.decode().strip()


@pytest.mark.docker_boundary
def test_the_copy_holds_exactly_the_files_of_the_image(
    made: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    copied = run(workspace, SOURCES)
    monkeypatch.setattr("panestria.sandbox.runner.compiled_library", lambda _image: None)
    original = run(workspace, SOURCES)
    assert copied == original and int(original.split()[1]) > 1000


@pytest.mark.docker_boundary
@pytest.mark.parametrize("options", [(), ("-I",), ("-S", "-E")])
def test_python_reads_the_compiled_files(made: Path, workspace: Path, options: tuple[str, ...]) -> None:
    """Also with -I, which ignores the environment, and with the paths that programs expect."""
    code = (
        "import json, os, sys, unittest.mock as m\n"
        "print(json.dumps([m.__file__, m.__cached__, os.path.exists(m.__cached__), sys.pycache_prefix]))"
    )
    where = f"{LIBRARY}/unittest"
    cached = f"{where}/__pycache__/mock.cpython-312.pyc"
    assert json.loads(run(workspace, code, *options)) == [f"{where}/mock.py", cached, True, None]


@pytest.mark.docker_boundary
def test_a_worker_cannot_change_it_and_can_still_compile_its_own_files(made: Path, workspace: Path) -> None:
    code = f"""
import os, pathlib, py_compile
refused = 0
for change in (
    lambda: open("{LIBRARY}/abc.py", "a"),
    lambda: open("{LIBRARY}/planted.py", "w"),
    lambda: os.unlink("{LIBRARY}/__pycache__/abc.cpython-312.pyc"),
    lambda: os.chmod("{LIBRARY}", 0o777),
):
    try:
        change()
    except OSError:
        refused += 1
pathlib.Path("mine.py").write_text("x = 1")
print(refused, py_compile.compile("mine.py", doraise=True))
"""
    assert run(workspace, code) == "4 __pycache__/mine.cpython-312.pyc"
    assert compiled_library(DEFAULT_IMAGE) == made


@pytest.mark.docker_boundary
@pytest.mark.parametrize("change", [",readonly", None])
def test_a_container_with_another_mount_is_never_started(
    made: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch, change: str | None
) -> None:
    """If Docker made the copy writable, or left it out, the check of the settings has to notice."""

    class Other(DockerSandbox):
        def _docker(self, args, **options):
            if args[0] == "create":
                at = next(i for i, value in enumerate(args) if value.endswith(f"dst={LIBRARY},readonly"))
                args = [*args[: at - 1], *args[at + 1 :]] if change is None else [*args]
                if change is not None:
                    args[at] = args[at].removesuffix(change)
            assert args[0] != "start"
            return super()._docker(args, **options)

        def _execute(self, *_args, **_options):
            pytest.fail("the container was started")

    with pytest.raises((SandboxRejected, SandboxLaunchUncertain), match="effective_profile_mismatch"):
        Other(workspace.parent).run(workspace, (PYTHON, "-c", "pass"), SandboxProfile())


@pytest.mark.docker_boundary
def test_without_a_copy_that_can_be_trusted_the_image_is_used_as_it_is(
    made: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(compiled, "LIBRARY_SHA256", "f" * 64)
    monkeypatch.setattr(compiled, "_verified", {})
    code = "import os, json; print(os.path.exists(json.__cached__))"
    assert run(workspace, code) == "False"
