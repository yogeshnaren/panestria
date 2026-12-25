"""Real DB/loopback HTTP; model/process and inference are explicit CI fixtures."""

from __future__ import annotations

import http.client
import json
import os
import socket
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import httpx2 as httpx
import psycopg
import pytest
import uvicorn
from fastapi.testclient import TestClient
from test_local_provider import request as provider_request
from test_local_provider import transport, valid_frames
from test_resource_admission import volumes_with_free_space

from hardware_support import pretend_hardware
from panestria.api import local_server
from panestria.api.local_protocol import LocalHttpProtocol
from panestria.config import Settings
from panestria.config_local import (
    LocalApplicationRejected,
    create_local_token,
    load_local_settings,
)
from panestria.contracts.inference import InferenceUnavailable
from panestria.contracts.model_manifest import MIN_MODEL_THREADS
from panestria.inference import shared
from panestria.inference.runtime import ModelRuntime, _socket_is_taken
from panestria.kernel.errors import KernelDenied
from panestria.kernel.local_setup import LocalSetupIntent, LocalSetupService
from panestria.kernel.uow import UnitOfWork
from panestria.resources.hardware import HardwareProbe
from panestria.resources.primary import PrimaryLease

BOOT = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
ARCHIVE = Path(__file__).resolve().parents[2] / "docs/specification/attachments/agentos-skills-v0.1.0.zip"


def configuration(root, *, port=8766):
    token = root / "local-token"
    create_local_token(token)
    cache = root / "public-models"
    cache.mkdir()
    (cache / "blobs").mkdir()
    (cache / "manifests").mkdir()
    path = root / "local.json"
    body = {
        "schema_version": 1,
        "owner_id": str(uuid4()),
        "project_id": str(uuid4()),
        "bind_port": port,
        "token_file": str(token),
        "model_cache": str(cache),
        "runtime_directory": str(root / "runtime"),
    }
    path.write_text(json.dumps(body))
    path.chmod(0o600)
    return path, body


@pytest.mark.parametrize(
    "mutation",
    [
        {"schema_version": True},
        {"schema_version": 2},
        {"owner_id": "PRIVATE_SENTINEL"},
        {"bind_host": "0.0.0.0"},
        {"bind_host": "localhost"},
        {"bind_port": True},
        {"enable_profiles": True},
        {"provider": "anthropic-api"},
        {"workers": 2},
        {"require_ac_power": "true"},
        {"require_ac_power": 1},
        {"require_ac_power": None},
        {"allow_battery": 1},
        {"allow_battery": True, "require_ac_power": True},
    ],
)
def test_configuration_rejects_authority_and_version_overrides(tmp_path, mutation):
    path, body = configuration(tmp_path)
    path.write_text(json.dumps({**body, **mutation}))
    with pytest.raises(LocalApplicationRejected, match="^invalid_local_configuration$") as exc:
        load_local_settings(path)
    assert "PRIVATE_SENTINEL" not in str(exc.value)


def test_configuration_and_token_are_private_and_never_overwritten(tmp_path):
    path, body = configuration(tmp_path)
    config, token = load_local_settings(path)
    assert token.get_secret_value() not in repr(token)
    original = config.token_file.read_bytes()
    with pytest.raises(LocalApplicationRejected, match="local_token_creation_denied"):
        create_local_token(config.token_file)
    assert config.token_file.read_bytes() == original
    config.token_file.chmod(0o640)
    with pytest.raises(LocalApplicationRejected, match="local_file_must_be_private"):
        load_local_settings(path)
    config.token_file.chmod(0o600)
    path.chmod(0o644)
    with pytest.raises(LocalApplicationRejected, match="local_file_must_be_private"):
        load_local_settings(path)
    path.chmod(0o600)
    link = tmp_path / "link"
    link.symlink_to(path)
    with pytest.raises(LocalApplicationRejected, match="local_file_unavailable"):
        load_local_settings(link)
    (config.model_cache / "private-not-model-data").write_text("SYNTHETIC_PRIVATE")
    with pytest.raises(LocalApplicationRejected, match="dedicated_model_cache_required"):
        load_local_settings(path)


