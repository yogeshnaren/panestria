"""The sign-in to an agent, with a stand-in for Codex. No Docker, no Codex, no account and no internet is used here."""

from __future__ import annotations

import json
import os
import sys
import threading
from collections.abc import Iterator
from contextlib import nullcontext
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from agent_container_support import CODE, FIXTURES, OFFER, OFFERED, PAGE, SIGNED_IN, done, soon, stand_in
from panestria.brokers.harness.agent_thread import AgentLaunch, ThreadProtocolError
from panestria.brokers.harness.codex_sign_in import CodexSignIn
from panestria.cli import agents
from panestria.cli.main import app
from panestria.contracts.threads import SignInPage
from panestria.execution import agent_sign_in
from panestria.execution.agent_launcher import AGENTS, AgentPin
from panestria.execution.agent_programs import AgentPrograms
from panestria.execution.agent_sign_in import AgentSignIn
from panestria.kernel.errors import KernelDenied
from panestria.sandbox import agent_container
from panestria.sandbox.profiles import SandboxRejected

HELLO = OFFERED[:3]


class Play:
    def __init__(self, folder: Path) -> None:
        self.folder, self.programs = folder, list[CodexSignIn]()

    def start(self, *steps: Any) -> CodexSignIn:
        (self.folder / "steps").write_text(json.dumps(steps))
        argv = (sys.executable, "-I", *(str(path) for path in (FIXTURES / "fake_codex.py", *self.files)))
        self.programs.append(CodexSignIn(AgentLaunch(argv, self.folder, {}, "0.163.0"), answer_seconds=10))
        return self.programs[-1]

    @property
    def files(self) -> tuple[Path, Path]:
        return self.folder / "steps", self.folder / "record"


@pytest.fixture
def play(tmp_path: Path) -> Iterator[Play]:
    play = Play(tmp_path)
    yield play
    for program in play.programs:
        program.close()


def wrong(code: str) -> Any:
    return pytest.raises(ThreadProtocolError, match=f"^{code}$")


# What is said to Codex.


def test_a_page_and_a_code_and_then_the_sign_in(play: Play) -> None:
    others = [done("another", success=False), done("one more", success=False)]
    program = play.start(*OFFERED, others[0], ["sleep", 0.1], SIGNED_IN[0], others[1], *SIGNED_IN[1:])
    assert program.begin() == SignInPage(page=PAGE, code=CODE)
    program.finish(10)
    said = [json.loads(line) for line in play.files[1].read_text().splitlines()]
    assert [(each["method"], each.get("params")) for each in said[2:]] == [
        ("account/login/start", {"type": "chatgptDeviceCode"}),
        ("account/read", {}),
    ]
    assert program.stop_reason == ""


@pytest.mark.parametrize(
    "offer",
    [
        {"verificationUrl": "https://auth.openai.com.example.com/codex/device"},
        {"verificationUrl": "http://auth.openai.com/codex/device"},
        {"verificationUrl": f"{PAGE}\n"},
        {"verificationUrl": f"{PAGE}?code=1"},
        {"verificationUrl": None},
    ],
)
def test_only_a_page_of_the_vendor_is_shown(play: Play, offer: Any) -> None:
    with wrong("sign_in_page_invalid"):
        play.start(*OFFERED[:-1], ["answer", OFFER | offer]).begin()


@pytest.mark.parametrize("code", ["", "A" * 21, "ABCD EFGH", "ABCD-EFGH\n", "\x1b[2J", "abcd", None, 1])
def test_only_a_short_code_is_shown(play: Play, code: Any) -> None:
    with wrong("sign_in_code_invalid"):
        play.start(*OFFERED[:-1], ["answer", OFFER | {"userCode": code}]).begin()


@pytest.mark.parametrize("first", [True, False])
def test_the_first_word_about_a_sign_in_counts(play: Play, first: bool) -> None:
    """Both are read before the answer with the page, which comes after them."""
    program = play.start(*OFFERED[:-1], done(success=first), done(success=not first), OFFERED[-1], *SIGNED_IN[1:])
    program.begin()
    with nullcontext() if first else wrong("sign_in_refused"):
        program.finish(10)


def test_no_code(play: Play) -> None:
    with wrong("sign_in_not_offered"):
        play.start(*OFFERED[:-1], ["refuse", "text of the vendor"]).begin()


def test_another_version_is_not_used(play: Play) -> None:
    with wrong("version_not_tested"):
        play.start(HELLO[0], ["answer", {"userAgent": "panestria/0.164.0 (Linux) x"}]).begin()


