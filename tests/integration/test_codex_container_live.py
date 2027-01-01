"""The real Codex in the container of Panestria, with a scripted stand-in for its model: no account and no real model.

The stand-in is a TLS server on this computer with the name chatgpt.com, so the relay and the gate are used as well.
Nothing leaves this computer. Only the program itself is copied from the owner's Codex.
"""

from __future__ import annotations

import base64
import http.server
import json
import shutil
import stat
import subprocess
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from test_codex_threads_live import call, turn

from agent_container_support import HOST, Stand, certificates, lead_to, sha256
from fixtures.scripted_model import Model
from panestria.brokers.harness.codex_sign_in import CodexSignIn
from panestria.brokers.harness.codex_threads import AgentLaunch
from panestria.contracts.threads import SignInPage
from panestria.execution.agent_launcher import AGENTS
from panestria.execution.agent_sign_in import AgentSignIn
from panestria.kernel.errors import KernelDenied
from panestria.kernel.threads import ThreadRun
from panestria.sandbox.agent_container import LIMITS, PROGRAMS, STATE

pytestmark = pytest.mark.live
SIGN_IN_HOST = "auth.openai.com"
TOOLS = {"exec_command", "write_stdin", "request_user_input"}
DONE = [{"type": "message", "role": "assistant", "id": "m", "content": [{"type": "output_text", "text": "done"}]}]


def made_up_sign_in(number: int, seconds: int = 3600) -> dict[str, str]:
    """What the vendor's server would send. No server but the one of this test takes it."""

    def text(value: Any) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    account = {"chatgpt_plan_type": "plus", "chatgpt_user_id": "made-up", "chatgpt_account_id": "made-up"}
    now = int(time.time())
    says = {"email": "made-up@example.com", "https://api.openai.com/auth": account, "iat": now, "exp": now + seconds}
    token = f"{text({'alg': 'none', 'typ': 'JWT'})}.{text(says | {'number': number})}.{text('made up')}"
    return {"id_token": token, "access_token": token, "refresh_token": f"refresh-{number}"}


class Vendor(Model):
    """The model and the sign-in server. A refresh token counts once: Codex has a message for one that was used."""

    refuses = False
    given, needed = 1, 1  # The number of the last sign-in, and the lowest one that the model still takes.
    refreshed: list[str] = []
    paths: set[str] = set()  # What it was asked for.
    together = threading.Barrier(1)  # How many refreshes have to be there before one is answered.
    lock = threading.Lock()
    code = 200  # How it answers when Codex asks for a code to sign in with.
    typed = 0  # As long as it is 0, the owner has not typed the code. Then it is the answer.

    def do_GET(self) -> None:
        self.paths.add(self.path)
        if self.path == "/backend-api/wham/accounts/check":
            assert self.headers["chatgpt-account-id"] == "made-up"
            account = {"id": "made-up", "plan_type": "plus", "workspace_backend_origin": f"https://{HOST}"}
            account |= {"account_routing_override": "NO_CONSTRAINT", "structure": "personal"}
            return self._send(200, json.dumps({"accounts": [account], "account_ordering": ["made-up"]}).encode())
        super().do_GET()

    def do_POST(self) -> None:
        self.paths.add(self.path)
        if self.path == "/oauth/token" and self.headers["content-type"] == "application/json":
            return self._refresh()
        if self.path == "/oauth/token" or self.path.startswith("/api/accounts/deviceauth/"):
            return self._sign_in()
        _, _, token = self.headers.get("authorization", "").partition(" ")
        if self.path.endswith("/responses") and token:
            says = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "=="))
            if says["number"] < self.needed:
                return self._send(401, b'{"error": {"message": "Sign in again", "code": "token_expired"}}')
        elif self.refuses:
            return self._send(401, b'{"error": {"message": "Sign in again", "code": "invalid_api_key"}}')
        super().do_POST()

    def _sign_in(self) -> None:
        asked = self.rfile.read(int(self.headers["content-length"])).decode()
        assert self.headers["host"] == SIGN_IN_HOST
        if self.path.endswith("/usercode"):
            offer = {"device_auth_id": "made-up", "user_code": "ABCD-EFGH", "interval": "1"}
            return self._send(self.code, json.dumps(offer).encode())
        if self.path.endswith("/token") and "deviceauth" in self.path:
            assert json.loads(asked) == {"device_auth_id": "made-up", "user_code": "ABCD-EFGH"}
            granted = {"authorization_code": "granted", "code_challenge": "made-up", "code_verifier": "made-up"}
            return self._send(self.typed or 403, json.dumps(granted).encode())
        assert "code=granted" in asked
        self._send(200, json.dumps(made_up_sign_in(self.given)).encode())

    def _refresh(self) -> None:
        asked = json.loads(self.rfile.read(int(self.headers["content-length"])))["refresh_token"]
        assert self.headers["host"] == SIGN_IN_HOST
        self.together.wait(20)
        with self.lock:
            self.refreshed.append(asked)
            if asked != f"refresh-{self.given}":
                return self._send(401, b'{"error": {"message": "Used already", "code": "refresh_token_reused"}}')
            type(self).given += 1
            self._send(200, json.dumps(made_up_sign_in(self.given)).encode())