def test_required_ac_power_is_an_explicit_boolean_that_defaults_off(tmp_path):
    path, body = configuration(tmp_path)
    assert load_local_settings(path)[0].require_ac_power is False
    for required in (True, False):
        path.write_text(json.dumps({**body, "require_ac_power": required}))
        assert load_local_settings(path)[0].require_ac_power is required
    assert load_local_settings(path)[0].allow_battery is False


def test_port_conflict_preserves_original_listener(tmp_path):
    with socket.socket() as original:
        original.bind(("127.0.0.1", 0))
        original.listen()
        path, _ = configuration(tmp_path, port=original.getsockname()[1])
        config, _ = load_local_settings(path)
        with pytest.raises(LocalApplicationRejected, match="local_bind_unavailable"):
            local_server.owned_listener(config)
        with socket.create_connection(("127.0.0.1", config.bind_port), timeout=1):
            pass


def test_owned_listener_reserves_port_before_model_start(tmp_path):
    with socket.socket() as available:
        available.bind(("127.0.0.1", 0))
        port = available.getsockname()[1]
    path, _ = configuration(tmp_path, port=port)
    config, _ = load_local_settings(path)
    with local_server.owned_listener(config):
        with pytest.raises(LocalApplicationRejected, match="local_bind_unavailable"):
            local_server.owned_listener(config)


def model_container(running=False, **changes):
    """What Docker says about a container whose controller has ended: the computer has started again since then."""
    runtime = uuid4().hex
    labels = {
        "purpose": "local-model",
        "runtime": runtime,
        "owner_uid": str(os.getuid()),
        "controller_pid": "1",
        "controller_ticks": "1",
        "controller_boot": str(uuid4()),
        "controller_pid_namespace": os.readlink("/proc/self/ns/pid"),
    }
    name = changes.pop("name", f"/panestria-model-{runtime}")
    user = changes.pop("user", f"{os.getuid()}:{os.getgid()}")
    labels = {f"panestria.{key}": value for key, value in {**labels, **changes}.items() if value is not None}
    config = {"Labels": labels, "User": user}
    return {"Id": "left", "Name": name, "State": {"Running": running}, "Config": config, "Mounts": []}


@pytest.mark.parametrize("preserve", [True, False])
@pytest.mark.parametrize(
    "change",
    [
        {"owner_uid": "0"},
        {"user": ""},
        {"runtime": "similar"},
        {"name": "/similar"},
        {"controller_pid": ""},
        {"controller_pid": "01"},
        {"controller_ticks": ""},
        {"controller_boot": "yesterday"},
        {"running": True},  # No model runs after a restart. So this one is of another computer with the same Docker.
        {"running": True, "controller_boot": None, "controller_pid_namespace": None},  # Older versions named neither.
        {"controller_boot": BOOT, "controller_pid_namespace": "pid:[1]"},  # Its controller is in another container.
        {"controller_boot": BOOT, "controller_pid_namespace": None},
    ],
    ids=str,
)
def test_a_start_never_removes_a_container_without_a_complete_proof(tmp_path, monkeypatch, preserve, change):
    runtime = ModelRuntime(tmp_path / "models", tmp_path, preserve_existing=preserve, threads=MIN_MODEL_THREADS)
    calls = []

    def docker(args):
        calls.append(args[0])
        if args[0] == "ps":
            return "proven\nleft\n"
        return json.dumps([model_container() if args[1] == "proven" else model_container(**change)])

    monkeypatch.setattr(runtime, "_docker", docker)
    code = "existing_model_service_preserved" if preserve else "model_orphan_(identity_invalid|owner_unknown)"
    with pytest.raises(InferenceUnavailable, match=f"^{code}$"):
        runtime._reap_orphans()
    assert calls == ["ps", "inspect", "inspect"]  # All are looked at before the first one would be removed.


@pytest.mark.parametrize("fails", ["inspect", "rm"])
def test_a_start_waits_for_the_removal_that_a_killed_server_began(tmp_path, monkeypatch, fails):
    """``docker rm`` goes on without the server. Until it ends, Docker refuses another one."""
    runtime = ModelRuntime(tmp_path / "models", tmp_path, preserve_existing=True, threads=MIN_MODEL_THREADS)
    removing = [True, True, True, False]

    def docker(args):
        if args[0] == "ps":
            return "left\n" if removing.pop(0) else ""
        if args[0] == fails:
            raise InferenceUnavailable("model_runtime_operation_failed")
        return json.dumps([model_container()])

    monkeypatch.setattr(runtime, "_docker", docker)
    monkeypatch.setattr("panestria.inference.runtime.time.sleep", lambda seconds: None)
    runtime._reap_orphans()
    assert not removing
    removing = [True] * 100
    with pytest.raises(InferenceUnavailable, match="^model_runtime_operation_failed$"):
        runtime._reap_orphans()


