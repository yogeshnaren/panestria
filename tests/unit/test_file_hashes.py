"""E6: when a remembered hash of a model file is used, and when the file is read again."""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

import pytest

from panestria import file_reading
from panestria.contracts.inference import InferenceUnavailable
from panestria.inference import file_hashes, runtime
from panestria.inference.file_hashes import RECORD, FileHashes


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The names of the files that were really read."""
    found: list[str] = []
    shipped = hashlib.file_digest

    def watched(stream, name):
        found.append(Path(os.readlink(f"/proc/self/fd/{stream.fileno()}")).name)
        return shipped(stream, name)

    monkeypatch.setattr(file_hashes.hashlib, "file_digest", watched)
    return found


@pytest.fixture
def model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A file that did not change lately, and the private folder beside it."""
    path = tmp_path / "blob"
    path.write_bytes(b"weights")
    (tmp_path / "state").mkdir(mode=0o700)
    monkeypatch.setattr(file_reading, "SETTLED_SECONDS", -60.0)
    monkeypatch.setattr(file_reading, "_on_a_disk", lambda _: True)  # The folder for tests may be in memory.
    return path


def sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def start(model: Path) -> str:
    """What a new program does."""
    hashes = FileHashes(model.parent / "state")
    found = hashes.of(model)
    hashes.save()
    return found


def test_the_next_program_does_not_read_the_file_again(model: Path, reads: list[str]) -> None:
    assert start(model) == start(model) == start(model) == sha(b"weights")
    assert reads == ["blob"]
    assert [path.name for path in (model.parent / "state").iterdir()] == [RECORD]
    assert (model.parent / "state" / RECORD).stat().st_mode & 0o777 == 0o600


def _wait_for_the_next_tick(path: Path) -> None:
    """Until a change gets another ctime. The tests switch off the product's rule for changes within one tick."""
    probe = path.with_name(path.name + "-probe")
    while not probe.exists() or probe.stat().st_ctime_ns <= path.stat().st_ctime_ns:
        probe.touch()
    probe.unlink()


def _same_size_and_time(model: Path) -> None:
    _wait_for_the_next_tick(model)
    info = model.stat()
    model.write_bytes(b"WEIGHTS")
    os.utime(model, ns=(info.st_atime_ns, info.st_mtime_ns))


def _another_file(model: Path) -> None:
    info = model.stat()
    other = model.with_name("other")
    other.write_bytes(b"WEIGHTS")
    os.utime(other, ns=(info.st_atime_ns, info.st_mtime_ns))
    other.rename(model)


def _a_link(model: Path) -> None:
    other = model.with_name("other")
    other.write_bytes(b"WEIGHTS")
    model.unlink()
    model.symlink_to(other)


@pytest.mark.parametrize("change", [_same_size_and_time, _another_file, _a_link])
def test_every_change_is_noticed(model: Path, reads: list[str], change) -> None:
    start(model)
    change(model)
    assert start(model) == sha(b"WEIGHTS") and len(reads) == 2
    assert start(model) == sha(b"WEIGHTS") and len(reads) == 2


