"""E2: the server chooses the model's CPU threads once, and every other part has to agree."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from uuid import uuid4

import httpx2 as httpx
import pytest
from pydantic import ValidationError

from model_manifest_support import model_manifest
from panestria.contracts.inference import InferenceRequest, InferenceUnavailable
from panestria.contracts.model_manifest import ModelManifest, model_threads
from panestria.execution import local_plan, research_synthesis
from panestria.inference import runtime, runtime_bridge
from panestria.inference.local import LocalProvider
from panestria.inference.runtime import MODEL, MODEL_DIGEST, ModelRuntime, threads_for
from panestria.resources.admission import Admission, admit
from panestria.resources.hardware import read_host_capacity
from panestria.resources.primary import PrimaryLease


@pytest.mark.parametrize(
    "cores,threads", [(None, 2), (1, 2), (4, 2), (5, 2), (6, 3), (8, 4), (11, 5), (12, 6), (24, 6), (128, 6)]
)
def test_e2_up_to_six_threads_and_at_most_half_of_the_cores(cores, threads):
    assert model_threads(cores) == threads
    host = read_host_capacity().model_copy(
        update={"logical_cores": cores, "ram_available_gib": 16.0, "disk_free_gib": 16.0, "on_ac_power": True}
    )
    enough = cores is not None and cores >= 4
    assert admit(host, gpu=False).decision == ("PERMIT" if enough else "UNAVAILABLE")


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
        provider.bind_manifest(model_manifest(), lambda: None)
    provider.bind_manifest(model_manifest().with_threads(4), lambda: None)


@pytest.mark.parametrize("threads", [0, 1, 7, 2.0, True, "2"])
def test_e2_a_runtime_refuses_any_other_number(tmp_path, threads):
    with pytest.raises(ValueError, match="invalid_model_threads"):
        ModelRuntime(tmp_path, tmp_path / "socket", threads=threads)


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
            for body in ({"prompt": "x"}, {"prompt": "x", "options": {}}, {"messages": []}):  # Ollama would choose.
                path = "/api/chat" if "messages" in body else "/api/generate"
                assert client.post(path, json={"model": MODEL, **body}).status_code == 400
            for twice in (
                '"options":{"num_thread":24},"options":{"num_thread":4}',
                '"options":{"num_thread":24,"num_thread":4}',
                '"options":{"num_thread":4,"Num_Thread":24}',
                '"options":{"num_thread":4},"prompt":"y"',
            ):
                text = f'{{"model":"{MODEL}","prompt":"x",{twice}}}'
                assert client.post("/api/generate", content=text).status_code == 400
            assert forwarded == []
            with pytest.raises(httpx.HTTPError):
                client.post("/api/generate", json={"model": MODEL, "prompt": "x", "options": {"num_thread": 4}})
        server.shutdown()
    assert forwarded == [4]


def test_e2_the_bridge_takes_the_number_that_it_was_started_with(monkeypatch):
    def not_here(*_: object, **__: object) -> None:
        raise OSError

    monkeypatch.setattr(runtime_bridge, "_THREADS", 2)
    monkeypatch.setattr(runtime_bridge.sys, "argv", ["bridge.py", "5"])
    monkeypatch.setattr(runtime_bridge.subprocess, "Popen", not_here)
    with pytest.raises(OSError):
        runtime_bridge.main()
    assert runtime_bridge._THREADS == 5


def test_e2_the_manifest_of_a_running_model_names_its_number(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "state_directory", lambda: tmp_path)
    monkeypatch.setattr(
        "panestria.inference.manifest.describe_cpu_model",
        lambda _, threads, _hashes: model_manifest().with_threads(threads),
    )
    model = ModelRuntime(tmp_path, tmp_path / "socket", threads=5)
    model.id, model.effective, model._started_with = "synthetic", {"synthetic": True}, runtime._engine_files()
    assert model.describe_manifest().threads == 5 == model.describe_manifest(json_output=True).threads
    model.gpu = True  # Questions use the card then, and plans still the processor.
    assert model.describe_manifest(json_output=True).threads == 5
    with pytest.raises(InferenceUnavailable, match="^model_manifest_runtime_unavailable$"):
        model.describe_manifest()


def test_e7_an_update_during_the_run_is_not_the_engine_that_runs(tmp_path, monkeypatch):
    """The container keeps the program it was started with. A manifest is made from the files of the computer."""
    monkeypatch.setattr(runtime, "state_directory", lambda: tmp_path)
    binary, libraries, bridge = tmp_path / "ollama", tmp_path / "lib", tmp_path / "bridge.py"
    (libraries / "runners").mkdir(parents=True)
    files = binary, libraries / "a.so", libraries / "runners/b.so", bridge
    for path in files:
        path.write_text("old")
    for name, path in (("OLLAMA_BINARY", binary), ("OLLAMA_LIBRARIES", libraries), ("BRIDGE", bridge)):
        monkeypatch.setattr(runtime, name, path)
    monkeypatch.setattr(
        "panestria.inference.manifest.describe_cpu_model",
        lambda _, threads, _hashes: model_manifest().with_threads(threads),
    )
    model = ModelRuntime(tmp_path, tmp_path / "socket", threads=5)
    model.id, model.effective = "synthetic", {"synthetic": True}
    for path in (*files, libraries / "new.so"):
        model._started_with = runtime._engine_files()
        assert model.describe_manifest().threads == 5
        (tmp_path / "update").write_text("new")
        (tmp_path / "update").replace(path)
        for refused in (model.describe_manifest, model.require_first_engine):
            with pytest.raises(InferenceUnavailable, match="^model_manifest_mismatch$"):
                refused()


def test_e2_a_request_names_the_number_of_the_running_model():
    sent = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": MODEL, "digest": MODEL_DIGEST}]})
        sent.append(json.loads(request.content)["options"]["num_thread"])
        return httpx.Response(503)

    provider = LocalProvider(Path("/synthetic"), threads=5, transport=httpx.MockTransport(answer))
    with pytest.raises(InferenceUnavailable, match="model_request_rejected"):
        provider.generate(inference_request())
    assert sent == [5]


def inference_request(**change):
    owner, project, request = (str(uuid4()) for _ in range(3))
    return InferenceRequest(
        owner_id=owner,
        project_id=project,
        request_id=request,
        trace_id=uuid4().hex,
        model_ref=MODEL,
        prompt="Synthetic",
        label="PUBLIC",
        **change,
    )


class Docker:
    """Stands for Docker. It reports the container that it was asked to make, but may change a part of it."""

    def __init__(self, model: ModelRuntime, change: dict[str, object]) -> None:
        self.model, self.change, self.started = model, change, False

    def __call__(self, args: list[str], **_: object) -> str:
        if args[0] == "create":
            self.create(args)
        elif args[0] == "inspect":
            return json.dumps([self.container])
        elif args[0] == "start":
            self.started = True
            self.model.socket_path.touch()
        return "" if args[0] == "ps" else "synthetic"

    def create(self, args: list[str]) -> None:
        pairs = list(zip(args, args[1:], strict=False))
        options = dict(pairs)
        self.cpus, self.command = options["--cpus"], args[args.index(runtime.IMAGE) + 1 :]
        mounts = [value.split(",") for name, value in pairs if name == "--mount"]
        self.container = {
            "Id": "synthetic",
            "Mounts": [
                {"Type": "bind", "Source": source[4:], "Destination": target[4:], "RW": not readonly}
                for _, source, target, *readonly in mounts
            ],
            "HostConfig": {
                **{"NetworkMode": "none", "ReadonlyRootfs": True, "Privileged": False, "PidsLimit": 128},
                **{"PortBindings": {}, "CapAdd": None, "CapDrop": ["ALL"]},
                **{"Memory": int(options["--memory"]), "MemorySwap": int(options["--memory-swap"])},
                "SecurityOpt": ["no-new-privileges=true"],
                "NanoCpus": self.change.get("NanoCpus", int(self.cpus) * 1_000_000_000),
            },
            "Config": {
                "User": options["--user"],
                "Labels": {"panestria.runtime": self.model.identity},
                "Cmd": self.change.get("Cmd", self.command),
            },
        }


@pytest.fixture
def startable(tmp_path, monkeypatch):
    """A model folder and an installation that pass the checks before the container is made."""
    models = tmp_path / "models"
    pinned = models / "manifests/registry.ollama.ai/library/qwen2.5/1.5b-instruct"
    pinned.parent.mkdir(parents=True)
    empty = {"digest": "sha256:" + hashlib.sha256(b"").hexdigest(), "size": 0}
    pinned.write_text(json.dumps({"config": empty, "layers": []}))
    (models / "blobs").mkdir()
    (models / "blobs" / empty["digest"].replace(":", "-")).touch()
    (tmp_path / "ollama").touch()
    monkeypatch.setattr(runtime, "MODEL_DIGEST", hashlib.sha256(pinned.read_bytes()).hexdigest())
    monkeypatch.setattr(runtime, "OLLAMA_BINARY", tmp_path / "ollama")
    (tmp_path / "libraries").mkdir()
    monkeypatch.setattr(runtime, "OLLAMA_LIBRARIES", tmp_path / "libraries")
    model = ModelRuntime(models, tmp_path / "socket", threads=5)
    model.primary = PrimaryLease(tmp_path / "primary")
    return model


@pytest.mark.requires_nonroot
@pytest.mark.parametrize(
    "change", [{}, {"NanoCpus": 6_000_000_000}, {"NanoCpus": 0}, {"Cmd": ["-I", "/runtime/bridge.py", "6"]}]
)
def test_e2_the_container_gets_the_number_and_the_start_checks_it(startable, tmp_path, monkeypatch, change):
    docker = Docker(startable, change)
    monkeypatch.setattr(startable, "_docker", docker)
    if change:
        with pytest.raises(InferenceUnavailable, match="model_profile_not_enforced"):
            startable.start()
    else:
        startable.start()
        startable.require_first_engine()  # It has noted the files that it starts with.
        (tmp_path / "libraries/libggml.so").touch()
        with pytest.raises(InferenceUnavailable, match="^model_manifest_mismatch$"):
            startable.require_first_engine()
    assert (docker.cpus, docker.command, docker.started) == ("5", ["-I", "/runtime/bridge.py", "5"], not change)


@pytest.mark.parametrize("pinned,expected", [(None, 6), (3, 3)])
@pytest.mark.parametrize("module", [local_plan, research_synthesis])
def test_e2_planning_and_research_use_the_pinned_number(tmp_path, monkeypatch, module, pinned, expected):
    manifest = None if pinned is None else model_manifest().with_threads(pinned).for_json_output()
    used = []

    class Model:
        socket_path = Path("/synthetic")

        def __init__(self, *_: object, threads: int, **__: object) -> None:
            used.append(threads)

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

        def describe_manifest(self, *, json_output: bool) -> ModelManifest | None:
            assert json_output
            return manifest

        def require_first_engine(self) -> None:
            used.append("engine")

    class Provider(LocalProvider):
        def __init__(self, socket_path: Path, *, threads: int, **options: object) -> None:
            super().__init__(socket_path, threads=threads, **options)  # Binding refuses a manifest with another number.
            used.append(threads)

        def generate(self, request: InferenceRequest) -> None:
            self._require_manifest(request)

    monkeypatch.setattr(runtime.os, "cpu_count", lambda: 24)
    monkeypatch.setattr(module, "ModelRuntime", Model)
    monkeypatch.setattr(module, "LocalProvider", Provider)
    monkeypatch.setattr(module, "admit", lambda *_, **__: Admission("PERMIT", ()))
    monkeypatch.setattr(module, "local_model_refusal", lambda: None)
    settings = SimpleNamespace(model_cache=tmp_path, runtime_directory=tmp_path / "run", model_manifest_file=None)
    request = inference_request(model_manifest_sha256=manifest and manifest.sha256())
    if module is local_plan:
        (tmp_path / "run").mkdir(mode=0o700)
        monkeypatch.setattr(local_plan, "expected_plan_manifest", lambda _settings: None)
        local_plan.LocalPlanModel(settings, manifest=manifest).generate(request)
    else:
        research_synthesis.LocalDraftModel(settings, lambda: None, manifest=manifest).generate(request)
    assert used == [expected, expected, *(["engine"] if pinned else [])]


@pytest.mark.parametrize("module", [local_plan, research_synthesis])
def test_a_computer_that_is_too_small_gives_its_own_reason(monkeypatch, module):
    """Not "too little free memory", which closing programs could never change there."""
    monkeypatch.setattr(module, "local_model_refusal", lambda: "computer_too_small_for_model")
    monkeypatch.setattr(module, "HardwareProbe", lambda _: pytest.fail("The computer was measured"))
    settings = SimpleNamespace(model_manifest_file=None)
    if module is local_plan:
        monkeypatch.setattr(local_plan, "expected_plan_manifest", lambda _settings: None)
        model = local_plan.LocalPlanModel(settings)
    else:
        model = research_synthesis.LocalDraftModel(settings, lambda: None)
    with pytest.raises(InferenceUnavailable, match="^computer_too_small_for_model$"):
        model.generate(inference_request())
