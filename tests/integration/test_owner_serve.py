"""``panestria serve`` runs the owner app on real PostgreSQL and a real loopback port.

The model and inference are CI fixtures, as in ``test_local_server.py``: the
model "starts" by binding its socket, and Ask answers through a mock transport.
The Build run service is a stand-in, as in ``test_owner_sessions.py``; only its
presence and review root are used.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx2 as httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from test_ask_policy import apply, build_policy, current, offline
from test_local_provider import transport, valid_frames
from test_local_server import ModelFixture, configuration
from test_owner_sessions import _StubRun
from typer.testing import CliRunner

from hardware_support import pretend_hardware
from panestria.api import local_server, owner
from panestria.api.app import build_app
from panestria.api.local_protocol import AnsweringHttpProtocol
from panestria.api.mission_web import load_mission_assets
from panestria.api.owner import owner_profile, serve_owner
from panestria.assets import AssetUnavailable
from panestria.cli.main import app as cli
from panestria.cli.owner import serve_command
from panestria.config import Settings
from panestria.config_local import LocalApplicationRejected, LocalApplicationSettings, load_local_settings
from panestria.contracts.hardware import Accelerator
from panestria.contracts.inference import InferenceUnavailable
from panestria.inference import graphics_card
from panestria.inference.local import ALL_LAYERS
from panestria.inference.runtime import MODEL
from panestria.kernel.errors import KernelDenied
from panestria.resources.hardware import HardwareProbe


@dataclass
class Owner:
    path: Path
    config: LocalApplicationSettings
    token: str
    assets: Path
    build: Path
    task: dict[str, str]
    launcher: Any = None
    handover_key: Path | None = None

    def app(self, *, build: bool = False) -> Any:
        settings = Settings(database_url=self.task["dsn"]).validate_profile()
        profile = owner_profile(self.config, settings, self.token, self.assets, build_run=self.build if build else None)
        application = build_app(profile)
        application.state.ask_api.provider.transport = transport(valid_frames())[0]
        return application


@pytest.fixture
def owner_setup(r1_task: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Owner:
    with socket.socket() as available:
        available.bind(("127.0.0.1", 0))
        port = available.getsockname()[1]
    path, body = configuration(tmp_path, port=port)
    # The seeded task's project, so a policy review can be proposed against it.
    path.write_text(json.dumps({**body, "owner_id": r1_task["owner"], "project_id": r1_task["project"]}))
    config, token = load_local_settings(path)
    offline(r1_task)
    monkeypatch.setattr(local_server, "ModelRuntime", ModelFixture)
    archive = Path(__file__).resolve().parents[2] / "docs/specification/attachments/agentos-skills-v0.1.0.zip"
    manifest = HardwareProbe(archive).collect(preset="omen-8gb")
    pretend_hardware(monkeypatch, manifest)
    review = tmp_path / "review"
    (review / "reports").mkdir(parents=True, mode=0o700)
    review.chmod(0o700)
    _StubRun.root = review
    monkeypatch.setattr("panestria.execution.mission_run.MissionRunService", _StubRun)
    monkeypatch.setattr("panestria.api.routes.mission_run.MissionRunService", _StubRun)
    assets = tmp_path / "assets"
    assets.mkdir(mode=0o700)
    for name, content in (("index.html", b'<div id="root"></div>'), ("mission.js", b";"), ("mission.css", b"*{}")):
        (assets / name).write_bytes(content)
    return Owner(path, config, token.get_secret_value(), assets, tmp_path / "build.json", r1_task)


def _ask(client: TestClient, owner: Owner) -> Any:
    request = {"request_id": str(uuid4()), "project_id": str(owner.config.project_id), "question": "Say READY"}
    return client.post("/v1/ask", json=request, headers={"Authorization": "Bearer " + owner.token})


def test_the_owner_app_starts_its_model_and_serves_ask_to_the_cli(owner_setup: Owner) -> None:
    app = owner_setup.app()
    bearer = {"Authorization": "Bearer " + owner_setup.token}
    with TestClient(app, base_url=owner_setup.config.origin) as client:
        assert app.state.local_model.started_fixture
        status = client.get("/v1/local/status", headers=bearer).json()
        assert status["policy_ref"].startswith("project-policy:1:") and status["trust_profile"] == "SYNTHETIC_DEV"
        answer = _ask(client, owner_setup)
        assert answer.status_code == 200 and answer.json()["text"] == "READY"
        # The R0 goal, approval and artifact routes are not part of the owner app.
        for method, path in (("POST", "/v1/goals"), ("GET", "/v1/approvals"), ("GET", f"/v1/artifacts/{uuid4()}")):
            body = {} if method == "POST" else None
            assert client.request(method, path, headers=bearer, json=body).status_code == 404, path
    assert app.state.local_model.stopped_fixture and not app.state.local_model.socket_path.exists()


@pytest.mark.parametrize("pinned", [False, True])
def test_a_computer_that_is_too_small_runs_everything_but_the_model(
    owner_setup: Owner, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], pinned: bool
) -> None:
    code = "computer_too_small_for_model"
    monkeypatch.setattr(local_server, "local_model_refusal", lambda: code)
    monkeypatch.setattr(local_server.HardwareProbe, "collect_cpu", lambda _: pytest.fail("The model was prepared"))
    owner_setup.config = owner_setup.config.model_copy(update={"pin_model_manifest": pinned})
    app = owner_setup.app(build=True)
    bearer = {"Authorization": "Bearer " + owner_setup.token}
    with TestClient(app, base_url=owner_setup.config.origin) as client:
        assert json.loads(capsys.readouterr().err) == {"notice": "ask_is_off", "code": code}
        assert not hasattr(app.state.local_model, "started_fixture")
        assert "model" not in app.state.health.configured_dependencies  # So it is ready without one.
        status = client.get("/v1/local/status", headers=bearer).json()
        assert status["model_refusal"] == code and status["model_socket_present"] is False
        assert client.get("/v1/activity", headers=bearer).status_code == 200
        assert client.get("/v1/mission/capabilities", headers=bearer).json()["offline_ask_enabled"] is True
        assert client.post("/v1/ask/load", json={}, headers=bearer).json() == {"state": "IN_USE"}
        began = time.monotonic()
        refused = _ask(client, owner_setup)
        assert (refused.status_code, refused.json()["code"]) == (503, code)
        assert time.monotonic() - began < 3  # It does not wait for memory that never comes.
        assert not app.state.ask_api.governor.status()["active"]
        # The same installation with another port. Without a model, only the folder itself can refuse this one.
        second = owner_setup.app()
        with pytest.raises(InferenceUnavailable, match="^primary_in_use$"), TestClient(second):
            pass
        assert second.state.local_failure == "primary_in_use"
    assert app.state.local_failure is None


def test_ask_on_the_graphics_card(
    owner_setup: Owner, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Made-up card and model. What is tested is when a question is let through, and what the model is told."""
    card = Accelerator(vendor="nvidia", name="Synthetic", total_gib=8.0, free_gib=7.0)
    room, loaded, busy, asked = [7.0], [False], [False], list[dict[str, Any]]()
    rooms, shared = list[Any](), local_server.ModelShare  # What plans and research ask before they use the model.

    def share(model: Any, governor: Any, require_capacity: Any) -> Any:
        rooms.append(require_capacity)
        return shared(model, governor, require_capacity)

    monkeypatch.setattr(local_server, "ModelShare", share)
    monkeypatch.setattr(graphics_card, "problem", lambda: None)
    monkeypatch.setattr(graphics_card, "seen", lambda: card.model_copy(update={"free_gib": room[0]}))
    owner_setup.config = owner_setup.config.model_copy(update={"graphics_card": True})
    app = owner_setup.app()
    provider = app.state.ask_api.provider
    answer = provider.transport

    def reply(request: httpx.Request) -> Any:
        if request.url.path == "/api/ps" and busy[0]:
            busy[0] = False
            return httpx.Response(429)
        if request.url.path == "/api/ps":
            size = 1_864_415_744 if loaded[0] else 0
            return httpx.Response(200, json={"models": [{"name": MODEL, "size_vram": size}]})
        if request.method == "POST":
            asked.append(json.loads(request.content))
        return answer.handler(request)

    provider.transport = httpx.MockTransport(reply)
    with TestClient(app, base_url=owner_setup.config.origin) as client:
        assert app.state.local_model.gpu and capsys.readouterr().err == ""
        bearer = {"Authorization": "Bearer " + owner_setup.token}
        assert client.get("/v1/local/status", headers=bearer).json()["graphics_card"] == "ENABLED"
        assert _ask(client, owner_setup).json()["text"] == "READY"
        assert asked[-1]["options"]["num_gpu"] == ALL_LAYERS > 28  # With -1, a model that a plan has loaded would stay.
        room[0] = 3.4  # A game has begun.
        refused = _ask(client, owner_setup)
        assert (refused.status_code, refused.json()["code"]) == (503, "gpu_pressure_or_unknown")
        # Plans and research run on the processor, so the card does not matter for them.
        asyncio.run(rooms[-1](0))
        # The driver is updated, and the model has left the memory.
        with monkeypatch.context() as patch:
            patch.setattr(app.state.ask_api, "card", lambda: None)
            assert _ask(client, owner_setup).json()["code"] == "gpu_initialization_unavailable"
        # The memory that is missing is the model's own. The bridge, still busy with a cancelled answer, says so late.
        loaded[0], busy[0] = True, True
        assert _ask(client, owner_setup).json()["text"] == "READY"


