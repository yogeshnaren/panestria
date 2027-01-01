"""What is checked before the container of an agent is made. No Docker, no Codex and no sign-in is used here."""

from __future__ import annotations

import json
import os
import pwd
import re
import stat
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

import panestria
from agent_container_support import FIXTURES, Gates, sha256, stand_in
from panestria.brokers.harness.codex_threads import CODEX_VERSION
from panestria.execution import agent_copies, agent_launcher, agent_programs
from panestria.execution.agent_copies import ProjectCopies
from panestria.execution.agent_launcher import AGENTS, AgentPin, ContainerLauncher
from panestria.execution.agent_programs import AgentPrograms, by_number
from panestria.fsutil import private_dir
from panestria.kernel.errors import KernelDenied
from panestria.kernel.threads import ThreadRun
from panestria.sandbox import agent_container, agent_gate
from panestria.sandbox.agent_container import AgentLimits, RunName
from panestria.sandbox.egress import HOSTS
from panestria.sandbox.profiles import SandboxRejected


class Case:
    def __init__(self, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.folder, self.home, self.root = folder, folder / "home", folder / "home" / "data" / "agents"
        self.project = self.home / "work" / "project"
        self.project.mkdir(parents=True)
        self.given, self.created, self.image = self.project, list[Any](), True
        for name in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "CURSOR_CONFIG_DIR", "PANESTRIA_HOME", "XDG_DATA_HOME"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setattr(agent_launcher.pwd, "getpwuid", lambda _uid: SimpleNamespace(pw_dir=str(self.home)))
        monkeypatch.setattr(agent_container, "image_is_here", lambda: self.image)
        monkeypatch.setattr(agent_container, "remove", lambda _name: True)
        monkeypatch.setattr(agent_container, "create", self.create)
        self.gates = Gates(monkeypatch)
        self.launcher = self.with_pin(stand_in())
        self.programs = AgentPrograms(self.root / "programs")
        self.programs.keep(stand_in().versions, FIXTURES)

    def with_pin(self, pin: AgentPin, **kwargs: Any) -> ContainerLauncher:
        copies: Any = SimpleNamespace(
            folder_of=lambda _run: self.given, place=lambda _run: None, root=self.home / "data" / "agent-copies"
        )
        self.launcher = ContainerLauncher(self.root, "p", copies, agents={"codex": pin}, **kwargs)
        return self.launcher

    def create(self, box: Any) -> str:
        self.created.append(box)
        raise SandboxRejected("far enough")

    def launch(self, run: ThreadRun | None = None) -> str:
        """The code of the refusal. "agent_container_refused" means that everything before the container was right."""
        with pytest.raises(KernelDenied) as refused:
            self.launcher.launch(run or ThreadRun(str(uuid4()), 1, None, None), "codex")
        assert bool(self.created) == (refused.value.code == "agent_container_refused")
        assert not self.gates.open
        return refused.value.code

    @property
    def program(self) -> Path:
        return self.root / "programs" / sha256(FIXTURES / "fake_codex.py")


@pytest.fixture
def case(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Case:
    return Case(tmp_path_factory.mktemp("c"), monkeypatch)


def denied(code: str) -> Any:
    return pytest.raises(KernelDenied, match=f"^{code}$")


def test_what_is_pinned_for_codex() -> None:
    assert set(AGENTS) == {"codex"}
    pin = AGENTS["codex"]
    assert CODEX_VERSION in pin.versions and pin.hosts == HOSTS["codex"] and pin.sign_in == "auth.json"
    assert [*pin.versions] == sorted(pin.versions, key=by_number, reverse=True)
    for files in pin.versions.values():
        assert files.keys() == {"codex", "codex-code-mode-host"}
        assert all(re.fullmatch("[0-9a-f]{64}", sha256) for sha256 in files.values())
    assert len({sha256 for files in pin.versions.values() for sha256 in files.values()}) >= len(pin.versions)
    assert pin.versions["0.163.0"] == {
        "codex": "399ff69c431c066e40de318fba45c2b07f45a76b19939d247ee4828fc70c4215",
        "codex-code-mode-host": "8724d73ec190536233ab4628d24a071bfbcf27e5124f08fe35129f26fe48b916",
    }


def test_what_an_agent_gets_at_most(case: Case) -> None:
    case.launch()
    (box,) = case.created
    assert box.limits == AgentLimits(
        memory_bytes=4 * 1024**3, cpu_nanos=2 * 10**9, pids=512, tmp_bytes=256 * 1024**2, files=4096
    )


def test_every_run_of_a_thread_has_a_container_of_its_own() -> None:
    first, second = (
        agent_container.RunName("p", "00000000-0000-0000-0000-00000000000a", number, Path("/x")) for number in (1, 2)
    )
    assert len({first.container, second.container, first.gate, second.gate}) == 4 and first.labels != second.labels


# The folder that an agent works in.


def test_an_ordinary_project_is_taken(case: Case) -> None:
    assert case.launch() == "agent_container_refused"
    (box,) = case.created
    assert box.project == case.project


def test_no_folder_that_shows_more_than_a_project(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    moved, linked = case.folder / "moved", case.folder / "linked"
    data, codex, keys = case.home / ".local/share/panestria", case.home / ".codex", case.home / ".ssh" / "keys"
    for path in (moved, linked, data, codex, keys):
        path.mkdir(parents=True)
    (case.home / ".claude").symlink_to(linked)
    monkeypatch.setenv("CODEX_HOME", str(moved))
    case.launch()  # It makes the folder of the conversations.
    case.created.clear()
    below = [moved / "x", linked / "x", case.root / "threads" / "x", codex / "x"]
    for path in below:
        path.mkdir()
    package, prefix = Path(panestria.__file__).parent, Path(sys.prefix)
    above = [Path("/"), case.home, case.home.parent, case.root, case.root.parent, moved, linked, codex]
    of_panestria = [data, package, package.parent.parent, prefix, prefix / "lib"]
    for path in [*above, *below, keys.parent, keys, *of_panestria]:
        assert path.is_dir()
        case.given = path
        assert case.launch() == "agent_folder_refused", path


def test_no_folder_of_another_installation(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    other, private = case.folder / "other", case.folder / "private"
    monkeypatch.setenv("PANESTRIA_HOME", str(other))
    case.with_pin(stand_in(), private=[private])
    for path in (other, private):
        (path / "x").mkdir(parents=True)
        for given in (path, path / "x"):
            case.given = given
            assert case.launch() == "agent_folder_refused"


def test_the_home_of_the_account_counts_and_not_only_the_one_in_the_environment(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    elsewhere = case.folder / "elsewhere"
    monkeypatch.setenv("HOME", str(elsewhere))
    monkeypatch.setenv("PANESTRIA_HOME", str(case.folder / "installation"))
    case.given = case.home
    assert case.launch() == "agent_folder_refused"
    elsewhere.mkdir()
    for name in (".codex", ".claude", ".cursor"):  # So that nothing but the home itself is in the way.
        (elsewhere / name).symlink_to(case.folder / "signed-in")
    case.given = elsewhere
    assert case.launch() == "agent_folder_refused"


def test_no_link_no_file_and_nothing_that_is_not_there(case: Case) -> None:
    (case.home / "link").symlink_to(case.project)
    (case.home / "links").symlink_to(case.project.parent)
    (case.home / "file").touch()
    for given in (
        case.home / "link",
        case.home / "links" / "project",
        case.home / "file",
        case.home / "missing",
        case.home / "work" / ".." / "work" / "project",
        Path(os.path.relpath(case.project)),
        Path("work"),
    ):
        case.given = given
        assert case.launch() == "agent_folder_refused", given


def test_no_folder_with_a_comma(case: Case) -> None:
    """Docker would read an option after it."""
    case.launch()
    (box,) = case.created
    case.created.clear()
    case.given = case.home / "one, two" / "project"
    case.given.mkdir(parents=True)
    assert case.launch() == "agent_folder_refused"
    with pytest.raises(SandboxRejected, match="^agent_mount_has_a_comma$"):  # Such as a folder of Panestria.
        agent_container._arguments(replace(box, project=Path("/one, two")), [])


def test_no_folder_of_another_user(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    assert Path("/opt").stat().st_uid == 0
    case.given = Path("/opt")
    assert case.launch() == "agent_folder_refused"


@pytest.mark.parametrize("taken", ["/proc", "/sys", "/dev", "/run", "/usr", "/etc", "/panestria"])
def test_no_folder_whose_place_the_container_needs(case: Case, monkeypatch: pytest.MonkeyPatch, taken: str) -> None:
    """These belong to root on a usual computer. If not, the path alone is enough."""
    assert Path(taken) in agent_container.TAKEN
    case.given = Path(taken) / "x"
    monkeypatch.setattr(Path, "lstat", lambda _path: case.home.stat())
    with denied("agent_folder_refused"):
        case.launcher._project(ThreadRun(str(uuid4()), 1, None, None))


def test_in_the_hidden_folder_of_the_installation_only_the_copy_of_the_thread_itself(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = case.home / ".data"  # Short, because the path of a socket has little room.
    monkeypatch.setenv("PANESTRIA_HOME", str(data))
    settings, database = data / "local" / "local.json", data / "database.url"
    launcher = ContainerLauncher.of_this_installation("p", settings, database)
    monkeypatch.setattr(launcher, "_agents", {"codex": stand_in()})
    case.launcher, copies = launcher, data / "agent-copies"
    AgentPrograms(data / "agents" / "programs").keep(stand_in().versions, FIXTURES)
    run = ThreadRun(str(uuid4()), 1, None, None)
    own = copies / run.thread_id / "project"
    monkeypatch.setattr(launcher._copies, "folder_of", lambda _run: case.given)
    others = [own.parent, copies, data, data / "local", data / "agents" / "sign-in", own / "below"]
    others += [copies / str(uuid4()) / "project", case.home / ".ssh"]
    for path in (own, *others):
        path.mkdir(parents=True, exist_ok=True)
        case.given = path
        assert (case.launch(run) == "agent_container_refused") == (path == own), path
        case.created.clear()
    for inside in (own / "local.json", own / "agents"):  # Settings that lie in the copy itself.
        monkeypatch.setattr(launcher, "_private", (inside,))
        case.given = own
        assert case.launch(run) == "agent_folder_refused"


@pytest.mark.parametrize("place", ["da,ta", ".codex/data", "link"])
def test_an_installation_where_no_agent_can_work_says_so_before_a_thread_starts(
    case: Case, monkeypatch: pytest.MonkeyPatch, place: str
) -> None:
    data = case.home / place
    data.mkdir(parents=True, mode=0o700)
    if place == "link":  # The copies are moved to another disk, for example.
        (case.home / "elsewhere").mkdir(mode=0o700)
        (data / "agent-copies").symlink_to(case.home / "elsewhere")
    monkeypatch.setenv("PANESTRIA_HOME", str(data))
    launcher = ContainerLauncher.of_this_installation("p")
    monkeypatch.setattr(launcher, "_agents", {"codex": stand_in()})
    AgentPrograms(data / "agents" / "programs").keep(stand_in().versions, FIXTURES)
    with denied("agent_folder_refused"):
        launcher.version("codex")


def test_a_thread_works_in_a_copy_of_the_project_that_it_names(case: Case) -> None:
    who = ("-c", "user.name=owner", "-c", "user.email=owner@example.invalid")
    for args in (("init", "-q"), (*who, "commit", "-q", "--allow-empty", "-m", "One")):
        subprocess.run(["git", *args], cwd=case.project, check=True)
    copies = case.home / "copies"
    launcher = ContainerLauncher(case.root, "p", ProjectCopies(copies), agents={"codex": stand_in()})
    folder = launcher.project("~/work/project").folder
    assert folder == str(case.project)
    with denied("agent_project_not_usable"):
        launcher.project("~/work")
    run = ThreadRun(str(uuid4()), 1, None, folder)
    with denied("agent_container_refused"):  # This is as far as these tests go.
        launcher.launch(run, "codex")
    (box,) = case.created
    assert box.project == copies / run.thread_id / "project" and (box.project / ".git").is_dir()


# The program.


def test_the_version_is_known_when_everything_is_there(case: Case) -> None:
    assert case.launcher.version("codex") == "0.163.0"
    with denied("agent_not_supported"):
        case.launcher.version("cursor")
    case.image = False
    with denied("agent_image_missing"):
        case.launcher.version("codex")


def test_the_newest_version_that_there_is_a_copy_of_runs(case: Case) -> None:
    here, absent = {"fake_codex.py": sha256(FIXTURES / "fake_codex.py")}, {"fake_codex.py": "0" * 64}
    case.with_pin(stand_in(versions={"0.170.0": absent, "0.165.0": here, "0.163.0": here}))
    assert case.launcher.version("codex") == "0.165.0"
    launches = list[Any]()
    case.with_pin(stand_in(versions={"0.170.0": absent, "0.165.0": here, "0.163.0": here}, adapter=launches.append))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(agent_container, "create", lambda box: case.created.append(box) or "container")
        case.launcher.launch(ThreadRun(str(uuid4()), 1, None, None), "codex")
    assert launches[0].version == "0.165.0"
    assert case.created[0].programs == {"fake_codex.py": case.program}
    case.with_pin(stand_in(versions={"0.170.0": absent}))
    with denied("agent_program_missing"):
        case.launcher.version("codex")


def test_a_docker_that_does_not_answer(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    def silent(*_box: Any) -> Any:
        raise SandboxRejected("container_runtime_unavailable")

    monkeypatch.setattr(agent_container, "create", silent)
    assert case.launch() == "agent_docker_unavailable"
    monkeypatch.setattr(agent_container, "image_is_here", silent)
    with denied("agent_docker_unavailable"):
        case.launcher.version("codex")


def test_the_program_is_read_once_and_again_after_a_change(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    read, real = [], agent_programs._sha256
    monkeypatch.setattr(agent_programs, "_sha256", lambda path: read.append(path) or real(path))
    for _ in range(3):
        case.launcher.version("codex")
    assert read == [case.program]
    time.sleep(0.05)  # The clock of the file system is not finer than some milliseconds.
    good, info = case.program.read_bytes(), case.program.stat()
    case.program.chmod(0o700)
    case.program.write_bytes(good[:-1] + b"#")  # As long as before, and with the old time.
    os.utime(case.program, ns=(info.st_atime_ns, info.st_mtime_ns))
    case.program.chmod(0o500)
    for _ in range(2):
        assert case.launch() == "agent_program_missing"
    case.program.chmod(0o700)
    case.program.write_bytes(good)
    case.program.chmod(0o500)
    assert case.launcher.version("codex") == "0.163.0"


@pytest.mark.parametrize("by", ["nothing", "a link", "a folder"])
def test_a_program_that_is_not_there(case: Case, by: str) -> None:
    other = case.folder / "other"
    case.program.rename(other)
    if by == "a link":
        case.program.symlink_to(other)
    elif by == "a folder":
        case.program.mkdir()
    assert case.launch() == "agent_program_missing"


# What lasts of the state of the vendor's program.


def signed_in(case: Case) -> Path:
    case.with_pin(stand_in(sign_in="auth.json"))
    file = private_dir(case.root / "sign-in" / "codex") / "auth.json"
    file.write_text("made up")
    file.chmod(0o600)
    return file


def test_every_thread_has_its_own_conversation_and_all_have_the_same_sign_in(case: Case) -> None:
    sign_in = signed_in(case)
    one, two = str(uuid4()), str(uuid4())
    for run in (ThreadRun(one, 1, None, None), ThreadRun(one.upper(), 2, None, None), ThreadRun(two, 1, None, None)):
        assert case.launch(run) == "agent_container_refused"
    first, again, other = (box.kept for box in case.created)
    assert first == again == {"sessions": case.root / "threads" / one, "auth.json": sign_in}
    assert other == {"sessions": case.root / "threads" / two, "auth.json": sign_in}
    assert first["sessions"].stat().st_mode & 0o777 == 0o700 and not list(first["sessions"].iterdir())


def test_without_a_sign_in_no_container_is_made(case: Case) -> None:
    file = signed_in(case)
    assert case.launcher.version("codex") == "0.163.0"
    file.unlink()
    assert case.launch() == "agent_sign_in_missing"
    with denied("agent_sign_in_missing"):  # The page asks this before anybody writes.
        case.launcher.version("codex")


def test_a_sign_in_that_ends_while_the_copy_is_made(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    file = signed_in(case)

    def folder_of(_run: ThreadRun) -> Path:
        file.unlink()
        return case.project

    monkeypatch.setattr(case.launcher._copies, "folder_of", folder_of)
    assert case.launch() == "agent_sign_in_missing"


@pytest.mark.parametrize("damage", ["empty", "large", "open", "a link", "a folder", "a pipe", "a second name"])
def test_a_damaged_sign_in_is_not_used(case: Case, damage: str) -> None:
    file, other = signed_in(case), case.folder / "other"
    if damage in ("empty", "large"):
        os.truncate(file, 0 if damage == "empty" else 64 * 1024 + 1)
    elif damage == "open":
        file.chmod(0o640)
    elif damage == "a second name":
        other.hardlink_to(file)
    else:
        file.rename(other)
        {"a link": lambda: file.symlink_to(other), "a folder": file.mkdir, "a pipe": lambda: os.mkfifo(file, 0o600)}[
            damage
        ]()
    assert case.launch() == "agent_sign_in_damaged"


def test_only_a_plain_file_is_a_sign_in(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    """On some file systems, a folder has one name and a size, and only its kind gives it away."""
    file = signed_in(case)
    values = list(file.lstat())
    for kind, taken in ((stat.S_IFREG, True), (stat.S_IFDIR, False)):
        values[0] = kind | 0o600
        with monkeypatch.context() as other:
            other.setattr(Path, "lstat", lambda _path: os.stat_result(values))
            if taken:
                agent_launcher.check_sign_in(file)
            else:
                with denied("agent_sign_in_damaged"):
                    agent_launcher.check_sign_in(file)


def test_the_sign_in_of_another_user_is_not_used(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    file = signed_in(case)
    agent_launcher.check_sign_in(file)
    monkeypatch.setattr(agent_launcher.os, "getuid", lambda: file.stat().st_uid + 1)
    with denied("agent_sign_in_damaged"):
        agent_launcher.check_sign_in(file)


def test_the_sign_in_is_never_read(case: Case) -> None:
    file = signed_in(case)
    opened, watched = list[str](), True

    def hook(event: str, args: tuple[Any, ...]) -> None:  # Python cannot remove it again.
        if watched and event == "open":
            opened.append(str(args[0]))

    sys.addaudithook(hook)
    try:
        assert case.launch() == "agent_container_refused"
    finally:
        watched = False
    assert opened and str(file) not in opened


@pytest.mark.parametrize("which", ["threads/ID", "sign-in/codex"])
def test_a_folder_that_others_can_read_is_not_used(case: Case, which: str) -> None:
    signed_in(case)
    run = ThreadRun(str(uuid4()), 1, None, None)
    folder = private_dir(case.root / which.replace("ID", run.thread_id))
    folder.chmod(0o755)
    assert case.launch(run) == "agent_state_not_private"


@pytest.mark.parametrize("by", ["a link", "a file"])
def test_a_folder_that_is_none_is_not_used(case: Case, by: str) -> None:
    threads = private_dir(case.root) / "threads"
    if by == "a link":
        threads.symlink_to(private_dir(case.folder / "elsewhere"))
    else:
        threads.touch()
    assert case.launch() == "agent_state_not_private"


@pytest.mark.parametrize(
    ("cause", "code", "event"),
    [
        ("agent_network_differs: Gateway", "agent_gate_unavailable", "agent_gate_failed"),
        ("container_runtime_unavailable", "agent_docker_unavailable", "agent_container_refused"),
    ],
)
def test_a_gate_that_does_not_open(
    case: Case, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, cause: str, code: str, event: str
) -> None:
    def failing(*_args: Any) -> Any:
        raise SandboxRejected(cause)

    monkeypatch.setattr(agent_gate, "open_gate", failing)
    run = ThreadRun(str(uuid4()), 2, None, None)
    assert case.launch(run) == code and not case.created
    (line,) = map(json.loads, caplog.messages)
    assert (line["event"], line["run"], line["cause"]) == (event, f"{run.thread_id}.2", cause)


@pytest.mark.parametrize(("version", "enough"), [("1.44", False), ("1.47", False), ("1.48", True), ("1.100", True)])
def test_a_docker_that_cannot_shut_an_agent_in_is_named_before_a_thread_starts(
    case: Case, monkeypatch: pytest.MonkeyPatch, version: str, enough: bool
) -> None:
    monkeypatch.undo()
    monkeypatch.setattr(agent_container, "docker", lambda *_args, **_options: version + "\n")
    monkeypatch.setattr(agent_container, "image_is_here", lambda: True)
    with nullcontext() if enough else denied("agent_docker_too_old"):
        assert case.launcher.version("codex") == "0.163.0"


def test_the_log_says_why_a_container_was_refused(case: Case, caplog: pytest.LogCaptureFixture) -> None:
    run = ThreadRun(str(uuid4()), 3, None, None)
    case.launch(run)
    (line,) = map(json.loads, caplog.messages)
    assert (line["event"], line["run"]) == ("agent_container_refused", f"{run.thread_id}.3")
    assert line["cause"] == "far enough" and line["at"]


def test_the_program_does_not_run_as_root(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("getuid", "getgid"):
        with monkeypatch.context() as as_root:
            as_root.setattr(agent_container.os, name, lambda: 0)
            with pytest.raises(SandboxRejected, match="^root_user_denied$"):
                agent_container._user()


def test_what_is_mounted_is_never_reached_through_a_link(tmp_path: Path) -> None:
    """The launcher has looked at the project already. This is the last look, and it counts for every mount."""
    (tmp_path / "real" / "x").mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "real")
    info = (tmp_path / "real" / "x").stat()
    assert agent_container._identity(tmp_path / "real" / "x") == (info.st_dev, info.st_ino)
    for path in (tmp_path / "link", tmp_path / "link" / "x"):
        with pytest.raises(SandboxRejected, match="^agent_mount_"):
            agent_container._identity(path)


def test_a_container_that_docker_still_lists_is_not_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    name, asked = agent_container.RunName("p", str(uuid4()), 1, Path("/x")), list[str]()
    listed = ["1234", "1234", "1234", ""]
    state = {"Status": "running", "ExitCode": 0}
    actual = {"Name": "/" + name.container, "Config": {"Labels": name.labels}, "State": state}

    def docker(what: str, *_args: str, **_options: Any) -> str:
        if what == "network":
            return ""
        asked.append(what)
        return listed.pop(0) if what == "ps" else json.dumps([actual])

    monkeypatch.setattr(agent_container, "docker", docker)
    assert not agent_container.remove(name)
    assert agent_container.remove(name)
    assert asked == ["ps", "inspect", "rm", "ps"] * 2


@pytest.mark.parametrize(
    ("status", "code", "said"),
    [
        ("running", 0, ""),
        ("exited", 0, ""),
        ("exited", 143, ""),  # Panestria told it to end.
        ("removing", 137, ""),  # Docker did that for whoever removes it.
        ("exited", 137, "exit code 137"),
        ("exited", 90, "exit code 90 (a mount was replaced after the check)"),
        ("exited", 91, "exit code 91 (its gate did not answer)"),
        ("exited", 92, "exit code 92 (its network leads to more than its gate)"),
        ("created", 0, "it was never started"),
    ],
)
def test_the_log_says_how_a_container_ended(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, status: str, code: int, said: str
) -> None:
    name, listed = agent_container.RunName("p", str(uuid4()), 1, Path("/x")), [["1234"], []]
    state = {"Status": status, "ExitCode": code}
    actual = {"Name": "/" + name.container, "Config": {"Labels": name.labels}, "State": state}
    monkeypatch.setattr(agent_container, "docker", lambda *_args, **_options: json.dumps([actual]))
    monkeypatch.setattr(agent_container, "_listed", lambda _wanted: listed.pop(0))
    monkeypatch.setattr(agent_container, "_networks", lambda _wanted: [])
    assert agent_container.remove(name)
    line = {"event": "agent_container_ended", "run": name.run, "cause": said}
    assert [json.loads(message) for message in caplog.messages] == ([line] if said else [])


def test_the_log_says_it_once_although_the_removal_takes_two_tries(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    name, works = agent_container.RunName("p", str(uuid4()), 1, Path("/x")), [False, True]
    state = {"Status": "exited", "ExitCode": 90}
    actual = {"Name": "/" + name.container, "Config": {"Labels": name.labels}, "State": state}

    def docker(what: str, *_args: str, **_options: Any) -> str:
        if what in ("ps", "network"):
            return "1234" if works and what == "ps" else ""
        if what == "rm" and not works.pop(0):
            raise SandboxRejected("docker_failed")
        return json.dumps([actual])

    monkeypatch.setattr(agent_container, "docker", docker)
    assert not agent_container.remove(name) and agent_container.remove(name)
    assert len(caplog.messages) == 1


@pytest.mark.parametrize(("found", "least", "most"), [(object(), 1.0, 1.0), (None, 0.1, 0.75)])
def test_a_slow_docker_that_answers_has_the_whole_time(
    monkeypatch: pytest.MonkeyPatch, found: object, least: float, most: float
) -> None:
    seen = list[float]()

    def slowly(_seconds: float) -> object:
        time.sleep(0.3)
        return found

    def ask(_docker: object, _args: list[str], *, timeout: float) -> Any:
        seen.append(timeout)
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(agent_container, "docker_socket", slowly)
    monkeypatch.setattr(agent_container, "ask_docker", ask)
    agent_container.docker("ps", timeout=1.0)
    assert least <= seen[0] <= most


def things(monkeypatch: pytest.MonkeyPatch, *kinds: str, **labels: str) -> tuple[RunName, dict[str, dict[str, Any]]]:
    """Of these kinds there is one in Docker for the run. Each can have other labels."""
    name = RunName("p", str(uuid4()), 1, Path("/x"))
    names = {"agent": "/" + name.container, "gate": "/" + name.gate, "network": name.gate}
    there = {
        kind: {
            "Name": names[kind],
            "Labels": name.labels | labels,
            "Config": {"Labels": name.labels | labels},
            "State": {"Status": "running", "ExitCode": 0},
        }
        for kind in kinds
    }

    def docker(*args: str, **_options: Any) -> str:
        if args[0] == "ps":
            return " ".join(each for each in there if each != "network")
        if args[:2] == ("network", "ls"):
            return " ".join(each for each in there if each == "network")
        if "rm" in args:
            if args[0] == "network" and len(there) > 1:
                raise SandboxRejected("container_operation_failed")  # Docker keeps it while a container is in it.
            del there[args[-1]]
            return ""
        return json.dumps([there[args[-1]]])

    monkeypatch.setattr(agent_container, "docker", docker)
    return name, there


@pytest.mark.parametrize("kinds", [("agent", "gate", "network"), ("gate", "network"), ("network",), ()])
def test_all_that_belongs_to_a_run_is_removed(monkeypatch: pytest.MonkeyPatch, kinds: tuple[str, ...]) -> None:
    name, there = things(monkeypatch, *kinds)
    found = agent_container.using(name.root)
    assert all(each.run == name for each in found)
    assert [(each.kind, each.name) for each in found] == [
        ("network" if kind == "network" else "container", there[kind]["Name"].removeprefix("/")) for kind in kinds
    ]
    assert agent_container.remove(name) and not there


@pytest.mark.parametrize("kind", ["agent", "network"])
def test_what_is_there_and_cannot_be_looked_at_is_an_error(monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    name, _ = things(monkeypatch, kind)
    real = agent_container.docker

    def docker(*args: str, **options: Any) -> str:
        if "inspect" in args:
            raise SandboxRejected("container_operation_failed")
        return real(*args, **options)

    monkeypatch.setattr(agent_container, "docker", docker)
    with pytest.raises(SandboxRejected, match="^container_operation_failed$"):
        agent_container.using(name.root)


@pytest.mark.parametrize("kind", ["agent", "gate", "network"])
@pytest.mark.parametrize("label", ["panestria.project", "panestria.root"])
def test_what_belongs_to_somebody_else_stays(monkeypatch: pytest.MonkeyPatch, kind: str, label: str) -> None:
    name, there = things(monkeypatch, kind, **{label: "another"})
    assert not agent_container.remove(name) and there
    name, there = things(monkeypatch, kind)
    there[kind]["Name"] = "another"
    assert not agent_container.remove(name) and there


def test_a_run_is_gone_only_when_docker_has_nothing_of_it(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    run = ThreadRun(str(uuid4()), 1, None, None)
    case.launcher._open_gate(case.launcher._name(run), stand_in())
    monkeypatch.setattr(agent_container, "remove", lambda _name: False)
    assert not case.launcher.gone(run) and case.gates.open
    monkeypatch.setattr(agent_container, "remove", lambda _name: True)
    with ThreadPoolExecutor() as pool:
        assert all(pool.map(lambda _: case.launcher.gone(run), range(4)))  # Several can ask at once.
    assert not case.gates.open


def test_the_docker_program_finds_the_same_docker_and_gets_no_secrets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    program = tmp_path / "docker"
    program.write_text("")
    program.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("HOME", "/home/x")
    chosen = {name: "x" for name in ("DOCKER_HOST", "DOCKER_CONFIG", "DOCKER_CONTEXT", "DOCKER_TLS")}
    chosen |= {name: "x" for name in ("DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH", "XDG_RUNTIME_DIR")}
    for name in chosen:
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("PANESTRIA_SECRET", "of the owner")
    argv, env = agent_container.client("1234")
    assert argv == (str(program), "start", "--attach", "--interactive", "1234")
    assert env == chosen | {"PATH": str(tmp_path), "HOME": "/home/x"}
    monkeypatch.setenv("PATH", ".")  # That would be a program of the project.
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SandboxRejected, match="^container_runtime_unavailable$"):
        agent_container.client("1234")


def test_the_home_of_this_test_is_not_the_real_one(case: Case) -> None:
    assert Path.home() == case.home and pwd.getpwuid(os.getuid()).pw_dir == str(case.home)


def test_the_changes_of_a_thread_become_a_branch_in_its_project(case: Case) -> None:
    launcher = ContainerLauncher(case.root, "p", ProjectCopies(case.home / "copies"), agents={"codex": stand_in()})
    thread = str(uuid4())
    (case.project / "old.txt").write_text("old\n")
    who = ("-c", "user.name=Owner", "-c", "user.email=owner@example.invalid")
    for step in (("init", "-q"), ("add", "-A"), (*who, "commit", "-q", "-m", "first")):
        subprocess.run(("git", *step), cwd=case.project, check=True)
    with denied("agent_copy_missing"):
        launcher.changes(thread, str(case.project))
    copy = ProjectCopies(case.home / "copies").folder_of(ThreadRun(thread, 1, None, str(case.project)))
    (copy / "new.txt").write_text("new\n")
    found = launcher.changes(thread, str(case.project))
    assert (found.thread_id, [(file.path, file.kind) for file in found.files]) == (thread, [("new.txt", "ADDED")])
    with denied("agent_changes_moved"):
        launcher.take_changes(thread, str(case.project), "0" * 40, "x")
    taken = launcher.take_changes(thread, str(case.project), found.tree, "Add a file\n")
    log = subprocess.run(
        ("git", "log", "-1", "--format=%H %s", taken.branch), cwd=case.project, capture_output=True, text=True
    )
    assert log.stdout == f"{taken.commit} Add a file\n" and not (case.project / "new.txt").exists()
    assert launcher.changes(thread, str(case.project)).branch == taken.branch


def test_the_files_of_a_thread_are_its_copy_and_its_conversation(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    launcher = ContainerLauncher(case.root, "p", ProjectCopies(case.home / "copies"), agents={"codex": stand_in()})
    one, other = str(uuid4()), str(uuid4())
    talk = case.root / "threads"
    for thread in (one, other):
        (talk / thread).mkdir(parents=True)
        assert launcher.files(thread) is None  # A start that failed left an empty folder.
        (talk / thread / "session").write_text("made up")
        assert launcher.files(thread.upper()) == "PART"
        (case.home / "copies" / thread / "project").mkdir(parents=True)
        assert launcher.files(thread) == "HERE"
    (sign_in := case.root / "sign-in/codex").mkdir(parents=True, exist_ok=True)

    def broken(path: Path) -> None:
        raise PermissionError(13, "closed")

    copies = case.home / "copies"
    copies.chmod(0)  # Who cannot look must not say that it is deleted.
    with denied("agent_files_not_deleted"):
        launcher.delete_files(one)
    assert launcher.files(one) == "HERE"
    copies.chmod(0o700)
    for module, left in ((agent_copies, "PART"), (agent_launcher, "PART")):
        with monkeypatch.context() as patch, denied("agent_files_not_deleted"):
            patch.setattr(module, "delete_whole", broken)
            launcher.delete_files(one)
        assert launcher.files(one) == left and (talk / one / "session").exists()
    (talk / one).chmod(0)
    assert launcher.files(one) == "HERE"  # Nobody knows.
    launcher.delete_files(one.upper())
    assert launcher.files(one) is None and not (talk / one).exists()
    assert (talk / other / "session").exists() and (case.home / "copies" / other / "project").exists()
    assert sign_in.exists()