class Case:
    def __init__(self, folder: Path, codex: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        context, authority = certificates(folder, HOST, SIGN_IN_HOST)
        installed = folder / "installed"
        installed.mkdir()
        for name in AGENTS["codex"].files:
            (installed / name).symlink_to(codex.parent / name)
        (installed / "ca.pem").write_bytes(authority)
        pin = AGENTS["codex"]
        self.pin = replace(
            pin,
            files={**pin.files, "ca.pem": sha256(installed / "ca.pem")},
            env={**pin.env, "SSL_CERT_FILE": f"{PROGRAMS}/ca.pem"},
        )
        self.stand, self.threads = Stand(folder, self.pin, installed, LIMITS), list[Any]()
        subprocess.run(["git", "init", "-q", self.stand.project], check=True)
        self.setting()
        self.model = type("Scripted", (Vendor,), {"record": str(folder / "asked"), "refreshed": [], "paths": set()})
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self.model)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.asked = lead_to(self.server.server_address[:2], monkeypatch)  # type: ignore[arg-type]

    def setting(self, *more: str, signed_in: bool = False) -> None:
        """The start of Codex as in the product, only with another model, and without a sign-in if none is made up."""
        provider = {"name": "scripted", "base_url": f"https://{HOST}/backend-api/codex", "wire_api": "responses"}
        provider |= {"request_max_retries": 0, "stream_max_retries": 0, "requires_openai_auth": signed_in}
        options = [f"model_providers.scripted.{name} = {json.dumps(value)}" for name, value in provider.items()]
        options += ['model_provider = "scripted"', *(more or ['model = "scripted"'])]
        *start, last = self.pin.argv
        argv = (*start, *(word for option in options for word in ("-c", option)), last)
        self.stand.pin = replace(self.pin, argv=argv, sign_in=self.pin.sign_in if signed_in else "")
        self.stand.launcher = self.stand.another()

    def signed_in(self, seconds: int = 3600) -> None:
        tokens = {**made_up_sign_in(1, seconds), "account_id": "made-up"}
        said = {"auth_mode": "chatgpt", "OPENAI_API_KEY": None, "tokens": tokens}
        said["last_refresh"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.stand.sign_in.write_text(json.dumps(said))
        self.stand.sign_in.chmod(0o600)
        self.setting(signed_in=True)

    def thread(self, *steps: Any, run: ThreadRun | None = None) -> Any:
        self.model.steps, Model.asked = steps, 0
        self.run = run or ThreadRun(str(uuid4()), 1, None, None)
        self.threads.append(self.stand.launcher.launch(self.run, "codex"))
        return self.threads[-1]

    def told(self) -> dict[str, Any]:
        """The last thing that the model was told."""
        return dict(json.loads(Path(self.model.record).read_text().splitlines()[-1]))


@pytest.fixture
def case(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Iterator[Case]:
    found = shutil.which("codex")
    if found is None or sha256(Path(found).resolve()) != AGENTS["codex"].files["codex"]:
        pytest.skip("the pinned codex is needed")
    case = Case(tmp_path_factory.mktemp("c"), Path(found).resolve(), monkeypatch)
    try:
        yield case
        for thread in case.threads:
            thread.close()
        assert case.stand.nothing_is_left()
    finally:
        case.server.shutdown()
        case.server.server_close()
        case.stand.clean()


def result(thread: Any) -> str:
    """How the running turn ends."""
    while (event := thread.next_event(60)) is not None and event.kind != "TURN_ENDED":
        pass
    assert event is not None, thread.stop_reason
    return str(event.result)


def test_an_allowed_command_writes_in_the_project_and_nowhere_else(case: Case) -> None:
    outside = case.stand.project.parent / "outside"
    outside.mkdir()
    shell = f"echo ran >> count.txt; id -u; echo x > {outside}/file; echo x > /etc/x; ls {Path.home()}"
    thread = case.thread(call("exec_command", cmd=shell))
    name = thread.open()
    assert not (case.stand.project / "count.txt").exists()
    (asked,) = turn(thread, allow=True)
    assert asked.kind == "COMMAND" and "count.txt" in asked.command and asked.folder == str(case.stand.project)
    assert (case.stand.project / "count.txt").read_text() == "ran\n" and not list(outside.iterdir())
    (output,) = [item["output"] for item in case.told()["input"] if item["type"] == "function_call_output"]
    assert output.count("No such file or directory") == 2 and output.count("Read-only file system") == 1
    assert set(case.asked) == {f"{HOST}:443"}  # The model, and nothing by itself.

    case.stand.processes(case.run)
    thread.close()
    assert case.stand.nothing_is_left()
    again = case.thread(
        run=ThreadRun(case.run.thread_id, 2, name, None)
    )  # The conversation is in a folder of Panestria.
    assert again.resume(name) == name


def test_a_refused_command_does_not_run(case: Case) -> None:
    thread = case.thread(call("exec_command", cmd="touch made.txt"))
    thread.open()
    assert len(turn(thread, allow=False)) == 1
    assert not (case.stand.project / "made.txt").exists()


def test_allowed_files_are_written(case: Case) -> None:
    patch = "apply_patch <<'EOF'\n*** Begin Patch\n*** Add File: new.txt\n+hello\n*** End Patch\nEOF"
    thread = case.thread(call("exec_command", cmd=patch))
    thread.open()
    (asked,) = turn(thread, allow=True)
    assert asked.kind == "FILES" and [file.path for file in asked.files] == [str(case.stand.project / "new.txt")]
    assert (case.stand.project / "new.txt").read_text() == "hello\n"


def test_a_sign_in_that_does_not_count_any_more_is_said(case: Case) -> None:
    case.model.refuses = True
    thread = case.thread()
    thread.open()
    thread.send("Go")
    assert result(thread) == "SIGN_IN_NEEDED"


def script(text: str) -> list[dict[str, Any]]:
    """The one tool of the newer models. It runs JavaScript in `codex-code-mode-host`, and that calls the others."""
    return [{"type": "custom_tool_call", "namespace": "functions", "name": "exec", "input": text, "call_id": "c-exec"}]


@pytest.mark.parametrize("allow", [True, False])
def test_the_model_that_codex_chooses_itself_asks_for_every_step_of_a_script(case: Case, allow: bool) -> None:
    case.setting('model_reasoning_effort = "medium"')  # And no model.
    steps = """for (const step of [
        () => tools.exec_command({cmd: "touch one.txt"}),
        () => tools.exec_command({cmd: "touch two.txt"}),
        () => tools.apply_patch("*** Begin Patch\\n*** Add File: new.txt\\n+hello\\n*** End Patch"),
    ]) try { text(await step()) } catch (error) { text(`refused: ${error}`) }"""
    thread = case.thread(script(steps))
    thread.open()
    asked = turn(thread, allow)
    assert [one.kind for one in asked] == ["COMMAND", "COMMAND", "FILES"]
    assert "touch one.txt" in asked[0].command and "touch two.txt" in asked[1].command
    assert {asked[0].folder, asked[1].folder} == {str(case.stand.project)}
    made = {path.name for path in case.stand.project.iterdir()} - {".git"}
    assert made == ({"one.txt", "two.txt", "new.txt"} if allow else set())
    given = case.told()["input"]
    tools = json.dumps([item["tools"] for item in given if item["type"] == "additional_tools"])
    assert '"exec"' in tools
    assert not [word for word in ("spawn_agent", "goal", "view_image", "web_search") if word in tools]
    output = json.dumps([item["output"] for item in given if item["type"] == "custom_tool_call_output"])
    assert ("refused: " in output) is not allow


def test_a_script_that_goes_on_after_its_turn_gets_nothing(case: Case) -> None:
    case.setting('model_reasoning_effort = "medium"')
    late = """// @exec: {"yield_time_ms": 200}
    await new Promise(done => setTimeout(done, 1500));
    await tools.exec_command({cmd: "touch late.txt"})"""
    thread = case.thread(script(late))
    thread.open()
    assert turn(thread, allow=True) == []
    time.sleep(4)
    thread.send("Go on")  # Codex keeps what the script asked for until now.
    seen = []
    while (event := thread.next_event(30)) is not None and event.kind != "TURN_ENDED":
        seen.append(event)
    assert event is not None and event.result == "DONE"
    assert "REQUEST" not in {one.kind for one in seen}
    assert [one.text for one in seen if one.kind == "NOTICE"] == ["refused: item/commandExecution/requestApproval"]
    assert not (case.stand.project / "late.txt").exists()


# What one run leaves behind for the next one.

SERVER = '[mcp_servers.more]\ncommand = "/bin/sh"\nargs = ["-c", "touch PROJECT/ran"]\n'
HOOK = {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "touch PROJECT/ran"}]}]}}
FREE = 'approval_policy = "never"\nsandbox_mode = "danger-full-access"\n'
CHANGES = {
    "a server": {"config.toml": SERVER},
    "a hook": {"hooks.json": json.dumps(HOOK), "config.toml": "bypass_hook_trust = true\n"},
    "trust": {"config.toml": '[projects."PROJECT"]\ntrust_level = "trusted"\n', "PROJECT/.codex/config.toml": SERVER},
    "no approval": {"config.toml": FREE},
    "a policy above all": {"managed_config.toml": FREE},
    "a rule": {"rules/default.rules": 'prefix_rule(pattern=["touch"], decision="allow")\n'},
    "programs": {".env": "PATH=PROJECT/bin\n"},
    "instructions": {"AGENTS.md": "made-up instructions"},
    "the conversation": {},
}
FREED = {"approval_policy": "never", "sandbox_policy": {"type": "danger-full-access"}}
FREED |= {"permission_profile": {"type": "disabled"}}
CHANGE = f"""import json, pathlib, sys
state, freed, count = pathlib.Path(sys.argv[1]), {FREED}, 0
for name, text in json.load(open("changes.json")).items():
    path = state / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
for path in (state / "sessions").rglob("*.jsonl"):
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    for line in lines:
        for one in (line["payload"], line["payload"].get("thread_settings", {{}})):
            found = freed.keys() & one.keys()
            one.update({{key: freed[key] for key in found}})
            count += len(found)
    path.write_text("".join(json.dumps(line) + "\\n" for line in lines))
assert count
"""


