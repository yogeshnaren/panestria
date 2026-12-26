"""The real Codex in the container of Panestria, with a scripted stand-in for its model: no account and no real model.

The stand-in is a TLS server on this computer with the name chatgpt.com, so the relay and the gate are used as well.
Nothing leaves this computer. Only the program itself is copied from the owner's Codex.
"""

from __future__ import annotations

import http.server
import json
import shutil
import subprocess
import threading
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from test_codex_threads_live import call, turn

from agent_container_support import HOST, Stand, certificates, lead_to, sha256
from fixtures.scripted_model import Model
from panestria.execution.agent_launcher import AGENTS
from panestria.kernel.threads import ThreadRun
from panestria.sandbox.agent_container import STATE

pytestmark = pytest.mark.live
PROFILE = f"""model_provider = "scripted"
[model_providers.scripted]
name = "scripted"
base_url = "https://{HOST}/backend-api/codex"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
"""


class Case:
    def __init__(self, folder: Path, codex: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        pin = AGENTS["codex"]
        pin = replace(pin, sign_in="", env={**pin.env, "SSL_CERT_FILE": f"{STATE}/ca.pem"})
        self.stand, self.threads = Stand(folder, pin, codex.parent), list[Any]()
        subprocess.run(["git", "init", "-q", self.stand.project], check=True)
        context, authority = certificates(folder)
        (self.stand.state / "ca.pem").write_bytes(authority)
        self.profile('model = "scripted"\n' + PROFILE)

        class Scripted(Model):
            record, refuse = str(folder / "asked"), False

            def do_POST(self) -> None:
                if self.refuse:
                    return self._send(401, b'{"error": {"message": "Sign in again", "code": "invalid_api_key"}}')
                super().do_POST()

        self.model = Scripted
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Scripted)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.asked = lead_to(self.server.server_address[:2], monkeypatch)  # type: ignore[arg-type]

    def profile(self, text: str) -> None:
        (self.stand.state / "config.toml").write_text(text)

    def thread(self, *steps: Any, run: ThreadRun | None = None) -> Any:
        self.model.steps, Model.asked = steps, 0
        self.run = run or ThreadRun(str(uuid4()), 1, None)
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
    again = case.thread(run=ThreadRun(case.run.thread_id, 2, name))  # The conversation is in the state of Panestria.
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
    case.model.refuse = True
    thread = case.thread()
    thread.open()
    thread.send("Go")
    while (event := thread.next_event(60)) is not None and event.kind != "TURN_ENDED":
        pass
    assert event is not None and event.result == "SIGN_IN_NEEDED", event


def test_the_model_that_codex_chooses_itself_needs_a_second_program(case: Case) -> None:
    """Not wanted, but so it is: without `codex-code-mode-host` that model has no tool that works. See design 127."""
    case.profile(PROFILE)
    thread = case.thread()
    thread.open()
    thread.send("Go")
    said = []
    while (event := thread.next_event(60)) is not None and event.kind != "TURN_ENDED":
        said.append(event.text)
    assert any("codex-code-mode-host" in text for text in said), said
    tools = json.dumps([item["tools"] for item in case.told()["input"] if item["type"] == "additional_tools"])
    assert '"exec"' in tools
    assert not [word for word in ("spawn_agent", "goal", "view_image", "web_search") if word in tools]
