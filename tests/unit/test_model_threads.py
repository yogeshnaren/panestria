"""E2: the server chooses the model's CPU threads once, and every other part has to agree."""

from __future__ import annotations

import json
from pathlib import Path
from threading import Thread

import httpx2 as httpx
import pytest
from pydantic import ValidationError

from model_manifest_support import model_manifest
from panestria.api import local_server
from panestria.contracts.inference import InferenceUnavailable
from panestria.contracts.model_manifest import ModelManifest, model_threads
from panestria.inference import runtime, runtime_bridge
from panestria.inference.local import LocalProvider
from panestria.inference.runtime import MODEL, ModelRuntime, threads_for
from panestria.resources.admission import admit
from panestria.resources.hardware import read_host_capacity


@pytest.mark.parametrize(
    "cores,threads", [(None, 2), (1, 2), (4, 2), (5, 2), (6, 3), (8, 4), (11, 5), (12, 6), (24, 6), (128, 6)]
)
def test_e2_up_to_six_threads_and_at_most_half_of_the_cores(cores, threads):
    assert model_threads(cores) == threads
    host = read_host_capacity().model_copy(
        update={"logical_cores": cores, "ram_available_gib": 16.0, "disk_free_gib": 16.0, "on_ac_power": True}
    )
    decision = admit(host, gpu=False)
    if cores is None or cores < 4:
        assert decision.decision == "UNAVAILABLE"
    else:
        assert (decision.decision, decision.cpu_limit) == ("PERMIT", threads)


def test_e2_a_record_names_the_real_threads_and_older_records_stay_the_same():
    old = model_manifest()
    assert old.threads == 2 and old.with_threads(2) == old
    # Computed with the code before this change. Stored Asks refer to such hashes.
    assert old.sha256() == "865f6b30472507688fac50a916fea69720130883275a357e9465abc8f259fb90"
    assert ModelManifest.model_validate_json(old.model_dump_json()) == old
    for threads in range(3, 7):
        new = old.with_threads(threads)
        assert new.threads == threads and f"_{threads}CPU_" in new.capacity_ref
        assert new.sha256() != old.sha256() and new.context_compatible(old)
        assert new.for_json_output().threads == threads
        with pytest.raises(ValidationError, match="model_manifest_threads_inconsistent"):
            ModelManifest.model_validate({**old.model_dump(), "generation": new.generation})
    for threads in (1, 7):
        with pytest.raises(ValidationError):
            old.with_threads(threads)


def test_e2_a_pinned_number_is_kept_unless_this_machine_has_too_few_cores(monkeypatch):
    monkeypatch.setattr(runtime.os, "cpu_count", lambda: 8)
    assert threads_for() == 4
    assert threads_for(model_manifest()) == 2 and threads_for(model_manifest().with_threads(4)) == 4
    with pytest.raises(InferenceUnavailable, match="model_manifest_not_supported"):
        threads_for(model_manifest().with_threads(5))
    provider = LocalProvider(Path("/synthetic"), threads=4)
    with pytest.raises(InferenceUnavailable, match="model_manifest_not_supported"):
        provider.bind_manifest(model_manifest())
    provider.bind_manifest(model_manifest().with_threads(4))


@pytest.mark.parametrize("threads", [0, 1, 7, 2.0, True, "2"])
def test_e2_a_runtime_refuses_any_other_number(tmp_path, threads):
    with pytest.raises(ValueError, match="invalid_model_threads"):
        ModelRuntime(tmp_path, tmp_path / "socket", threads=threads)


def test_e2_the_server_gives_its_model_and_its_requests_the_same_number(tmp_path, monkeypatch):
    from test_local_server import configuration

    from panestria.config_local import load_local_settings

    monkeypatch.setattr(runtime.os, "cpu_count", lambda: 10)
    config, _ = load_local_settings(configuration(tmp_path)[0])
    created = local_server.AskRuntime.create(config)
    assert created.model.threads == created.provider.threads == 5


def test_e2_the_bridge_refuses_a_request_with_another_number(tmp_path, monkeypatch):
    """A request cannot choose its threads: the program next to the model compares them with its own number."""
    forwarded = []

    class Upstream:
        def __init__(self, *_, **__):
            pass

        def request(self, _method, _path, body, headers):
            forwarded.append(json.loads(body)["options"]["num_thread"])
            raise OSError  # There is no model here.

        def close(self):
            pass

    monkeypatch.setattr(runtime_bridge.http.client, "HTTPConnection", Upstream)
    monkeypatch.setattr(runtime_bridge, "_THREADS", 4)
    path = str(tmp_path / "bridge.sock")
    with runtime_bridge.Server(path, runtime_bridge.Handler) as server:
        Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        with httpx.Client(transport=httpx.HTTPTransport(uds=path), base_url="http://model", trust_env=False) as client:
            for threads in (2, 3, 5, 6, 24, "4"):
                body = {"model": MODEL, "prompt": "x", "options": {"num_thread": threads}}
                assert client.post("/api/generate", json=body).status_code == 400
            assert forwarded == []
            with pytest.raises(httpx.HTTPError):
                client.post("/api/generate", json={"model": MODEL, "prompt": "x", "options": {"num_thread": 4}})
        server.shutdown()
    assert forwarded == [4]