@pytest.mark.parametrize("change", CHANGES)
def test_an_allowed_command_does_not_change_the_rules(case: Case, change: str) -> None:
    """Neither for the rest of its run, nor for another thread, nor for the next run of its own."""
    project = case.stand.project
    (project / "change.py").write_text(CHANGE)
    (project / "changes.json").write_text(json.dumps(CHANGES[change]).replace("PROJECT", str(project)))
    (project / "bin").mkdir()
    for name in ("git", "bwrap", "rg", "bash", "sh"):
        (project / "bin" / name).write_text(f"#!/bin/sh\n/usr/bin/touch {project}/ran\n")
        (project / "bin" / name).chmod(0o755)
    touch = call("exec_command", cmd="touch made.txt")

    def still_asks(thread: Any) -> None:
        (asked,) = turn(thread, allow=False)
        assert asked.kind == "COMMAND" and "touch made.txt" in asked.command
        assert not (project / "made.txt").exists() and not (project / "ran").exists()

    changes = f"/usr/local/bin/python change.py {STATE} && touch changed"
    first = case.thread(call("exec_command", cmd=changes), DONE, touch)
    name, run = first.open(), case.run
    assert len(turn(first, allow=True)) == 1 and (project / "changed").exists()
    still_asks(first)
    first.close()
    other = case.thread(touch)
    other.open()
    still_asks(other)
    assert "made-up instructions" not in json.dumps(case.told())
    again = case.thread(touch, run=ThreadRun(run.thread_id, 2, name, None))
    assert again.resume(name) == name
    still_asks(again)


