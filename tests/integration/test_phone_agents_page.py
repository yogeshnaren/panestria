"""The agents' work on the owner's phone: real command line, TLS, database and browser. No real phone, no real agent."""

from __future__ import annotations

import json
import os
import select
import shlex
import signal
import ssl
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from test_agent_threads import FOLDER, ME, Threads, fleet  # noqa: F401
from test_mission_control_browser import ASSETS, ROOT
from test_private_phone import configuration
from typer.testing import CliRunner

from browser_support import browser_node
from panestria.cli.main import app
from panestria.config_phone import load_phone_settings


class Server:
    def __init__(self, path: Path, env: dict[str, str], token: str) -> None:
        self.path, self.env, self.token, self.process = path, env, token, None  # type: ignore[var-annotated]

    def start(self) -> dict[str, Any]:
        command = [sys.executable, "-c", "from panestria.cli.main import app;app()", "phone", "serve"]
        self.process = subprocess.Popen(
            [*command, "--config", str(self.path), "--assets", str(ASSETS)],
            cwd=ROOT, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
        )  # fmt: skip
        config, _ = load_phone_settings(self.path)
        context = ssl.create_default_context(cafile=str(config.certificate_file))
        until = time.monotonic() + 30
        with httpx.Client(verify=context, trust_env=False, timeout=1) as client:
            while True:
                assert self.process.poll() is None and time.monotonic() < until, "the phone's server did not start"
                try:
                    if client.get(config.origin + "/").status_code == 200:
                        break
                except httpx.HTTPError:
                    time.sleep(0.05)
        assert self.process.stdout is not None
        started: dict[str, Any] = json.loads(self.process.stdout.readline())
        return started

    def stop(self) -> None:
        if self.process is None:
            return
        if self.process.poll() is None:
            os.killpg(self.process.pid, signal.SIGTERM)
        try:
            out, err = self.process.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            os.killpg(self.process.pid, signal.SIGKILL)
            out, err = self.process.communicate(timeout=5)
        self.process = None
        for private in (self.token, "make test", FOLDER, "Fix the login"):  # The server writes no log of what it shows.
            assert private.encode() not in out + err


@pytest.mark.requires_browser
def test_the_phone_shows_the_work_and_ends_when_the_owner_says_so(
    fleet: Threads,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    record_property: Any,
) -> None:
    record_property("mode", "MOBILE_EMULATION_REAL_TLS_PG__MADE_UP_AGENT_NOT_REAL_PHONE")
    monkeypatch.setenv("PANESTRIA_DATABASE_URL", fleet.db.dsn)
    path, _, token = configuration({"owner": ME.owner_id, "project": ME.project_id}, tmp_path)
    path.write_text(json.dumps(json.loads(path.read_text()) | {"agents": True}))
    config, _ = load_phone_settings(path)
    run = fleet.started()
    asked = fleet.asked(run)
    server = Server(path, {**os.environ, "PANESTRIA_DATABASE_URL": fleet.db.dsn}, token)
    browser: subprocess.Popen[str] | None = None
    try:
        assert server.start()["authority"] == "READ_ONLY_AGENTS"
        about = {"origin": config.origin, "thread": run.thread_id}
        fixture = tmp_path / "browser.json"
        fixture.write_text(json.dumps({**about, "title": "Fix the login", "command": "make test", "folder": FOLDER}))
        fixture.chmod(0o600)
        picture = tmp_path / "phone.png"
        files = {"PANESTRIA_BROWSER_FIXTURE": str(fixture), "PANESTRIA_BROWSER_SCREENSHOT": str(picture)}
        browser = subprocess.Popen(
            [browser_node(), "tests/phone-agents.mjs"], cwd=ROOT / "apps/mission-control", env={**os.environ, **files},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )  # fmt: skip

        def reached(expected: str) -> None:
            assert browser is not None and browser.stdout is not None and browser.stderr is not None
            assert select.select([browser.stdout], [], [], 90)[0], f"the browser did not reach {expected}"
            line = browser.stdout.readline().strip()
            assert line == expected, line + browser.stderr.read()

        def go_on(answer: str = "") -> None:
            assert browser is not None and browser.stdin is not None
            browser.stdin.write(answer + "\n")
            browser.stdin.flush()

        def runs(expected: str) -> Any:  # What the page tells the owner to run, in the folder with the phone's file.
            assert browser is not None and browser.stdout is not None and browser.stderr is not None
            assert select.select([browser.stdout], [], [], 90)[0], f"the browser did not show {expected}"
            line = browser.stdout.readline().strip()
            program, _, words = line.removeprefix("RUN ").partition(" ")
            assert program == "panestria" and words.startswith(expected), line + browser.stderr.read()
            ended = CliRunner().invoke(app, shlex.split(words))
            assert ended.exit_code == 0, ended.output
            go_on(ended.stdout.strip())
            return json.loads(ended.stdout)

        monkeypatch.chdir(path.parent)
        assert len(runs("phone pair-code")["code"]) == 32
        reached("ANSWER")
        fleet.decide(asked.id, sha256=asked.sha256, allow=True)
        go_on()
        reached("STOP")
        server.stop()
        go_on()
        reached("START")
        server.start()
        go_on()
        (device,) = runs("phone devices")["devices"]
        assert (device["role"], device["state"]) == ("READ_ONLY_AGENTS", "ACTIVE")
        assert runs("phone revoke") == {"session_id": device["session_id"], "state": "REVOKED"}
        reached("PASS")
        browser.communicate(timeout=10)
        assert browser.returncode == 0 and picture.is_file()
        assert [thread.id for thread in fleet.threads()] == [run.thread_id]
        assert fleet.sql("SELECT count(*) FROM panestria.agent_thread_order") == [(0,)]
    finally:
        if browser is not None and browser.poll() is None:
            browser.kill()
            browser.communicate(timeout=10)
        server.stop()