@pytest.mark.parametrize(
    ("steps", "code"),
    [
        ([done(success=False, error="text of the vendor")], "sign_in_refused"),
        ([done(success="yes")], "sign_in_refused"),
        ([["exit", 1]], "process_ended"),
        ([["say", {"id": 7, "method": "account/chatgptAuthTokens/refresh", "params": {}}]], "request_not_wanted"),
        ([done(), ["expect", "account/read"], ["answer", {"account": None}]], "object_expected"),
        ([done(), ["expect", "account/read"], ["answer", {"account": {"type": "apiKey"}}]], "sign_in_of_another_kind"),
        ([done(), ["expect", "account/read"], ["refuse", "text of the vendor"]], "object_expected"),
        ([done("another")], "sign_in_not_finished"),
    ],
)
def test_a_sign_in_that_is_not_completed(play: Play, steps: Any, code: str) -> None:
    program = play.start(*OFFERED, *steps)
    program.begin()
    with wrong(code):
        program.finish(0.5 if code == "sign_in_not_finished" else 10)


# What becomes of the file.


class Case:
    def __init__(self, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root, self.boxes, self.shown = folder / "home/agents", list[Any](), list[SignInPage]()
        self.ends, self.monkeypatch = True, monkeypatch
        monkeypatch.setattr(agent_container, "image_is_here", lambda: True)
        monkeypatch.setattr(agent_container, "remove", lambda _name: self.ends)
        monkeypatch.setattr(agent_container, "create", self.create)
        monkeypatch.setattr(agent_container, "client", lambda _identity: (self.argv, {}))
        self.pin = stand_in(sign_in="auth.json", signs_in=CodexSignIn)
        AgentPrograms(self.root / "programs").keep(self.pin.versions, FIXTURES)
        self.signs_in = AgentSignIn(self.root, agents={"codex": self.pin})
        self.folder = self.root / "sign-in/codex"
        self.steps_file = folder / "steps"
        self.argv = (sys.executable, "-I", str(FIXTURES / "fake_codex.py"), str(self.steps_file), "/dev/null")
        self.steps(["run", self.writes("new")], *SIGNED_IN)

    def writes(self, text: str) -> str:
        """As Codex does it: into the file that is there already."""
        return f"printf %s {text} > {self.folder}/new/auth.json"

    def steps(self, *steps: Any) -> None:
        self.steps_file.write_text(json.dumps([*OFFERED, *steps]))

    def create(self, box: Any) -> str:
        self.boxes.append((box, sorted(path.name for path in (self.folder / "new").iterdir())))
        return "made up"

    def sign_in(self, seconds: float = 10) -> None:
        self.signs_in.sign_in("codex", self.shown.append, seconds=seconds)

    def refused(self, code: str, seconds: float = 10) -> None:
        with pytest.raises(KernelDenied, match=f"^{code}$"):
            self.sign_in(seconds)

    def left(self) -> dict[str, str]:
        assert not list((self.root / "gates").iterdir())
        return {path.name: path.read_text() for path in self.folder.iterdir() if path.name != "lock"}


@pytest.fixture
def case(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Case:
    return Case(tmp_path_factory.mktemp("c"), monkeypatch)


def test_the_new_sign_in_takes_the_place_of_the_old_one(case: Case) -> None:
    case.sign_in()
    assert case.shown == [SignInPage(page=PAGE, code=CODE)] and case.left() == {"auth.json": "new"}
    assert (case.folder / "auth.json").stat().st_mode & 0o777 == 0o600
    case.steps(["run", case.writes("newer")], *SIGNED_IN)
    case.sign_in()
    assert case.left() == {"auth.json": "newer"}


def test_the_version_of_the_copy_is_expected(case: Case) -> None:
    files = case.pin.versions["0.163.0"]
    case.signs_in = AgentSignIn(case.root, agents={"codex": replace(case.pin, versions={"0.170.0": files})})
    case.refused("agent_sign_in_not_offered")  # The program says that it is 0.163.0.
    case.steps_file.write_text(case.steps_file.read_text().replace("0.163.0", "0.170.0"))
    case.sign_in()
    assert case.left() == {"auth.json": "new"}


def test_the_container_gets_an_empty_folder_and_a_new_file(case: Case) -> None:
    case.sign_in()
    ((box, there),) = case.boxes
    assert there == ["auth.json", "empty"]
    assert box.kept == {"auth.json": case.folder / "new/auth.json"} and box.project == case.folder / "new/empty"
    assert box.hosts == AGENTS["codex"].hosts and box.name.project_id == "sign-in"
    case.sign_in()
    assert case.boxes[1][0].name == box.name  # So that it finds what a killed one has left.
    other = case.root.parent / "other"  # Another installation on the same computer.
    AgentPrograms(other / "programs").keep(case.pin.versions, FIXTURES)
    case.monkeypatch.setattr(agent_container, "create", lambda box: case.boxes.append((box, [])) or "made up")
    with pytest.raises(KernelDenied):  # The stand-in writes into the first one.
        AgentSignIn(other, agents={"codex": case.pin}).sign_in("codex", case.shown.append)
    assert case.boxes[2][0].name != box.name


@pytest.mark.parametrize(
    ("steps", "code"),
    [
        ([done(success=False)], "agent_sign_in_failed"),
        ([["exit", 1]], "agent_sign_in_failed"),
        ([["sleep", 30]], "agent_sign_in_failed"),
        (SIGNED_IN, "agent_sign_in_failed"),  # It says that all is well, and the file is empty.
    ],
)
def test_without_a_sign_in_nothing_changes(case: Case, caplog: pytest.LogCaptureFixture, steps: Any, code: str) -> None:
    case.sign_in()
    if steps is not SIGNED_IN:
        steps = [["run", case.writes("half")], *steps]
    case.steps(*steps)
    caplog.clear()
    case.refused(code, seconds=1)
    assert case.left() == {"auth.json": "new"}
    lines = [json.loads(record.message) for record in caplog.records]
    assert [line["event"] for line in lines] == ["agent_sign_in_failed"]
    assert lines[0]["cause"] == "sign_in_not_written" if steps is SIGNED_IN else lines[0]["cause"]


@pytest.mark.parametrize(
    ("answer", "cause"),
    [
        (["refuse", "text of the vendor"], "sign_in_not_offered"),
        (["answer", OFFER | {"verificationUrl": "https://example.com/of-the-vendor"}], "sign_in_page_invalid"),
        (["exit", 1], "process_ended"),
    ],
)
def test_without_a_page_and_a_code_the_reason_is_another_one(
    case: Case, caplog: pytest.LogCaptureFixture, answer: Any, cause: str
) -> None:
    case.steps_file.write_text(json.dumps([*OFFERED[:-1], answer]))
    case.refused("agent_sign_in_not_offered")
    assert case.shown == [] and case.left() == {}
    assert json.loads(caplog.records[0].message)["cause"] == cause
    assert "of the vendor" not in caplog.text and "of-the-vendor" not in caplog.text


def test_the_new_file_is_on_the_disk_before_it_counts(case: Case) -> None:
    case.sign_in()
    done_so_far, real_sync, real_replace = list[str](), os.fsync, os.replace

    def sync(descriptor: int) -> None:
        done_so_far.append(Path(os.readlink(f"/proc/self/fd/{descriptor}")).name)
        real_sync(descriptor)

    def replace_file(old: Path, new: Path) -> None:
        done_so_far.append("replace")
        real_replace(old, new)

    case.monkeypatch.setattr(os, "fsync", sync)
    case.monkeypatch.setattr(os, "replace", replace_file)
    case.sign_in()
    assert done_so_far == ["auth.json", "replace", "codex"]


def test_the_owner_has_as_long_as_the_code_works() -> None:
    assert 15 * 60 < agent_sign_in.SECONDS <= 20 * 60


def test_a_container_that_may_still_be_there_gives_nothing(case: Case) -> None:
    case.ends = False
    case.refused("agent_docker_unavailable")
    assert case.boxes == []
    case.ends = True
    case.signs_in.sign_in("codex", lambda _offer: setattr(case, "ends", True))
    case.steps(["run", case.writes("newer")], *SIGNED_IN)
    with pytest.raises(KernelDenied, match="^agent_docker_unavailable$"):
        case.signs_in.sign_in("codex", lambda _offer: setattr(case, "ends", False))
    assert (case.folder / "auth.json").read_text() == "new"


def test_a_container_that_is_refused_leaves_nothing(case: Case) -> None:
    def create(_box: Any) -> str:
        raise SandboxRejected("agent_container_differs: Memory")

    case.monkeypatch.setattr(agent_container, "create", create)
    case.refused("agent_container_refused")
    assert case.left() == {}


def test_ctrl_c_changes_nothing(case: Case) -> None:
    def stop(_offer: SignInPage) -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        case.signs_in.sign_in("codex", stop)
    assert case.left() == {}


def test_only_one_at_a_time(case: Case) -> None:
    case.steps(["run", f"while [ ! -e {case.root}/go ]; do sleep 0.02; done; {case.writes('new')}"], *SIGNED_IN)
    first = threading.Thread(target=case.sign_in)
    first.start()
    soon(lambda: case.shown)
    case.refused("agent_sign_in_under_way")
    (case.root / "go").touch()
    first.join(20)
    assert case.left() == {"auth.json": "new"} and len(case.boxes) == 1


def test_what_a_killed_one_has_left_is_removed(case: Case) -> None:
    (case.folder / "new/empty").mkdir(parents=True, mode=0o700)
    for path in (case.folder.parent, case.folder):
        path.chmod(0o700)
    (case.folder / "new/auth.json").write_text("of the killed one, and longer")
    case.sign_in()
    assert case.left() == {"auth.json": "new"}
    assert (case.root / "gates").stat().st_mode & 0o777 == 0o700


def test_a_closed_folder_of_the_program_does_not_stop_the_next_one(case: Case) -> None:
    closed = f"{case.folder}/new/empty/closed"
    case.steps(["run", f"mkdir -p {closed}/x; chmod 0 {closed}; {case.writes('new')}"], *SIGNED_IN)
    for _ in range(2):
        case.sign_in()
        assert case.left() == {"auth.json": "new"}


@pytest.mark.parametrize("what", ["the program", "the image", "a private folder", "a place", "a way to sign in"])
def test_what_is_missing_is_named_before_anything_starts(
    case: Case, caplog: pytest.LogCaptureFixture, what: str
) -> None:
    if what == "the program":
        next((case.root / "programs").iterdir()).unlink()
        code = "agent_program_missing"
    elif what == "the image":
        case.monkeypatch.setattr(agent_container, "image_is_here", lambda: False)
        code = "agent_image_missing"
    elif what == "a private folder":
        case.folder.mkdir(parents=True)
        case.folder.chmod(0o755)
        code = "agent_state_not_private"
    elif what == "a place":  # A folder is where the sign-in has to go.
        AgentSignIn(case.root, agents={"codex": case.pin}).sign_in("codex", lambda _offer: None)
        (case.folder / "auth.json").unlink()
        (case.folder / "auth.json").mkdir()
        case.boxes.clear()
        code = "agent_state_not_private"
    else:
        case.signs_in = AgentSignIn(case.root, agents={"codex": replace(case.pin, signs_in=None)})
        code = "agent_not_supported"
    case.refused(code)
    assert case.boxes == [] and case.shown == []
    # That the folder cannot be used is not all in this case.
    assert [json.loads(line)["cause"] for line in caplog.messages] == ["sign_in_place_is_a_folder"] * (
        what == "a place"
    )


# The command.


@pytest.fixture
def command(case: Case, monkeypatch: pytest.MonkeyPatch) -> Case:
    monkeypatch.setenv("PANESTRIA_HOME", str(case.root.parent))
    pins: dict[Any, AgentPin] = {"codex": case.pin}
    monkeypatch.setattr(agents, "AgentSignIn", partial(AgentSignIn, agents=pins))
    return case


def test_the_command_gives_the_page_and_then_the_result(command: Case) -> None:
    ended = CliRunner().invoke(app, ["agents", "sign-in", "codex"])
    said = [json.loads(line) for line in ended.stdout.splitlines()]
    assert said == [{"page": PAGE, "code": CODE}, {"agent": "codex", "signed_in": True}]
    assert ended.exit_code == 0 and command.left() == {"auth.json": "new"}


def test_a_person_is_told_what_to_do(
    command: Case, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    agents.sign_in_command(agents.Agent.codex)
    said = capsys.readouterr().out
    assert f"1. Open this page and sign in:  {PAGE}\n" in said and f"{CODE}\n" in said and "Ctrl+C stops" in said
    assert said.endswith("You are signed in to Codex for Panestria. `panestria serve` can run it now.\n")


def test_the_command_says_one_line_about_an_error(command: Case, caplog: pytest.LogCaptureFixture) -> None:
    command.steps(done(success=False))
    ended = CliRunner().invoke(app, ["agents", "sign-in", "codex"])
    (line,) = map(json.loads, ended.stderr.splitlines())
    (kept,) = line.pop("log")
    assert ended.exit_code == 1 and line == {"code": "agent_sign_in_failed", "agent": "codex"}
    assert (kept["event"], kept["cause"]) == ("agent_sign_in_failed", "sign_in_refused") and not caplog.records
    command.steps_file.write_text(json.dumps([*OFFERED[:-1], ["refuse", "text of the vendor"]]))
    ended = CliRunner().invoke(app, ["agents", "sign-in", "codex"])
    assert ended.exit_code == 1 and json.loads(ended.stderr)["code"] == "agent_sign_in_not_offered"
    command.monkeypatch.setattr(agent_container, "image_is_here", lambda: False)  # It cannot even begin.
    ended = CliRunner().invoke(app, ["agents", "sign-in", "codex"])
    assert ended.exit_code == 2 and json.loads(ended.stderr)["code"] == "agent_image_missing"
    command.monkeypatch.setenv("PANESTRIA_HOME", "relative")
    ended = CliRunner().invoke(app, ["agents", "sign-in", "codex"])
    assert ended.exit_code == 2 and "panestria_home_must_be_absolute" in ended.stderr


def test_codex_can_be_signed_in_to() -> None:
    assert AGENTS["codex"].signs_in is CodexSignIn and AGENTS["codex"].sign_in == "auth.json"