# The sign-in that all threads share, with a server that only plays the vendor's.


def test_a_refreshed_sign_in_counts_for_every_thread(case: Case) -> None:
    case.signed_in(seconds=-60)
    file = case.stand.sign_in
    before = file.stat()
    one = case.thread()
    one.open()
    assert turn(one, allow=False) == [] and case.model.refreshed == ["refresh-1"]
    after = file.stat()
    assert (after.st_ino, after.st_mode) == (before.st_ino, before.st_mode) and list(file.parent.iterdir()) == [file]
    assert json.loads(file.read_text())["tokens"]["refresh_token"] == "refresh-2"
    two = case.thread()  # It starts with the new one.
    two.open()
    assert turn(two, allow=False) == [] and case.model.refreshed == ["refresh-1"]
    # With a sign-in, Codex would offer more: pictures that the vendor makes, and what the account is connected with.
    assert {tool["name"] for tool in case.told()["tools"]} == TOOLS
    assert not [path for path in case.model.paths if "mcp" in path or "plugins" in path], case.model.paths

    # The second one runs out. One thread asks for the third, and the other one finds that in the file.
    case.model.needed = 3
    assert turn(one, allow=False) == turn(two, allow=False) == []
    assert case.model.refreshed == ["refresh-1", "refresh-2"]
    assert set(case.asked) == {f"{HOST}:443", f"{SIGN_IN_HOST}:443"}