def bound(path, kind=socket.SOCK_STREAM):
    """A socket that is bound to this path, however long its name is."""
    here, bound = os.open(path.parent, os.O_PATH), socket.socket(socket.AF_UNIX, kind)
    bound.bind(f"/proc/self/fd/{here}/{path.name}")
    os.close(here)
    return bound


@pytest.mark.parametrize("folder", ["short", "x" * 120])
def test_only_a_socket_on_which_nobody_listens_is_removed(tmp_path, folder):
    path = tmp_path / folder / "model.sock"
    path.parent.mkdir()
    assert not _socket_is_taken(path)
    bound(path).close()
    assert path.is_socket() and not _socket_is_taken(path) and not os.path.lexists(path)
    with bound(path) as listener:
        listener.listen()
        assert _socket_is_taken(path) and path.is_socket()
    path.unlink()
    with bound(path) as busy, ExitStack() as clients:
        busy.listen(0)
        here = os.open(path.parent, os.O_PATH)
        clients.callback(os.close, here)
        with pytest.raises(BlockingIOError):
            while True:  # Until its queue is full.
                client = clients.enter_context(socket.socket(socket.AF_UNIX))
                client.setblocking(False)
                client.connect(f"/proc/self/fd/{here}/{path.name}")
        assert _socket_is_taken(path) and path.is_socket()
    path.unlink()
    with bound(path, socket.SOCK_DGRAM):
        assert _socket_is_taken(path) and path.is_socket()
    path.unlink()
    path.write_text("not a socket")
    assert _socket_is_taken(path) and path.read_text() == "not a socket"
    path.unlink()
    other = path.with_name("other.sock")
    path.symlink_to(other)
    assert _socket_is_taken(path) and path.is_symlink()  # A link to nothing.
    bound(other).close()
    assert _socket_is_taken(path) and path.is_symlink() and other.is_socket()


def test_the_socket_of_a_removed_container_stays_if_somebody_listens(tmp_path, monkeypatch):
    runtime = ModelRuntime(tmp_path / "models", tmp_path, preserve_existing=True, threads=MIN_MODEL_THREADS)
    bridge = tmp_path / "bridge"
    bridge.mkdir(mode=0o700)
    left = {**model_container(), "Mounts": [{"Source": str(bridge), "Destination": "/bridge"}]}
    monkeypatch.setattr(runtime, "_docker", lambda args: "")
    path = bridge / "model.sock"
    with bound(path) as listener:
        listener.listen()
        runtime._remove_orphan(left)
        assert path.is_socket()
    runtime._remove_orphan(left)
    assert not path.exists()
    path.write_text("not a socket")
    with pytest.raises(InferenceUnavailable, match="^model_orphan_socket_invalid$"):
        runtime._remove_orphan(left)
    assert path.read_text() == "not a socket"


class ModelFixture(ModelRuntime):
    """No Docker/model in default CI; actual runtime is a separate live test."""

    def start(self):
        self.started_fixture = True
        self.socket_directory.mkdir(mode=0o700)
        self.fixture_socket = socket.socket(socket.AF_UNIX)
        self.fixture_socket.bind(str(self.socket_path))

    def stop(self):
        self.stopped_fixture = True
        if hasattr(self, "fixture_socket"):
            self.fixture_socket.close()
            self.socket_path.unlink(missing_ok=True)


@pytest.fixture
def configured(r1_database, tmp_path, monkeypatch):
    path, _ = configuration(tmp_path)
    config, token = load_local_settings(path)
    intent = LocalSetupIntent(owner_id=config.owner_id, project_id=config.project_id, intent="OFFLINE_ASK")
    with psycopg.connect(r1_database) as c:
        LocalSetupService().initialize(UnitOfWork(c), intent)
    monkeypatch.setattr(local_server, "ModelRuntime", ModelFixture)
    archive = Path(__file__).resolve().parents[2] / "docs/specification/attachments/agentos-skills-v0.1.0.zip"
    manifest = HardwareProbe(archive).collect(preset="omen-8gb")
    pretend_hardware(monkeypatch, manifest)
    settings = Settings(database_url=r1_database).validate_profile()
    app = local_server.build_local_app(config, settings, token.get_secret_value())
    mocked, calls = transport(valid_frames())
    app.state.ask_api.provider.transport = mocked
    return config, token.get_secret_value(), settings, app, calls


