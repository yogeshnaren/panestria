"""Mission Control on the owner app in real Chromium: one pairing, CSRF token and logout per scope.

``panestria serve`` runs on a real loopback port with the production dashboard
build, real PostgreSQL and real HTTP. The model, hardware and Build run service
are the fixtures of ``test_owner_serve.py``; Ask answers through a mock model
transport. Each pairing code comes from the ``panestria pair-code`` CLI.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from test_codex_threads import TURN_STARTS, command, ended, item
from test_fleet import STEERED, Stage
from test_local_provider import transport, valid_frames
from test_owner_serve import Owner, running
from test_owner_serve import owner_setup as owner_setup  # noqa: F401

from browser_support import browser_node
from panestria.api import owner
from panestria.api.sessions import SESSION_SECONDS, SessionScope
from panestria.kernel.threads import ThreadRun
from slow_model_support import SlowModel, until

ROOT = Path(__file__).resolve().parents[2]
ASSETS = ROOT / "apps/mission-control/dist"


def _journey(
    owner_setup: Owner,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    script: str = "owner-app.mjs",
    model: Any = None,
    **options: Any,
) -> dict[str, Any]:
    """Run a script of ``tests`` against ``serve_owner`` with the production dashboard build."""
    owner_setup.assets = ASSETS
    built = owner.build_app

    def answering(profile: Any) -> Any:
        application = built(profile)
        application.state.ask_api.provider.transport = model or transport(valid_frames())[0]
        return application

    monkeypatch.setattr(owner, "build_app", answering)
    fixture = tmp_path / "browser.json"
    fixture.write_text(
        json.dumps(
            {
                "origin": owner_setup.config.origin,
                "python": sys.executable,
                "config": str(owner_setup.path),
                "plan": str(uuid4()),
                **options,
            }
        )
    )
    fixture.chmod(0o600)
    with running(owner_setup, monkeypatch):
        result = subprocess.run(
            [browser_node(), "tests/" + script],
            cwd=ROOT / "apps/mission-control",
            env={
                **os.environ,
                "PANESTRIA_BROWSER_FIXTURE": str(fixture),
                "PANESTRIA_BROWSER_SCREENSHOT": str(tmp_path / "owner-app.png"),
            },
            capture_output=True,
            text=True,
            timeout=120,
        )
    assert result.returncode == 0, result.stdout + result.stderr
    assert owner_setup.token not in result.stdout + result.stderr
    outcome: dict[str, Any] = json.loads(result.stdout.strip().splitlines()[-1])
    return outcome


@pytest.mark.requires_browser
def test_browser_pairs_uses_and_logs_out_each_scope_alone(
    owner_setup: Owner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    record_property: Any,
) -> None:
    record_property("mode", "ACTUAL_CHROMIUM_HTTP_PG__TEST_FIXTURE_NOT_LIVE_MODEL_PROCESS_HARDWARE")
    outcome = _journey(owner_setup, monkeypatch, tmp_path)
    with psycopg.connect(owner_setup.task["dsn"]) as db:
        asked = db.execute(
            "SELECT state FROM panestria.ask_request WHERE id=%s AND project_id=%s",
            (outcome["asked"], str(owner_setup.config.project_id)),
        ).fetchone()
        # The journey pairs one session at a time: Ask, Build, Build again, Activity, Ask again.
        sessions = db.execute(
            "SELECT extract(epoch FROM expires_at - created_at)::int, revoked_at IS NOT NULL"
            " FROM panestria.browser_session WHERE project_id=%s ORDER BY created_at",
            (str(owner_setup.config.project_id),),
        ).fetchall()
    assert asked == ("COMPLETED",)
    # Each scope's session lasts its own lifetime: a working day for Activity and Ask,
    # an hour for Build. Each logout revoked its own session on the server. The first
    # Ask session lost its CSRF token on reload and the second Build session its
    # cookie; neither was logged out, and each expires on its own.
    assert sessions == [
        (SESSION_SECONDS["ask"], False),
        (SESSION_SECONDS["build"], True),
        (SESSION_SECONDS["build"], False),
        (SESSION_SECONDS["activity"], True),
        (SESSION_SECONDS["ask"], True),
    ]
    assert SESSION_SECONDS == {"agents": 8 * 3600, "activity": 8 * 3600, "ask": 8 * 3600, "build": 3600}
    target = os.environ.get("PANESTRIA_MISSION_SCREENSHOT")
    if target:
        import shutil

        shutil.copyfile(tmp_path / "owner-app.png", target)


@pytest.mark.requires_browser
def test_browser_drops_an_unfinished_answer_when_its_session_ends(
    owner_setup: Owner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    model = SlowModel()

    def answer() -> None:
        model.write("The first part")
        until(lambda: model.asked, 60)
        while not model.stopped:  # The server looks at the session before it sends more text.
            model.write(".")
            time.sleep(0.05)
        model.write("READY")
        model.finish()

    writing = threading.Thread(target=answer, daemon=True)
    writing.start()
    outcome = _journey(owner_setup, monkeypatch, tmp_path, "ask-session-ends.mjs", model.transport)
    writing.join(timeout=5)
    assert (model.stopped, model.finished) == (1, 1)
    with psycopg.connect(owner_setup.task["dsn"]) as db:
        states = dict(
            db.execute(
                "SELECT id::text, state FROM panestria.ask_request WHERE project_id=%s",
                (str(owner_setup.config.project_id),),
            ).fetchall()
        )
    assert states == {outcome["ended"]: "UNAVAILABLE", outcome["answered"]: "COMPLETED"}


@pytest.mark.requires_browser
def test_browser_says_when_the_server_takes_no_more_requests(
    owner_setup: Owner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    outcome = _journey(owner_setup, monkeypatch, tmp_path, "busy.mjs")
    with psycopg.connect(owner_setup.task["dsn"]) as db:
        questions = db.execute(
            "SELECT id::text, state FROM panestria.ask_request WHERE project_id=%s",
            (str(owner_setup.config.project_id),),
        ).fetchall()
    assert questions == [(outcome["answered"], "COMPLETED")]


@pytest.mark.requires_browser
@pytest.mark.parametrize("left_out", ["activity", "build"])
def test_browser_refuses_a_page_whose_scopes_differ_from_the_server(
    owner_setup: Owner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    left_out: SessionScope,
) -> None:
    loaded = owner.load_mission_assets

    def without(directory: Path, *, session_scopes: tuple[SessionScope, ...] = ()) -> dict[str, bytes]:
        return loaded(directory, session_scopes=tuple(s for s in session_scopes if s != left_out))

    monkeypatch.setattr(owner, "load_mission_assets", without)
    assert _journey(owner_setup, monkeypatch, tmp_path, mismatch=left_out) == {"mismatch": left_out}


@pytest.mark.requires_browser
def test_browser_refuses_a_server_whose_build_features_differ_from_its_scopes(
    owner_setup: Owner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # The page and capabilities agree on "activity ask", but Build is mounted and
    # reports its features: the dashboard trusts neither and shows nothing.
    monkeypatch.setattr(owner, "mounted_scopes", lambda build_run, launcher: ("activity", "ask"))
    assert _journey(owner_setup, monkeypatch, tmp_path, mismatch="build") == {"mismatch": "build"}


@pytest.mark.requires_browser
def test_browser_runs_two_agents_and_answers_them_on_their_page(
    owner_setup: Owner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    folder = tmp_path / "agents"
    folder.mkdir()
    owner_setup.launcher = stage = Stage(folder)
    stage.open_changes = ("notes.md",)
    hidden = "rm -rf build\u202e # tset ekam"
    for text, wish in (("Login fixed.", hidden), ("Tests added.", "make test")):
        done = item("completed", type="agentMessage", text=text)
        asked = command(command=wish, reason="It is harmless")
        stage.script(*TURN_STARTS, asked, ["expect", None], done, ended())
    done = item("completed", type="agentMessage", text="The old page stays.")
    stage.script(*TURN_STARTS, *STEERED, done, ended(), method="thread/resume")
    launch = stage.launch
    with psycopg.connect(owner_setup.task["dsn"]) as db:  # Other tests leave threads in the same database.
        (began,) = db.execute("SELECT clock_timestamp()").fetchone() or ()

    def slow_the_third_time(run: ThreadRun, agent: str) -> Any:
        if len(stage.programs) == 2:
            time.sleep(3)  # So the owner writes a second message before the program can take the first.
        return launch(run, agent)

    monkeypatch.setattr(stage, "launch", slow_the_third_time)
    outcome = _journey(owner_setup, monkeypatch, tmp_path, "agents.mjs")
    assert outcome == {"allowed": 1, "refused": 1}
    assert [stage.sent(number)[4]["result"]["decision"] for number in (0, 1)] == ["accept", "decline"]
    assert [stage.sent(number)[3]["params"]["input"][0]["text"] for number in (0, 1)] == [
        "Fix the login\nof the new page",
        "Add tests",
    ]
    assert [(one["method"], one["params"]["input"][0]["text"]) for one in stage.sent(2)[3:]] == [
        ("turn/start", "Go on"),
        ("turn/steer", "But keep the old page"),
    ]
    with psycopg.connect(owner_setup.task["dsn"]) as db:
        found = db.execute(
            "SELECT t.title,t.state,r.end_reason FROM panestria.agent_thread t JOIN panestria.agent_thread_run r"
            " ON r.thread_id=t.id WHERE t.created_at>=%s ORDER BY t.created_at,r.run",
            (began,),
        ).fetchall()
    # The first was ended by the owner on the page, the others by the end of the server.
    assert found == [(title, "CLOSED", "closed_by_owner") for title in ("Fix the login", "Fix the login", "Add tests")]
    target = os.environ.get("PANESTRIA_AGENTS_SCREENSHOT")
    if target:
        import shutil

        shutil.copyfile(tmp_path / "owner-app.png", target)


@pytest.mark.requires_browser
def test_the_agents_page_is_safe_when_replies_are_late_lost_or_hostile() -> None:
    result = subprocess.run(
        [browser_node(), "tests/agents-page.mjs"],
        cwd=ROOT / "apps/mission-control",
        capture_output=True,
        text=True,
        timeout=480,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout) == {"passed": 186, "failures": []}