def test_a_computer_that_is_too_small_never_asks_the_driver(
    owner_setup: Owner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(local_server, "local_model_refusal", lambda: "computer_too_small_for_model")
    monkeypatch.setattr(graphics_card, "problem", lambda: pytest.fail("The driver was asked"))
    owner_setup.config = owner_setup.config.model_copy(update={"graphics_card": True})
    assert owner_setup.app().state.ask_api.provider.gpu is False


@pytest.mark.parametrize("wanted", [True, False, None])
def test_a_broken_card_takes_nothing_away(
    owner_setup: Owner, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], wanted: bool | None
) -> None:
    code = "gpu_initialization_unavailable"
    asked = list[str]()
    monkeypatch.setattr(graphics_card, "problem", lambda: asked.append("driver") or code)
    monkeypatch.setattr(graphics_card, "seen", lambda: pytest.fail("The card was asked"))
    bearer = {"Authorization": "Bearer " + owner_setup.token}
    owner_setup.config = owner_setup.config.model_copy(update={"graphics_card": wanted})
    app = owner_setup.app()
    with TestClient(app, base_url=owner_setup.config.origin) as client:
        notices = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
        assert notices == ([{"notice": "graphics_card_not_used", "code": code}] if wanted else [])
        assert not app.state.local_model.gpu and not app.state.ask_api.provider.gpu
        assert client.get("/v1/local/status", headers=bearer).json()["graphics_card"] == (
            code if wanted else "DISABLED"
        )
        assert _ask(client, owner_setup).json()["text"] == "READY"
    assert asked == (["driver"] if wanted else [])  # Without a yes, nothing touches the card.