def test_local_lifespan_scope_no_build_routes_and_shutdown(configured):
    config, token, settings, app, calls = configured
    with TestClient(app, base_url=config.origin) as client:
        cli = {"Authorization": "Bearer " + token}
        assert client.get("/v1/local/status").status_code == 401
        body = client.get("/v1/local/status", headers=cli).json()
        assert body["model_socket_present"] and body["profiles"] == "DISABLED"
        assert body["runtime_certified"] is False and body["release_gate"] == "NOT_EVALUATED"
        assert client.post("/v1/goals", json={}, headers=cli).status_code == 404
        assert client.post("/v2/profiles", json={}, headers=cli).status_code == 404
        assert client.post("/v2/ask", json={}, headers=cli).json()["code"] == "profile_not_configured"
        code = client.post("/v1/session/code", json={}, headers=cli).json()["code"]
        origin = {"Origin": config.origin}
        paired = client.post("/v1/session/pair", json={"code": code}, headers=origin)
        csrf = paired.json()["csrf_token"]
        request = {"request_id": str(uuid4()), "project_id": str(config.project_id), "question": "Say READY"}
        assert client.post("/v1/ask", json=request, headers=origin).status_code == 403 and not calls
        headers = {**origin, "X-Panestria-CSRF": csrf}
        result = client.post("/v1/ask", json=request, headers=headers)
        assert result.status_code == 200 and result.json()["text"] == "READY"
        assert client.post("/v1/ask", json=request, headers=headers).json()["replayed_receipt"]
        assert client.post("/v1/session/logout", json={}, headers=headers).status_code == 200
    assert app.state.local_model.stopped_fixture and not app.state.local_model.socket_path.exists()
    assert app.state.ask_api.governor.stopped


def test_unconfigured_policy_stops_before_model_start(configured):
    config, token, settings, app, calls = configured
    with psycopg.connect(settings.database_url.get_secret_value()) as c:
        # Deliberately alter only synthetic current pointer; immutable history stays.
        c.execute("UPDATE panestria.project SET policy_version=0 WHERE id=%s", (str(config.project_id),))
    with pytest.raises(KernelDenied, match="policy_unconfigured"), TestClient(app):
        pass
    assert not hasattr(app.state.local_model, "started_fixture")
    assert app.state.local_model.stopped_fixture and not calls


@pytest.mark.parametrize(
    "fault,code",
    [
        ("schema", "local_schema_migration_required"),
        ("runtime_permissions", "local_runtime_directory_not_private"),
        ("resources", "capacity_unknown"),
        ("few_cores_on_battery", "cpu_headroom_unknown_or_insufficient"),
        ("few_cores_and_little_memory", "cpu_headroom_unknown_or_insufficient"),
        ("model_volume_full", "disk_pressure"),
        ("data_volume_full", "disk_pressure"),
        ("model", "model_missing_or_digest_mismatch"),
    ],
)
def test_startup_denial_cleans_owned_state_and_preserves_fixed_reason(configured, monkeypatch, fault, code):
    config, token, settings, app, calls = configured
    if fault == "schema":
        monkeypatch.setattr(local_server, "SCHEMA_HEAD", "unavailable-test-schema")
    elif fault == "runtime_permissions":
        config.runtime_directory.mkdir(mode=0o700)
        config.runtime_directory.chmod(0o750)
    elif fault == "resources":
        manifest = app.state.ask_api.probe().model_copy(update={"ram_available_gib": None})
        pretend_hardware(monkeypatch, manifest)
    elif fault.startswith("few_cores"):  # A reason that passes must not hide the one that stays.
        shortage = {"on_ac_power": False} if fault.endswith("battery") else {"ram_available_gib": 1.0}
        manifest = HardwareProbe(ARCHIVE).collect(preset="omen-8gb")
        pretend_hardware(monkeypatch, manifest.model_copy(update={"logical_cores": 2, **shortage}))
    elif fault == "model_volume_full":
        # The probe's own number stays ample; only the model cache's filesystem is nearly full.
        volumes_with_free_space(monkeypatch, {config.model_cache: 1.0})
    elif fault == "data_volume_full":
        volumes_with_free_space(monkeypatch, {config.runtime_directory: 1.0})
    else:

        def missing():
            raise InferenceUnavailable(code)

        monkeypatch.setattr(app.state.local_model, "start", missing)
    with (
        pytest.raises((KernelDenied, InferenceUnavailable, LocalApplicationRejected), match="^" + code + "$"),
        TestClient(app),
    ):
        pass
    assert app.state.local_failure == code and app.state.local_model.stopped_fixture
    assert not calls and not app.state.local_model.socket_path.exists()