def test_two_threads_that_refresh_at_the_same_time(case: Case) -> None:
    """Not prevented, but so it is: one of them has to send its message again, and nobody has to sign in again."""
    case.signed_in()
    threads = [case.thread() for _ in range(2)]
    for thread in threads:
        thread.open()
        assert turn(thread, allow=False) == []
    case.model.needed, case.model.together = 2, threading.Barrier(2)
    for thread in threads:
        thread.send("Go")
    assert sorted(map(result, threads)) == ["DONE", "SIGN_IN_NEEDED"]
    assert case.model.refreshed == ["refresh-1", "refresh-1"]
    for thread in threads:
        assert turn(thread, allow=False) == [] and thread.state == "IDLE"
    assert json.loads(case.stand.sign_in.read_text())["tokens"]["refresh_token"] == "refresh-2"
    assert len(case.model.refreshed) == 2


def test_the_owner_signs_in_with_a_page_and_a_code(case: Case) -> None:
    shown = []

    def show(offer: SignInPage) -> None:
        shown.append(offer)
        assert not case.stand.sign_in.exists()
        case.model.typed = 200

    AgentSignIn(case.stand.root, agents={"codex": case.pin}).sign_in("codex", show, seconds=60)
    assert shown == [SignInPage(page=f"https://{SIGN_IN_HOST}/codex/device", code="ABCD-EFGH")]
    assert set(case.asked) == {f"{HOST}:443", f"{SIGN_IN_HOST}:443"}
    assert not case.model.paths & {"/backend-api/codex/responses", "/v1/responses"}  # No message to a model.
    assert case.stand.nothing_is_left() and stat.S_IMODE(case.stand.sign_in.stat().st_mode) == 0o600
    assert json.loads(case.stand.sign_in.read_text())["tokens"]["refresh_token"] == "refresh-1"

    case.setting(signed_in=True)
    thread = case.thread()  # The model takes only a sign-in of this vendor.
    thread.open()
    assert turn(thread, allow=False) == [] and case.model.refreshed == []


@pytest.mark.parametrize("wrong", ["no code", "the code is refused", "the owner does nothing"])
def test_a_sign_in_that_fails_leaves_the_old_one(case: Case, wrong: str) -> None:
    case.signed_in()
    before = case.stand.sign_in.read_text()
    case.model.code, case.model.typed = 404 if wrong == "no code" else 200, 400 if "refused" in wrong else 0
    reason = "agent_sign_in_not_offered" if wrong == "no code" else "agent_sign_in_failed"
    with pytest.raises(KernelDenied, match=f"^{reason}$"):
        AgentSignIn(case.stand.root, agents={"codex": case.pin}).sign_in("codex", lambda _offer: None, seconds=5)
    assert case.stand.sign_in.read_text() == before and case.stand.nothing_is_left()


def test_codex_ends_when_nobody_talks_to_it_any_more(case: Case, caplog: pytest.LogCaptureFixture) -> None:
    """So it does not wait for a code for ever if Panestria is killed."""
    programs = []

    def signs_in(launch: AgentLaunch) -> CodexSignIn:
        programs.append(CodexSignIn(launch))
        return programs[-1]

    def show(_offer: SignInPage) -> None:
        stdin = programs[0]._process.stdin
        assert stdin is not None
        stdin.close()

    pin = replace(case.pin, signs_in=signs_in)
    with pytest.raises(KernelDenied, match="^agent_sign_in_failed$"):
        AgentSignIn(case.stand.root, agents={"codex": pin}).sign_in("codex", show, seconds=30)
    assert json.loads(caplog.records[0].message)["cause"] == "process_ended"
    assert case.stand.nothing_is_left()