def test_a_file_that_has_just_changed_is_not_remembered(
    model: Path, reads: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(file_reading, "SETTLED_SECONDS", 3600.0)
    model.write_bytes(b"new")
    assert start(model) == start(model) == sha(b"new")
    assert len(reads) == 2


def test_a_file_that_somebody_can_still_write_is_not_remembered(model: Path, reads: list[str]) -> None:
    with model.open("r+b"):
        assert start(model) == start(model) == sha(b"weights")
    assert len(reads) == 2


def test_a_file_that_is_not_yet_on_the_disk_is_not_remembered(
    model: Path, reads: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a power loss it could have the same size and times, and zeros inside."""
    written = []

    def fails(descriptor: int) -> None:
        written.append(Path(os.readlink(f"/proc/self/fd/{descriptor}")).name)
        raise OSError("the disk is gone")

    monkeypatch.setattr(file_hashes.os, "fsync", fails)
    assert start(model) == start(model) == sha(b"weights")
    assert reads == written == ["blob", "blob"]


def test_a_program_that_asked_for_no_hash_leaves_the_record_as_it_is(model: Path) -> None:
    start(model)
    record = model.parent / "state" / RECORD
    before = record.read_bytes()
    FileHashes(model.parent / "state").save()
    assert record.read_bytes() == before and sha(b"weights").encode() in before


def test_a_change_while_it_is_read_is_not_remembered(model: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shipped = hashlib.file_digest

    def during(stream, name):
        found = shipped(stream, name)
        _wait_for_the_next_tick(model)
        model.write_bytes(b"later!!")
        return found

    monkeypatch.setattr(file_hashes.hashlib, "file_digest", during)
    assert start(model) == sha(b"weights")
    monkeypatch.setattr(file_hashes.hashlib, "file_digest", shipped)
    assert start(model) == sha(b"later!!")


@pytest.mark.parametrize("days", [8, -1])
def test_after_a_week_or_with_a_clock_that_was_wrong_everything_is_read_again(
    model: Path, reads: list[str], monkeypatch: pytest.MonkeyPatch, days: int
) -> None:
    start(model)
    now = time.time() + days * 24 * 3600
    monkeypatch.setattr(file_hashes.time, "time", lambda: now)
    start(model)
    assert len(reads) == 2


def _open_to_others(record: Path) -> None:
    record.chmod(0o640)


def _a_link_elsewhere(record: Path) -> None:
    record.rename(record.with_name("moved"))
    record.symlink_to("moved")


def _damaged(record: Path) -> None:
    record.write_text(record.read_text()[:-5])


def _of_another_version(record: Path) -> None:
    record.write_text(json.dumps({**json.loads(record.read_text()), "schema_version": 2}))


def _with_something_that_is_no_hash(record: Path) -> None:
    body = json.loads(record.read_text())
    next(iter(body["files"].values()))["sha256"] = "x"
    record.write_text(json.dumps(body))


def _a_pipe(record: Path) -> None:
    record.unlink()
    os.mkfifo(record, 0o600)


@pytest.mark.parametrize(
    "change",
    [
        _open_to_others,
        _a_link_elsewhere,
        _a_pipe,
        _damaged,
        _of_another_version,
        _with_something_that_is_no_hash,
        Path.unlink,
    ],
)
def test_a_record_that_is_not_as_expected_is_ignored_and_replaced(model: Path, reads: list[str], change) -> None:
    start(model)
    change(model.parent / "state" / RECORD)
    assert start(model) == sha(b"weights") and len(reads) == 2
    assert start(model) == sha(b"weights") and len(reads) == 2
    assert not (model.parent / "state" / RECORD).is_symlink()


def test_a_record_that_cannot_be_replaced_leaves_nothing_behind(model: Path, reads: list[str]) -> None:
    (model.parent / "state" / RECORD).mkdir()
    opened = len(os.listdir("/proc/self/fd"))
    assert start(model) == start(model) == sha(b"weights") and len(reads) == 2
    assert [path.name for path in (model.parent / "state").iterdir()] == [RECORD]
    assert len(os.listdir("/proc/self/fd")) == opened


def test_a_folder_that_cannot_be_written_only_costs_time(model: Path, reads: list[str]) -> None:
    state = model.parent / "state"
    state.chmod(0o500)
    try:
        assert start(model) == start(model) == sha(b"weights")
    finally:
        state.chmod(0o700)
    assert len(reads) == 2 and not list(state.iterdir())


def test_files_that_nobody_asks_for_leave_the_record(model: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old = model.with_name("old")
    old.write_bytes(b"old")
    began = time.time()
    monkeypatch.setattr(file_hashes.time, "time", lambda: began)
    start(old)
    monkeypatch.setattr(file_hashes.time, "time", lambda: began + 8 * 24 * 3600)
    start(model)
    assert list(json.loads((model.parent / "state" / RECORD).read_text())["files"]) == [str(model)]


def test_the_model_is_still_refused_when_one_of_its_files_differs(
    model: Path, reads: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pinned hash decides, whether the file's hash is remembered or not."""
    models, content = model.parent / "models", b"weights"
    manifest = models / "manifests/registry.ollama.ai/library/qwen2.5/1.5b-instruct"
    blob = models / "blobs" / f"sha256-{sha(content)}"
    for path in (manifest, blob):
        path.parent.mkdir(parents=True)
    blob.write_bytes(content)
    manifest.write_text(json.dumps({"config": {"digest": f"sha256:{sha(content)}", "size": 7}, "layers": []}))
    monkeypatch.setattr(runtime, "MODEL_DIGEST", sha(manifest.read_bytes()))
    monkeypatch.setattr(runtime, "state_directory", lambda: model.parent / "state")

    def docker(_self: object, arguments: list[str]) -> str:
        if arguments[0] == "ps":
            return ""
        raise InferenceUnavailable("files_accepted")

    monkeypatch.setattr(runtime.ModelRuntime, "_docker", docker)

    def refusal() -> str:
        with pytest.raises(InferenceUnavailable) as raised:
            runtime.ModelRuntime(models, model.parent / "socket", threads=2).start()
        return raised.value.code

    # Without an installed Ollama, as in CI, it ends one step earlier.
    accepted = {"files_accepted", "ollama_installation_missing"}
    assert refusal() in accepted and refusal() in accepted
    assert reads == [blob.name]
    _same_size_and_time(blob)
    assert refusal() == refusal() == "model_blob_invalid"


def test_a_pinned_model_is_described_from_all_its_files_and_the_next_program_reads_none_again(
    model: Path, reads: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The model's files and those of Ollama, also behind the links with which it is installed."""
    base = model.parent
    config = json.dumps({"file_type": "Q4_K_M"}).encode()
    parts = {name: sha(name.encode()) for name in ("model", "template", "system", "license")}
    blob = base / "blobs" / f"sha256-{sha(config)}"
    manifest = base / "manifests/registry.ollama.ai/library/qwen2.5/1.5b-instruct"
    for path in (blob, manifest, base / "real/a.so", base / "lib/ollama/b.so"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(path.name)
    blob.write_bytes(config)
    (base / "lib/ollama/a.so").symlink_to(base / "real/a.so")
    (base / "real/ollama").write_text("program")
    (base / "ollama").symlink_to(base / "real/ollama")
    layers = [{"mediaType": f"application/vnd.ollama.image.{n}", "digest": f"sha256:{h}"} for n, h in parts.items()]
    manifest.write_text(json.dumps({"config": {"digest": f"sha256:{sha(config)}"}, "layers": layers}))
    monkeypatch.setattr("panestria.inference.manifest.MODEL_DIGEST", sha(manifest.read_bytes()))
    monkeypatch.setattr(runtime, "OLLAMA_BINARY", base / "ollama")
    monkeypatch.setattr(runtime, "OLLAMA_LIBRARIES", base / "lib/ollama")
    monkeypatch.setattr(runtime, "BRIDGE", model)
    monkeypatch.setattr(runtime, "state_directory", lambda: base / "state")

    def describe():
        started = runtime.ModelRuntime(base, base / "socket", threads=2)
        started.id, started.effective, started._started_with = "synthetic", {"synthetic": True}, runtime._engine_files()
        return started.describe_manifest()

    first = describe()
    libraries = b"".join(name + b"\0" + sha(name).encode() for name in (b"a.so", b"b.so"))
    assert first.engine_sha256 == sha(b"program") and first.bridge_sha256 == sha(b"weights")
    assert first.libraries_sha256 == sha(libraries) and first.weights_sha256 == parts["model"]
    assert sorted(reads) == sorted([blob.name, "a.so", "b.so", "ollama", "blob"])
    reads.clear()
    assert describe() == first and reads == []
    (base / "real/a.so").write_text("another")
    assert describe().libraries_sha256 != first.libraries_sha256 and reads == ["a.so"]
    blob.write_bytes(b"{}")
    with pytest.raises(InferenceUnavailable, match="^model_manifest_unavailable$"):
        describe()