def say_ready(client, config, token):
    payload = {"request_id": str(uuid4()), "project_id": str(config.project_id), "question": "Say READY"}
    return client.post("/v1/ask", json=payload | {"deadline_seconds": 1}, headers={"Authorization": "Bearer " + token})


@pytest.mark.parametrize(
    "shortage,code",
    [({"on_ac_power": False}, "battery_or_power_unknown"), ({"ram_available_gib": 1.0}, "foreground_ram_pressure")],
)
def test_a_server_starts_on_battery_or_with_little_memory_and_answers_later(
    configured, monkeypatch, capsys, shortage, code
):
    config, token, settings, app, calls = configured
    plugged_in = HardwareProbe(ARCHIVE).collect(preset="omen-8gb").model_copy(update={"on_ac_power": True})
    pretend_hardware(monkeypatch, plugged_in.model_copy(update=shortage))
    with TestClient(app, base_url=config.origin) as client:
        assert json.loads(capsys.readouterr().err) == {"notice": "ask_waits", "code": code}
        refused = say_ready(client, config, token)
        assert (refused.status_code, refused.json()["code"]) == (503, code) and not calls
        pretend_hardware(monkeypatch, plugged_in)
        assert say_ready(client, config, token).json()["text"] == "READY"
    assert app.state.local_failure is None


def test_ask_answers_on_battery_if_the_owner_allows_it(configured, monkeypatch, capsys):
    config, token, settings, previous, _ = configured
    previous.state.health.shutdown()
    battery = HardwareProbe(ARCHIVE).collect(preset="omen-8gb").model_copy(update={"on_ac_power": False})
    pretend_hardware(monkeypatch, battery)
    config = config.model_copy(update={"allow_battery": True})
    app = local_server.build_local_app(config, settings, token)
    app.state.ask_api.provider.transport, _ = transport(valid_frames())
    with pytest.raises(TypeError, match="^invalid_power_setting$"):
        replace(app.state.ask_api, allow_battery=1)
    with TestClient(app, base_url=config.origin) as client:
        assert "ask_waits" not in capsys.readouterr().err
        headers = {"Authorization": "Bearer " + token}
        assert client.get("/v1/local/status", headers=headers).json()["power_admission"] == "BATTERY_ALLOWED"
        assert say_ready(client, config, token).json()["text"] == "READY"


def test_ask_runs_without_an_observed_power_supply(configured, monkeypatch):
    """A battery-less desktop or a VM shows no mains supply, so the probe reports unknown power."""
    config, token, settings, app, calls = configured
    desktop = HardwareProbe(ARCHIVE).collect(preset="omen-8gb").model_copy(update={"on_ac_power": None})
    pretend_hardware(monkeypatch, desktop)
    with TestClient(app, base_url=config.origin) as client:
        headers = {"Authorization": "Bearer " + token}
        assert client.get("/v1/local/status", headers=headers).json()["power_admission"] == "UNKNOWN_ALLOWED"
        payload = {"request_id": str(uuid4()), "project_id": str(config.project_id), "question": "Say READY"}
        response = client.post("/v1/ask", json=payload, headers=headers)
        assert response.status_code == 200 and response.json()["text"] == "READY", response.text
    assert app.state.local_failure is None and sum(r.method == "POST" for r in calls) == 1