def test_ask_still_starts_after_build_setup_applies_its_policy(owner_setup: Owner) -> None:
    actor = offline(owner_setup.task)
    apply(owner_setup.task, actor, build_policy(current(owner_setup.task, actor)))
    # The single-mode Ask server keeps the strict check and never starts its model.
    settings = Settings(database_url=owner_setup.task["dsn"]).validate_profile()
    single = local_server.build_local_app(owner_setup.config, settings, owner_setup.token)
    with pytest.raises(KernelDenied, match="^local_setup_policy_conflict$"), TestClient(single):
        pass
    assert not hasattr(single.state.local_model, "started_fixture")
    app = owner_setup.app(build=True)
    with TestClient(app, base_url=owner_setup.config.origin) as client:
        status = client.get("/v1/local/status", headers={"Authorization": "Bearer " + owner_setup.token}).json()
        assert status["policy_ref"].startswith("project-policy:2:") and status["trust_profile"] == "PERSONAL_SANDBOX"
        assert _ask(client, owner_setup).json()["text"] == "READY"


@pytest.mark.parametrize("build", [False, True])
def test_the_page_and_capabilities_name_the_mounted_session_scopes(owner_setup: Owner, build: bool) -> None:
    scopes = ["activity", "ask", "build"] if build else ["activity", "ask"]
    with TestClient(owner_setup.app(build=build), base_url=owner_setup.config.origin) as client:
        page = client.get("/").text
        assert page == f'<div id="root" data-session-scopes="{" ".join(scopes)}"></div>'
        bearer = {"Authorization": "Bearer " + owner_setup.token}
        capabilities = client.get("/v1/mission/capabilities", headers=bearer).json()
        assert capabilities["session_scopes"] == scopes and capabilities["offline_ask_enabled"] is True
        assert capabilities["build_run_enabled"] is build and capabilities["build_review_enabled"] is build