def test_the_start_runs_the_pinned_probe_and_each_ask_reads_again(configured, monkeypatch):
    config, token, _, app, calls = configured
    machine = HardwareProbe(ARCHIVE).collect(preset="omen-8gb")
    looked = []
    monkeypatch.setattr(
        local_server.HardwareProbe, "collect_cpu", lambda self: (looked.append("pinned probe"), machine)[1]
    )
    monkeypatch.setattr(local_server, "read_host_capacity", lambda: (looked.append("direct"), machine)[1])

    def ask(client):
        # An Ask waits for resources until its deadline, and looks again every 0.2 seconds.
        payload = {"request_id": str(uuid4()), "project_id": str(config.project_id), "question": "Say READY"}
        payload["deadline_seconds"] = 1
        return client.post("/v1/ask", json=payload, headers={"Authorization": "Bearer " + token})

    with TestClient(app, base_url=config.origin) as client:
        assert looked == ["pinned probe"]
        assert ask(client).status_code == 200
        assert looked == ["pinned probe", "direct"]
        # A disk that fills up while the server runs refuses the next Ask with no model call.
        answered = len(calls)
        for volume in (config.model_cache, config.runtime_directory):
            with monkeypatch.context() as full:
                volumes_with_free_space(full, {volume: 1.0})
                refused = ask(client)
            assert (refused.status_code, refused.json()["code"]) == (503, "disk_pressure")
        assert looked.count("pinned probe") == 1 and len(calls) == answered


def test_required_ac_power_refuses_unknown_power_before_and_during_service(configured, monkeypatch):
    config, token, settings, previous, _ = configured
    previous.state.health.shutdown()
    strict = config.model_copy(update={"require_ac_power": True})
    desktop = HardwareProbe(ARCHIVE).collect(preset="omen-8gb").model_copy(update={"on_ac_power": None})
    pretend_hardware(monkeypatch, desktop)
    app = local_server.build_local_app(strict, settings, token)
    with pytest.raises(InferenceUnavailable, match="^power_unknown_ac_required$"), TestClient(app):
        pass
    assert app.state.local_failure == "power_unknown_ac_required"
    assert not hasattr(app.state.local_model, "started_fixture") and app.state.local_model.stopped_fixture
    # Observed mains power starts it; power that becomes unknown refuses the next Ask with no model call.
    app.state.health.shutdown()
    pretend_hardware(monkeypatch, desktop.model_copy(update={"on_ac_power": True}))
    app = local_server.build_local_app(strict, settings, token)
    mocked, calls = transport(valid_frames())
    app.state.ask_api.provider.transport = mocked
    with TestClient(app, base_url=strict.origin) as client:
        headers = {"Authorization": "Bearer " + token}
        assert client.get("/v1/local/status", headers=headers).json()["power_admission"] == "AC_REQUIRED"
        pretend_hardware(monkeypatch, desktop)
        payload = {"request_id": str(uuid4()), "project_id": str(strict.project_id), "question": "Say READY"}
        response = client.post("/v1/ask", json=payload, headers=headers)
        assert response.status_code == 503 and response.json()["code"] == "power_unknown_ac_required"
    assert not calls


@contextmanager
def real_http(configured):
    config, token, settings, app, _ = configured
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    # Rebuild at the actual private listener's origin; DB identity stays unchanged.
    config = config.model_copy(update={"bind_port": port})
    app.state.health.shutdown()
    app = local_server.build_local_app(config, settings, token)
    server = uvicorn.Server(local_server.server_config(app))
    worker = threading.Thread(target=server.run, kwargs={"sockets": [listener]})
    worker.start()
    try:
        deadline = time.monotonic() + 5
        while not server.started:
            assert worker.is_alive() and time.monotonic() < deadline, "fixture_server_not_started"
            time.sleep(0.02)
        yield app, config, port
    finally:
        server.should_exit = True
        worker.join(timeout=8)
        listener.close()
        assert not worker.is_alive() and app.state.local_model.stopped_fixture