def test_a_dashboard_build_without_its_root_element_is_refused(owner_setup: Owner) -> None:
    (owner_setup.assets / "index.html").write_bytes(b'<div id="app"></div>')
    assert load_mission_assets(owner_setup.assets)["index.html"] == b'<div id="app"></div>'
    with pytest.raises(LocalApplicationRejected, match="^mission_build_required$"):
        load_mission_assets(owner_setup.assets, session_scopes=("activity", "ask"))


class _Recorded(uvicorn.Server):
    """The real server; records each instance so the test can stop it."""

    instances: list[_Recorded] = []

    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        _Recorded.instances.append(self)


@dataclass
class Served:
    owner: Owner
    server: uvicorn.Server
    announced: dict[str, Any]


@contextmanager
def running(owner_setup: Owner, monkeypatch: pytest.MonkeyPatch) -> Iterator[uvicorn.Server]:
    """``serve_owner`` on its owned port in a thread, with Build; on exit its model is stopped and the port released."""
    monkeypatch.setenv("PANESTRIA_DATABASE_URL", owner_setup.task["dsn"])
    monkeypatch.setattr(uvicorn, "Server", _Recorded)
    _Recorded.instances = []
    failures: list[BaseException] = []

    def run() -> None:
        try:
            serve_owner(
                owner_setup.path,
                build_run=owner_setup.build,
                assets=owner_setup.assets,
                launcher=owner_setup.launcher,
                handover_key=owner_setup.handover_key,
            )
        except BaseException as exc:  # Reported below.
            failures.append(exc)

    worker = threading.Thread(target=run)
    worker.start()
    deadline = time.monotonic() + 10
    while not (_Recorded.instances and _Recorded.instances[0].started):
        assert worker.is_alive() and time.monotonic() < deadline, failures or "owner_server_not_started"
        time.sleep(0.02)
    server = _Recorded.instances[0]
    try:
        yield server
    finally:
        server.should_exit = True
        worker.join(timeout=10)
        assert not worker.is_alive() and not failures, failures
    app = server.config.app
    assert app.state.local_model.stopped_fixture and not app.state.local_model.socket_path.exists()
    released(owner_setup.config.bind_port)


@pytest.fixture
def served(owner_setup: Owner, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> Iterator[Served]:
    monkeypatch.setattr(AnsweringHttpProtocol, "header_deadline_seconds", 0.2)
    with running(owner_setup, monkeypatch) as server:
        announced = json.loads(capfd.readouterr().out.strip().splitlines()[-1])
        yield Served(owner_setup, server, announced)


def released(port: int) -> None:
    """No socket listens on ``port`` any more (connections in TIME_WAIT do not count)."""
    with socket.socket() as again:
        again.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        again.bind(("127.0.0.1", port))
        again.listen()


def _pair(owner: Owner, scope: str) -> dict[str, Any]:
    result = CliRunner().invoke(cli, ["pair-code", "--config", str(owner.path), "--scope", scope])
    assert result.exit_code == 0, result.output
    issued = json.loads(result.output)
    assert issued["scope"] == scope and issued["origin"] == owner.config.origin and owner.token not in result.output
    with httpx.Client(base_url=owner.config.origin, trust_env=False, timeout=5) as client:
        origin = {"Origin": owner.config.origin}
        paired = client.post(f"/v1/session/{scope}/pair", json={"code": issued["code"]}, headers=origin)
    assert paired.status_code == 200, paired.text
    return {"cookie": paired.headers["set-cookie"], **paired.json()}


def test_serve_runs_the_owner_app_on_its_port_with_one_transport_behaviour(served: Served) -> None:
    owner_setup = served.owner
    port = owner_setup.config.bind_port
    assert served.announced == {
        "schema_version": 1,
        "status": "STARTING",
        "origin": owner_setup.config.origin,
        "session_scopes": ["activity", "ask", "build"],
    }
    with httpx.Client(base_url=owner_setup.config.origin, trust_env=False, timeout=5) as client:
        assert client.get("/healthz").status_code == 200
        # The page names the mounted session scopes, so the dashboard pairs per scope before reading anything.
        assert client.get("/").text == '<div id="root" data-session-scopes="activity ask build"></div>'
    # An oversized declared body is refused before any body byte is read.
    oversized = raw(port, f"POST /v1/ask HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nContent-Length: 65537\r\n\r\n")
    assert oversized.startswith(b"HTTP/1.1 413 ") and b'"code":"body_too_large"' in oversized
    # A stalled header block is answered with 408, as the goal API always has been.
    stalled = raw(port, "GET /healthz HTTP/1.1\r\nHost: ")
    assert stalled.startswith(b"HTTP/1.1 408 ") and b'"code":"request_deadline_exceeded"' in stalled


def raw(port: int, request: str) -> bytes:
    """Send ``request`` as is and read until the server closes the connection."""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as connection:
        connection.sendall(request.encode())
        reply = b""
        while chunk := connection.recv(4096):
            reply += chunk
    return reply


def test_pair_code_pairs_one_scope_and_a_build_session_lasts_an_hour(served: Served) -> None:
    owner_setup = served.owner
    for scope, seconds in (("build", 3600), ("ask", 8 * 3600), ("activity", 8 * 3600)):
        session = _pair(owner_setup, scope)
        assert f"panestria_owner_{scope}_" in session["cookie"] and f"Max-Age={seconds}" in session["cookie"]
        remaining = (datetime.fromisoformat(session["expires_at"]) - datetime.now(UTC)).total_seconds()
        assert seconds - 60 < remaining <= seconds, scope
    # A person gets sentences. A program gets the JSON object that _pair reads.
    for scope in ("ask", "activity", "build"):
        main, terminal = os.openpty()
        try:
            command = [sys.executable, "-m", "panestria.cli.main", "pair-code", "--config", str(owner_setup.path)]
            subprocess.run([*command, "--scope", scope], stdout=terminal, check=True, timeout=30)
            said = os.read(main, 4096).decode().splitlines()
        finally:
            os.close(main)
            os.close(terminal)
        assert re.fullmatch(r"[0-9A-F]{8}", said[0])
        assert said[1:4] == [
            "",
            f'Enter this code at {owner_setup.config.origin}/#more under "{scope.capitalize()} session".',
            "It works once, and for two minutes.",
        ]
        assert (len(said) > 4) is (scope == "build")  # Then it says when the page has that part.
    # Without any output there is nothing to say, and no error either.
    closed = ["sh", "-c", 'exec "$@" >&-', "sh", *command, "--scope", "ask"]
    assert subprocess.run(closed, stderr=subprocess.PIPE, timeout=30).stderr == b""
    refused = CliRunner().invoke(cli, ["pair-code", "--config", str(owner_setup.path), "--scope", "root"])
    assert refused.exit_code == 2


def test_serve_without_a_dashboard_build_refuses_and_releases_the_port(
    owner_setup: Owner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PANESTRIA_DATABASE_URL", owner_setup.task["dsn"])

    def unpackaged() -> Path:
        raise AssetUnavailable("packaged_asset_missing")

    monkeypatch.setattr(owner, "mission_control", unpackaged)
    result = CliRunner().invoke(cli, ["serve", "--config", str(owner_setup.path)])
    assert (result.exit_code, json.loads(result.output)) == (2, {"code": "mission_build_required"})
    with pytest.raises(LocalApplicationRejected, match="^mission_build_required$"):
        serve_owner(owner_setup.path, assets=owner_setup.path.parent / "no-such-build")
    released(owner_setup.config.bind_port)


def test_the_command_gives_the_server_the_agents_of_this_installation(
    owner_setup: Owner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    given = list[Any]()
    monkeypatch.setattr("panestria.api.owner.serve_owner", lambda *_args, launcher, **_more: given.append(launcher))
    monkeypatch.setenv("PANESTRIA_DATABASE_URL", owner_setup.task["dsn"])
    real, link = tmp_path / "installation", tmp_path / "link"
    real.mkdir(mode=0o700)
    link.symlink_to(real)
    monkeypatch.setenv("PANESTRIA_HOME", str(link))
    serve_command(owner_setup.path, owner_setup.build, owner_setup.assets)
    (launcher,) = given
    config = owner_setup.config
    assert launcher._project_id == str(config.project_id)
    assert (launcher._root, launcher._copies.root) == (real / "agents", real / "agent-copies")  # Without the link.
    private = [owner_setup.path, config.token_file, config.runtime_directory, config.model_cache]
    assert set(launcher._private) == {*private, link / "database.url", owner_setup.build}

    # There is no place for agents then. Everything else works as before.
    monkeypatch.setenv("PANESTRIA_HOME", "somewhere")
    serve_command(owner_setup.path, None, owner_setup.assets)
    assert given[1:] == [None]