def test_real_http_enforces_headers_and_slow_header_deadline(configured, monkeypatch):
    monkeypatch.setattr(LocalHttpProtocol, "header_deadline_seconds", 0.15)
    with real_http(configured) as (_, config, port):
        with httpx.Client(base_url=config.origin, trust_env=False, timeout=2) as client:
            assert client.get("/healthz").status_code == 200
            assert client.get("/healthz", headers={"Host": "attacker.invalid"}).status_code == 403
            assert client.get("/healthz?token=SYNTHETIC_PRIVATE").status_code == 400
            assert (
                client.post("/v1/ask", content="x" * 65537, headers={"Content-Type": "application/json"}).status_code
                == 413
            )
            assert client.get("/healthz", headers={"Origin": "http://attacker.invalid"}).status_code == 403
        with socket.create_connection(("127.0.0.1", port), timeout=2) as slow:
            slow.sendall(b"GET /healthz HTTP/1.1\r\nHost: ")
            assert slow.recv(1) == b""
        with socket.create_connection(("127.0.0.1", port), timeout=2) as keepalive:
            keepalive.sendall(f"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
            assert b"200 OK" in keepalive.recv(8192)
            keepalive.sendall(b"GET /healthz HTTP/1.1\r\nHost: ")
            # Drain first response body if TCP split it, then observe closed headers.
            while keepalive.recv(8192):
                pass


def test_a_question_that_nobody_waits_for_does_not_wait_for_room(configured):
    _, token, settings, _, _ = configured
    with real_http(configured) as (app, config, port), psycopg.connect(settings.database_url.get_secret_value()) as c:
        ask, looks = app.state.ask_api, []
        enough = ask.probe()

        def too_little():
            looks.append(True)
            return enough.model_copy(update={"ram_available_gib": 1.0})

        ask.probe = too_little
        body = {"request_id": str(uuid4()), "project_id": str(config.project_id), "question": "Say READY"}
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        headers = {"Content-Type": "application/json", "Authorization": "Bearer " + token}
        connection.request("POST", "/v1/ask", json.dumps(body), headers)
        deadline = time.monotonic() + 3
        while not looks:
            assert time.monotonic() < deadline
            time.sleep(0.02)
        connection.close()
        state = "QUEUED"
        while state not in {"CANCELLED", "UNAVAILABLE"}:
            assert time.monotonic() < deadline, state  # Without the look, it ends as UNAVAILABLE after five seconds.
            time.sleep(0.05)
            ((state,),) = c.execute("SELECT state FROM panestria.ask_request WHERE id=%s", (body["request_id"],))
            c.rollback()
        assert state == "CANCELLED"
        while ask.governor.status()["active"]:  # The app gives the place back a moment after it says so.
            assert time.monotonic() < deadline
            time.sleep(0.02)


def test_e2_the_model_and_its_requests_get_the_same_number_of_threads(tmp_path, monkeypatch):
    monkeypatch.setattr("panestria.inference.runtime.os.cpu_count", lambda: 10)
    config, _ = load_local_settings(configuration(tmp_path)[0])
    created = local_server.AskRuntime.create(config)
    assert created.model.threads == created.provider.threads == 5


@pytest.mark.parametrize("allow_battery", [False, True])
def test_e7_the_running_app_shares_its_model(configured, monkeypatch, allow_battery):
    """Up to the last word before the model: a program gets its turn, after the app's own look at the computer.

    These programs make plans and research, which never run on battery, also if Ask may.
    """
    config, token, settings, app, calls = configured
    if allow_battery:
        app.state.health.shutdown()
        app = local_server.build_local_app(config.model_copy(update={"allow_battery": True}), settings, token)
    plugged_in = HardwareProbe(ARCHIVE).collect(preset="omen-8gb").model_copy(update={"on_ac_power": True})
    pretend_hardware(monkeypatch, plugged_in)

    class Withdrawn(Exception):
        pass

    def withdrawn():
        raise Withdrawn

    with tempfile.TemporaryDirectory(prefix="pns-", dir="/tmp") as short:  # The name of a socket has to be short.
        directory = Path(short)
        monkeypatch.setattr(shared, "state_directory", lambda: directory)
        model = app.state.local_model
        model.primary = PrimaryLease(directory)
        start, stop = model.start, model.stop
        monkeypatch.setattr(model, "start", lambda: (model.primary.acquire(), start()))
        monkeypatch.setattr(model, "stop", lambda: (stop(), model.primary.release()))
        with TestClient(app, base_url=config.origin):
            with pytest.raises(Withdrawn):
                shared.generate_shared(provider_request(), withdrawn)
            pretend_hardware(monkeypatch, plugged_in.model_copy(update={"on_ac_power": False}))
            with pytest.raises(InferenceUnavailable, match="^battery_or_power_unknown$"):
                shared.generate_shared(provider_request(), withdrawn)
        assert not calls and shared.generate_shared(provider_request(), withdrawn) is None
