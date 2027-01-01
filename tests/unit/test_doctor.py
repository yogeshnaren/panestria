"""`panestria doctor` finds each problem, says what to do, and answers in time. Docker is a small script here."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from typer.testing import CliRunner

from panestria import installation
from panestria.brokers.harness.event_parser import CLAUDE_VERSION
from panestria.cli import setup
from panestria.cli.main import app
from panestria.config_local import LocalApplicationRejected, LocalApplicationSettings, load_local_settings
from panestria.contracts.hardware import HostCapacity
from panestria.inference import runtime
from panestria.ops import database, doctor
from panestria.ops.doctor import Check, examine
from panestria.ops.folder import Folder, SetupStopped
from panestria.resources import admission
from panestria.resources.primary import PrimaryLease
from panestria.resources.storage import Capacity
from panestria.sandbox import images

ROOT = Path(__file__).resolve().parents[2]
PASSWORD = "synthetic-password-of-a-test"


def look(name: str) -> Check:
    (check,) = examine([entry for entry in doctor.EVERYTHING if entry[0] == name])
    return check


def docker_info(**changed: object) -> dict[str, object]:
    usual = {"ServerVersion": "29.1.3", "KernelVersion": platform.release(), "SecurityOptions": ["name=seccomp"],
             "DockerRootDir": "/var/lib/docker"}  # fmt: skip
    return {**usual, **changed}


@pytest.fixture
def programs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The only folder with programs, apart from those of the system. It has a working Docker."""
    folder = tmp_path / "bin"
    folder.mkdir()
    monkeypatch.setenv("PATH", f"{folder}:/usr/bin:/bin")
    fake_docker(folder, f"echo {shlex.quote(json.dumps(docker_info()))}")
    return folder


def fake_docker(folder: Path, info: str, inspect: str = "exit 0") -> None:
    script = f'#!/bin/sh\nif [ "$1" = info ]; then\n{info}\nelse\n{inspect}\nfi\n'
    (folder / "docker").write_text(script)
    (folder / "docker").chmod(0o755)


@pytest.fixture(autouse=True)
def large_enough(monkeypatch: pytest.MonkeyPatch) -> None:
    """For the local model, whatever computer runs these tests."""
    monkeypatch.setattr(doctor, "local_model_refusal", lambda: None)


def make_too_small(monkeypatch: pytest.MonkeyPatch, cores: int = 2, whole: float = 15.6) -> None:
    monkeypatch.setattr(doctor, "whole_memory_gib", lambda: whole)
    monkeypatch.setattr(
        doctor, "local_model_refusal", lambda: "too_small" if admission.too_small_for_model(cores, whole) else None
    )


@pytest.fixture
def installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LocalApplicationSettings:
    """A complete installation with a very small model, for which nothing runs."""
    home = tmp_path / "home"
    local, models = home / "local", home / "models"
    local.mkdir(mode=0o700, parents=True)
    home.chmod(0o700)
    (models / "blobs").mkdir(parents=True)
    parts = [b"settings", b"weights " * 1000]
    for part in parts:
        (models / "blobs" / f"sha256-{hashlib.sha256(part).hexdigest()}").write_bytes(part)
    config, layer = ({"digest": f"sha256:{hashlib.sha256(p).hexdigest()}", "size": len(p)} for p in parts)
    manifest = json.dumps({"config": config, "layers": [layer]}).encode()
    (models / runtime.MODEL_MANIFEST).parent.mkdir(parents=True)
    (models / runtime.MODEL_MANIFEST).write_bytes(manifest)
    monkeypatch.setattr(runtime, "MODEL_DIGEST", hashlib.sha256(manifest).hexdigest())
    settings = LocalApplicationSettings(
        schema_version=1,
        owner_id=uuid4(),
        project_id=uuid4(),
        bind_port=free_port(),
        token_file=local / "local.token",
        model_cache=models,
        runtime_directory=local / "runtime",
    )
    for path, content in (
        (local / "local.token", "synthetic-loopback-token-not-an-api-key"),
        (local / "local.json", settings.model_dump_json()),
        (home / "database.url", f"postgresql://someone:{PASSWORD}@127.0.0.1:1/nothing"),
    ):
        path.write_text(content)
        path.chmod(0o600)
    monkeypatch.setenv("PANESTRIA_HOME", str(home))
    monkeypatch.setattr(doctor, "state_directory", lambda: tmp_path / "state")
    return settings


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def test_the_database_image_is_the_one_of_the_compose_file() -> None:
    assert re.findall(r"image: (\S+)", (ROOT / "compose.yaml").read_text()) == [database.IMAGE]


def test_a_working_docker(programs: Path) -> None:
    check = look("docker")
    assert check.status == "OK" and "as powerful as root" in check.found
    assert look("images").status == "OK"


@pytest.mark.parametrize(
    ("info", "found", "advice"),
    [
        ("echo 'permission denied while trying to connect' >&2; exit 1", "may not use", "usermod -aG docker"),
        ("echo 'Cannot connect to the Docker daemon' >&2; exit 1", "does not run", "systemctl enable --now docker"),
        (docker_info(ServerVersion=""), "does not run", "systemctl enable --now docker"),
        (docker_info(ServerVersion="20.10.24"), "too old", "docs.docker.com/engine/install"),
        (docker_info(SecurityOptions=["name=seccomp", "name=rootless"]), "rootless", "docker context use"),
        (docker_info(KernelVersion="6.6.0-linuxkit"), "virtual machine", "docker context use"),
    ],
)
def test_a_docker_that_cannot_be_used(programs: Path, info: object, found: str, advice: str) -> None:
    fake_docker(programs, info if isinstance(info, str) else f"echo {shlex.quote(json.dumps(info))}")
    check = look("docker")
    assert check.status == "PROBLEM" and found in check.found and advice in check.advice


def test_without_docker(programs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (programs / "docker").unlink()
    monkeypatch.setenv("PATH", str(programs))
    assert "get.docker.com" in look("docker").advice and look("images").status == "PROBLEM"


def test_the_oldest_docker_that_works(programs: Path) -> None:
    fake_docker(programs, f"echo {shlex.quote(json.dumps(docker_info(ServerVersion='25.0.0')))}")
    assert look("docker").status == "OK"


def test_missing_images(programs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_docker(programs, "exit 1", 'case "$*" in *postgres*) echo "Error: No such image" >&2; exit 1;; esac')
    assert doctor.missing_images() == [database.IMAGE]
    monkeypatch.delenv(installation.DATABASE_URL, raising=False)
    assert "postgres" in look("images").found and "panestria setup" in look("images").advice
    # Somebody with an own database does not need ours.
    monkeypatch.setenv(installation.DATABASE_URL, "postgresql://their:own-database@127.0.0.1/one")
    assert look("images").status == "OK"
    # A Docker that is stopped does not know which images it has.
    fake_docker(programs, "exit 1", "echo 'Cannot connect to the Docker daemon' >&2; exit 1")
    assert "Not known" in look("images").found and "First repair Docker" in look("images").advice


def test_setup_waits_longer_for_docker_than_a_check(
    programs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A busy computer can need longer for an answer. It is no reason to give up."""
    assert setup.DOCKER_SECONDS >= 60 <= images.INSPECT_TIMEOUT_SECONDS
    monkeypatch.setattr(doctor, "ANSWER_SECONDS", 0.3)
    info = json.dumps(docker_info(DockerRootDir=str(tmp_path)))
    fake_docker(programs, f"sleep 0.7; echo {shlex.quote(info)}", "sleep 0.7")
    checks = [entry for entry in doctor.EVERYTHING if entry[0] == "docker"]
    assert examine(checks)[0].found == doctor.NO_ANSWER
    setup._require_no_problem(checks)
    assert "Docker does not answer yet" in capsys.readouterr().err
    other = doctor.Check("other", "PROBLEM", "Something else is wrong", "Repair it.")
    with pytest.raises(SetupStopped, match="computer_not_ready") as stopped:  # Only Docker is asked again.
        setup._require_no_problem([*checks, ("other", lambda: other)])
    assert stopped.value.found == "other: Something else is wrong"
    assert setup._missing_images(True) == []
    assert "Looking for the images." in capsys.readouterr().err
    setup._agree(Folder(tmp_path), [], [], yes=True, backup=1)
    monkeypatch.setattr(setup, "DOCKER_SECONDS", 0.3)
    with pytest.raises(SetupStopped, match="computer_not_ready"):
        setup._require_no_problem(checks)
    for ask in (lambda: setup._missing_images(True), lambda: setup._agree(Folder(tmp_path), [], [], True, 1)):
        with pytest.raises(SetupStopped, match="docker_unavailable") as stopped:
            ask()
        assert stopped.value.found == doctor.NO_ANSWER
    fake_docker(programs, "true")
    with pytest.raises(SetupStopped, match="docker_unavailable") as stopped:
        setup._agree(Folder(tmp_path), [], [], yes=True, backup=1)
    assert "cannot be read" in stopped.value.found


def test_setup_counts_the_space_that_the_images_need(
    programs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_docker(programs, "echo " + shlex.quote(json.dumps(docker_info(DockerRootDir=str(tmp_path)))))
    needs: list[tuple[Path, int]] = []
    monkeypatch.setattr(doctor, "disk_problem", lambda found: needs.extend(found) or ("Too little", "Make room."))
    with pytest.raises(SetupStopped, match="disk_space_required"):
        setup._agree(Folder(tmp_path / "own"), list(doctor.IMAGE_BYTES), [], yes=True)
    assert [need for folder, need in needs if folder == tmp_path] == list(doctor.IMAGE_BYTES.values())


def test_the_docker_of_a_snap(programs: Path) -> None:
    """It may read only home folders, and Ollama is elsewhere."""
    info = docker_info(DockerRootDir="/var/snap/docker/common/var-lib-docker")
    fake_docker(programs, f"echo {shlex.quote(json.dumps(info))}")
    assert look("docker").status == "PROBLEM" and "snap" in look("docker").found


def test_a_variable_that_names_another_docker(programs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`docker context use` has no effect while it is set."""
    info = docker_info(SecurityOptions=["name=rootless"])
    fake_docker(programs, f"echo {shlex.quote(json.dumps(info))}")
    monkeypatch.setenv("DOCKER_HOST", "unix:///run/user/1000/docker.sock")
    assert "`unset DOCKER_HOST`" in look("docker").advice and "context use" not in look("docker").advice
    monkeypatch.delenv("DOCKER_HOST")
    assert "context use default" in look("docker").advice


@pytest.mark.parametrize("answer", ["echo Cannot connect >&2; exit 1", "echo permission denied >&2; exit 1", "sleep 9"])
def test_a_variable_that_names_a_docker_that_does_not_answer(
    programs: Path, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    """Nothing is wrong with the Docker of this computer."""
    monkeypatch.setattr(doctor, "ANSWER_SECONDS", 0.3)
    fake_docker(programs, answer)
    assert "sudo" in look("docker").advice
    monkeypatch.setenv("DOCKER_CONTEXT", "old")
    assert look("docker").status == "PROBLEM" and look("docker").advice.startswith("Run `unset DOCKER_CONTEXT`")


def test_ollama(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "OLLAMA_BINARY", tmp_path / "ollama")
    monkeypatch.setattr(runtime, "OLLAMA_LIBRARIES", tmp_path / "lib")
    (tmp_path / "ollama").write_text("")
    assert look("ollama").status == "PROBLEM" and "ollama.com/install.sh" in look("ollama").advice
    (tmp_path / "lib").mkdir()
    assert look("ollama").status == "OK" and "unknown version" in look("ollama").found  # It cannot be started.
    for version in (doctor.OLLAMA_VERSION, "0.12.3-rc1"):
        script = f"#!/bin/sh\necho could not connect to $OLLAMA_HOST >&2\necho 'Warning: client version is {version}'\n"
        (tmp_path / "ollama").write_text(script)
        (tmp_path / "ollama").chmod(0o755)
        check = look("ollama")
        assert check.status == "OK" and f"Ollama {version} in" in check.found
        assert ("is tested with" in check.found) == (version != doctor.OLLAMA_VERSION)


def test_the_model(installed: LocalApplicationSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert look("model").status == "OK" and not (tmp_path / "state").exists()  # It leaves no record.
    weights = max((installed.model_cache / "blobs").iterdir(), key=lambda path: path.stat().st_size)
    whole = weights.read_bytes()
    weights.write_bytes(b"W" + whole[1:])
    assert look("model").status == "PROBLEM" and "damaged" in look("model").found
    weights.write_bytes(whole[1:])
    assert "not complete" in look("model").found and "panestria model pull" in look("model").advice
    weights.write_bytes(whole)
    (installed.model_cache / "notes.txt").write_text("")
    assert "more than the model" in look("model").found


def test_a_slow_disk_is_no_problem(installed: LocalApplicationSettings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "ALL_SECONDS", 2.2)
    monkeypatch.setattr(doctor.FileHashes, "of", lambda *_: time.sleep(5))
    check = look("model")
    assert check.status == "OK" and "when it starts" in check.found


@pytest.mark.parametrize(
    ("name", "observed", "enough"),
    [
        ("memory", {"ram_available_gib": 4.4}, False),
        ("memory", {"ram_available_gib": 4.5}, True),  # The number in the advice.
        ("memory", {"ram_available_gib": None}, False),
        ("processor", {"logical_cores": 3}, False),
        ("processor", {"logical_cores": 4}, True),
        ("power", {"on_ac_power": False}, False),
        ("power", {"on_ac_power": None}, True),
    ],
)
def test_the_rules_of_the_admission(
    monkeypatch: pytest.MonkeyPatch, name: str, observed: dict[str, float | None], enough: bool
) -> None:
    good = {"logical_cores": 8, "ram_available_gib": 16.0, "on_ac_power": True}
    monkeypatch.setattr(doctor, "read_host_capacity", lambda: HostCapacity(**{**good, **observed}))
    check = look(name)
    assert (check.status == "OK") is enough and bool(check.advice) is not enough
    if name != "processor" and not enough and None not in observed.values():
        assert "refuses each question" in check.found  # The server starts, as resources.admission says.
    # The others see no problem in what is not theirs.
    assert all(look(other).status == "OK" for other in {"memory", "processor", "power"} - {name})


@pytest.mark.parametrize("cores,whole,named", [(2, 15.6, "processor"), (8, 3.8, "memory"), (2, 3.8, "processor")])
def test_a_computer_that_is_too_small_for_the_model(
    installed: LocalApplicationSettings, programs: Path, monkeypatch: pytest.MonkeyPatch,
    cores: int, whole: float, named: str,
) -> None:  # fmt: skip
    """Panestria runs there without the model. So nothing that only the model needs is a problem."""
    observed = HostCapacity(logical_cores=cores, ram_available_gib=1.0, on_ac_power=False)
    monkeypatch.setattr(doctor, "read_host_capacity", lambda: observed)
    make_too_small(monkeypatch, cores, whole)
    monkeypatch.setattr(runtime, "OLLAMA_BINARY", installed.model_cache / "no-ollama")
    for file in [path for path in installed.model_cache.rglob("*") if path.is_file()]:
        file.unlink()
    monkeypatch.setattr(doctor, "capacity", lambda _: Capacity("OBSERVED", available_bytes=2 * 1024**3))
    small = look(named)
    assert small.status == "OPTIONAL" and "runs without it" in small.found and "Ask" in small.advice
    for name in ("ollama", "model", "start", "power"):
        assert look(name) == Check(name, "OK", "Not needed without the local model")
    assert look("disk").status == look("files").status == "OK"
    command = [entry for entry in doctor.EVERYTHING if entry[0] in ("processor", "memory", "model", "power")]
    monkeypatch.setattr("panestria.cli.doctor.examine", lambda: examine(command))
    result = CliRunner().invoke(app, ["doctor"])
    assert result.exit_code == 0 and "Panestria can run here, without Ask." in result.output
    body = json.loads(CliRunner().invoke(app, ["doctor", "--json"]).output)
    assert body["ask_can_run"] is False and not [c for c in body["checks"] if c["status"] == "PROBLEM"]


@pytest.mark.parametrize("outside,linked", [(False, False), (True, False), (False, True)])
def test_the_folder_of_the_model_on_a_computer_that_is_too_small(
    installed: LocalApplicationSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outside: bool, linked: bool
) -> None:
    """The server needs it there too. So doctor and the settings have to agree, and setup must not end in a circle."""
    make_too_small(monkeypatch)
    file, own = installation.settings_file(), installed.model_cache
    models = tmp_path / "disk/models" if outside else own
    if outside:
        models.parent.mkdir()
        own.rename(models)
        file.write_text(installed.model_copy(update={"model_cache": models}).model_dump_json())
    if linked:  # Setup writes the real path into the settings.
        (tmp_path / "link").symlink_to(installation.folder())
        monkeypatch.setenv("PANESTRIA_HOME", str(tmp_path / "link"))
        file = installation.settings_file()
    folder = setup.Folder(installation.folder().resolve())
    setup._leave_out_model(folder, models)  # A complete one is not touched.
    assert look("files").status == "OK" and load_local_settings(file)

    (models / "notes.txt").write_text("of the owner")
    for stop in (lambda: load_local_settings(file), lambda: setup._leave_out_model(folder, models)):
        with pytest.raises((LocalApplicationRejected, setup.SetupStopped)):
            stop()
    extra = look("files")
    assert extra.status == "PROBLEM" and "something else" in extra.found
    assert (f"to `{own}`" if outside else f"mv '{models}'") in extra.advice

    shutil.rmtree(models)
    with pytest.raises(LocalApplicationRejected, match="^dedicated_model_cache_required$"):
        load_local_settings(file)
    gone = look("files")
    assert gone.status == "PROBLEM" and "does not start without it" in gone.found and gone.stops_setup is outside
    if outside:
        with pytest.raises(setup.SetupStopped) as stopped:
            setup._leave_out_model(folder, models)
        assert stopped.value.advice == gone.advice and f"`{own}`" in gone.advice
        file.write_text(installed.model_dump_json())  # As the advice says.
    else:
        assert gone.advice == doctor.SETUP
    setup._leave_out_model(folder, own)
    assert look("files").status == "OK" and load_local_settings(file)


def test_doctor_reports_also_if_the_computer_cannot_be_measured(
    installed: LocalApplicationSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused() -> HostCapacity:
        raise PermissionError("synthetic")

    monkeypatch.setattr(doctor, "read_host_capacity", refused)
    command = [entry for entry in doctor.EVERYTHING if entry[0] in ("processor", "power", "files")]
    monkeypatch.setattr("panestria.cli.doctor.examine", lambda: examine(command))
    result = CliRunner().invoke(app, ["doctor"])
    assert result.exit_code == 1 and result.output.count("Not known (PermissionError)") == 2, result.output


def test_a_computer_that_is_just_large_enough(monkeypatch: pytest.MonkeyPatch) -> None:
    """With 4.5 GiB in all, the model fits only if nothing else runs. Then a question waits, and setup goes on."""
    observed = HostCapacity(logical_cores=4, ram_available_gib=3.0, on_ac_power=True)
    monkeypatch.setattr(doctor, "read_host_capacity", lambda: observed)
    make_too_small(monkeypatch, cores=4, whole=4.5)  # By a hair it is not.
    memory = look("memory")
    assert not doctor.runs_without_model() and memory.status == "PROBLEM" and not memory.stops_setup


def test_a_full_disk(installed: LocalApplicationSettings, programs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def with_free(size: int) -> Check:
        monkeypatch.setattr(doctor, "capacity", lambda path: Capacity("OBSERVED", available_bytes=size))
        return look("disk")

    left_free = 2 * 1024**3
    assert with_free(left_free).status == "OK"
    full = with_free(left_free - 1)
    assert full.status == "PROBLEM" and "2.1 GB of disk space are needed" in full.found and "df -H" in full.advice
    # Before the first setup, there has to be room for what it brings, also for what Docker keeps elsewhere.
    installation.settings_file().unlink()
    (installed.model_cache / runtime.MODEL_MANIFEST).unlink()
    shutil.rmtree(installed.model_cache / "blobs")
    assert with_free(left_free + doctor.MODEL_BYTES).status == "OK"
    assert "3.1 GB" in with_free(left_free + doctor.MODEL_BYTES - 1).found
    info = json.dumps(docker_info())
    fake_docker(programs, f"echo {shlex.quote(info)}", "echo 'No such image' >&2; exit 1")
    images = sum(doctor.IMAGE_BYTES.values())
    same_disk = left_free + doctor.MODEL_BYTES + images
    assert with_free(same_disk).status == "OK"
    # Two folders on one disk need the sum of both.
    both = [(installed.model_cache, doctor.MODEL_BYTES), (installed.token_file.parent, images)]
    assert doctor.disk_problem(both) is None
    with_free(same_disk - 1)
    assert "3.7 GB of disk space are needed" in str(doctor.disk_problem(both))
    # What an interrupted download has brought needs no more room.
    (installed.model_cache / "blobs").mkdir()
    (installed.model_cache / "blobs/sha256-0-partial").write_bytes(bytes(1000))
    assert with_free(same_disk - 1000).status == "OK" and with_free(same_disk - 1001).status == "PROBLEM"
    assert with_free(left_free + images - 1).status == "PROBLEM"


def test_the_disk_of_docker_counts_too(
    installed: LocalApplicationSettings, programs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    elsewhere = Path("/dev/shm")  # Always another disk than that of the test.
    info = json.dumps(docker_info(DockerRootDir=str(elsewhere)))
    fake_docker(programs, f"echo {shlex.quote(info)}", "echo 'No such image' >&2; exit 1")
    little = Capacity("OBSERVED", available_bytes=2 * 1024**3)
    much = Capacity("OBSERVED", available_bytes=2**40)
    monkeypatch.setattr(doctor, "capacity", lambda path: little if path == elsewhere else much)
    assert look("disk").status == "PROBLEM" and str(elsewhere) in look("disk").found
    fake_docker(programs, f"echo {shlex.quote(info)}")  # Nothing has to be brought there.
    assert look("disk").status == "OK"
    newer = docker_info(DockerRootDir=str(elsewhere), DriverStatus=[["driver-type", "io.containerd.snapshotter.v1"]])
    fake_docker(programs, f"echo {shlex.quote(json.dumps(newer))}")
    assert doctor.image_folder() == Path("/var/lib/containerd")


def test_power(installed: LocalApplicationSettings, monkeypatch: pytest.MonkeyPatch) -> None:
    def look_with(power: bool | None, **settings: bool) -> Check:
        monkeypatch.setattr(doctor, "read_host_capacity", lambda: HostCapacity(on_ac_power=power))
        installation.settings_file().write_text(installed.model_copy(update=settings).model_dump_json())
        return look("power")

    unseen = look_with(None, require_ac_power=True)
    assert unseen.status == "PROBLEM" and "require_ac_power" in unseen.advice and unseen.stops_setup  # No start then.
    battery = look_with(False)
    assert battery.status == "PROBLEM" and "Connect the charger" in battery.advice and not battery.stops_setup
    # The advice works.
    name, value = battery.advice.split("`")[1].replace('"', "").split(": ")
    assert look_with(False, **{name: value == "true"}) == Check(
        "power", "OK", "On battery, and your settings allow that"
    )
    # Both settings together are not valid.
    assert "allow_battery" not in look_with(False, require_ac_power=True).advice


def test_a_private_installation(installed: LocalApplicationSettings) -> None:
    assert look("files").status == "OK"


@pytest.mark.parametrize(
    ("name", "mode"),
    [("", 0o770), ("local", 0o750), ("local/local.json", 0o640), ("local/local.token", 0o604), ("database.url", 0o644)],
)
def test_files_that_others_can_use(installed: LocalApplicationSettings, name: str, mode: int) -> None:
    path = installation.folder() / name
    path.chmod(mode)
    check = look("files")
    assert check.status == "PROBLEM" and str(path) in check.found
    command = check.advice.split("`")[1]
    subprocess.run(["sh", "-c", command], check=True)
    assert look("files").status == "OK", command


def test_a_lock_that_others_can_use(installed: LocalApplicationSettings) -> None:
    # `serve` refuses it with `primary_lock_not_private`, and its explanation names `panestria doctor`.
    lock = doctor.state_directory() / "primary.lock"
    lock.parent.mkdir(mode=0o700, parents=True)
    lock.touch(mode=0o600)
    assert look("files").status == "OK"
    lock.chmod(0o644)
    check = look("files")
    assert check.status == "PROBLEM" and str(lock) in check.found
    subprocess.run(["sh", "-c", check.advice.split("`")[1]], check=True)
    assert look("files").status == "OK"


def test_damaged_files(installed: LocalApplicationSettings) -> None:
    token, file = installed.token_file.read_text(), installation.settings_file()
    installed.token_file.write_text("short")
    assert "invalid_local_token" in look("files").found and f"mv '{installed.token_file}'" in look("files").advice
    installed.token_file.unlink()
    assert "There is no token" in look("files").found and "`panestria setup`" in look("files").advice
    installed.token_file.symlink_to("/dev/null")
    assert "is a link" in look("files").found
    installed.token_file.unlink()
    installed.token_file.write_text(token)
    installed.token_file.chmod(0o600)
    whole = file.read_text()
    for content in ("{", whole.replace("{", '{"a_setting_of_a_newer_version": 1, ', 1)):
        file.write_text(content)
        check = look("files")
        assert "are damaged, or a newer version" in check.found and f"mv '{file}'" in check.advice
        assert "same project" in check.advice and "token" not in check.advice
    file.unlink()
    assert "There is no" in look("files").found and "`panestria setup`" in look("files").advice


def test_no_advice_starts_anew(installed: LocalApplicationSettings, tmp_path: Path) -> None:
    """Whoever makes another project no longer reaches what the old one has saved."""
    models, elsewhere = installed.model_cache, tmp_path / "models of the owner"
    models.rename(elsewhere)
    models.symlink_to(elsewhere)
    link = look("files")
    assert f"{models} is a link" in link.found and "panestria model pull" in link.advice
    with pytest.MonkeyPatch.context() as patch:
        make_too_small(patch)  # There, nothing is to be downloaded.
        assert "`panestria setup`" in look("files").advice and "model pull" not in look("files").advice
    subprocess.run(["sh", "-c", link.advice.split("`")[1]], check=True)
    assert not models.is_symlink() and any((elsewhere / "blobs").iterdir())
    elsewhere.rename(models)
    for changed, found in (
        ({"token_file": Path("local.token")}, "does not begin with /"),
        ({"runtime_directory": models / "runtime"}, "are inside each other"),
    ):
        installation.settings_file().write_text(installed.model_copy(update=changed).model_dump_json())
        check = look("files")
        assert found in check.found and "Correct" in check.advice and "anew" not in check.advice


@pytest.mark.requires_nonroot
def test_folders_that_their_owner_cannot_use(
    installed: LocalApplicationSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = installation.folder() / "local"
    local.chmod(0)
    try:
        check = look("files")
        assert check.status == "PROBLEM" and str(local) in check.found
        subprocess.run(["sh", "-c", check.advice.split("`")[1]], check=True)
        assert look("files").status == "OK"
        # As after `sudo panestria`. Neither its owner nor its mode lets this user look inside.
        local.chmod(0)
        with monkeypatch.context() as patch:
            patch.setattr(os, "getuid", lambda: 4711)
            assert "chown" not in look("files").advice  # There may be no installation, and the folder may be /opt.
        lstat = Path.lstat
        with monkeypatch.context() as patch:
            patch.setattr(Path, "lstat", lambda self: SimpleNamespace(**ROOTS) if self == local else lstat(self))
            assert f"sudo chown -R \"$USER\" '{local}'" in look("files").advice
    finally:
        local.chmod(0o700)
    closed = tmp_path / "closed"
    settings = installed.model_copy(update={"runtime_directory": closed / "runtime"})
    installation.settings_file().write_text(settings.model_dump_json())
    closed.mkdir(mode=0)
    try:
        assert f"`ls -ld '{closed}'`" in look("files").advice
    finally:
        closed.chmod(0o700)


ROOTS = {"st_mode": stat.S_IFDIR | 0o700, "st_uid": 0}


def test_only_what_is_panestrias_is_taken_back_with_everything_in_it(
    installed: LocalApplicationSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, lstat = installation.folder(), Path.lstat

    def advice_for(foreign: Path) -> str:
        with monkeypatch.context() as patch:
            patch.setattr(Path, "lstat", lambda self: SimpleNamespace(**ROOTS) if self == foreign else lstat(self))
            check = look("files")
        assert check.status == "PROBLEM" and str(foreign) in check.found
        return check.advice

    for inside in (folder / "local", folder / "local/local.token", installed.runtime_directory):
        assert f"`sudo chown -R \"$USER\" '{inside}'`" in advice_for(inside)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    state = doctor.state_directory()
    state.mkdir(mode=0o700, parents=True)
    (state / "primary.lock").touch(mode=0o600)
    settings = installed.model_copy(update={"runtime_directory": elsewhere})
    installation.settings_file().write_text(settings.model_dump_json())
    for outside in (folder, folder / "database.url", elsewhere, state, state / "primary.lock"):
        if not outside.exists():
            outside.touch(mode=0o600)
        assert f"`sudo chown \"$USER\" '{outside}'`" in advice_for(outside)
    # Nothing was set up there. It can be /opt or a whole disk.
    installation.settings_file().unlink()
    assert "chown" not in advice_for(folder) and "PANESTRIA_HOME=" in advice_for(folder)


def test_the_disk_is_measured_also_if_the_installation_is_closed(installed: LocalApplicationSettings) -> None:
    local = installation.folder() / "local"
    local.chmod(0)
    try:
        assert look("disk").status == "OK" and "free" in look("disk").found
    finally:
        local.chmod(0o700)


def test_something_else_at_the_place_of_a_folder(installed: LocalApplicationSettings) -> None:
    local = installation.folder() / "local"
    local.rename(installation.folder() / "local of the owner")
    local.write_text("")
    check = look("files")
    assert "Something else" in check.found and f"mv '{local}'" in check.advice


def test_a_damaged_address(installed: LocalApplicationSettings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(installation.DATABASE_URL, raising=False)
    for content in ("", "x" * 5000, "\0"):
        installation.database_file().write_text(content)
        result = CliRunner().invoke(app, ["doctor", "--json"])
        checks = {check["name"]: check for check in json.loads(result.stdout)["checks"]}
        assert "no address" in checks["files"]["found"] and f"mv '{installation.database_file()}'" in str(checks)
        assert "refused" in checks["database"]["found"] and "repair the files" in checks["database"]["advice"]


REFUSED = [
    "postgresql://me:short1@127.0.0.1:1/mine",
    "postgresql://me:synthetic-password@127.0.0.1:1/mine?sslmode=disable",
]


@pytest.mark.parametrize("address", REFUSED)
def test_an_address_that_the_server_would_refuse(
    installed: LocalApplicationSettings, monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    """Setup cannot repair it either, so the advice must not name only setup."""
    installation.database_file().write_text(address)
    monkeypatch.setenv(installation.DATABASE_URL, address)
    check = look("database")
    assert check.status == "PROBLEM" and str(installation.database_file()) in check.found
    assert "8 characters" in check.advice and address not in check.found + check.advice


def test_an_empty_address_means_no_database(
    installed: LocalApplicationSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(installation.DATABASE_URL, "")
    assert "is empty" in look("database").found and "unset PANESTRIA_DATABASE_URL" in look("database").advice


@pytest.mark.parametrize(
    ("home", "found"), [("a/folder", "does not begin with /"), ("", "has no home folder")], ids=["relative", "none"]
)
def test_no_place_for_an_installation(monkeypatch: pytest.MonkeyPatch, home: str, found: str) -> None:
    def no_home() -> Path:
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setenv("PANESTRIA_HOME", home)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setattr(Path, "home", no_home)
    for name in ("files", "model", "disk", "database"):
        monkeypatch.delenv(installation.DATABASE_URL, raising=False)
        check = look(name)
        assert check.status == "PROBLEM" and found in check.found and "PANESTRIA_HOME" in check.advice, name
    assert look("memory").status == look("power").status == "OK"  # They need no folder.


def test_a_folder_with_a_name_that_is_too_long(installed: LocalApplicationSettings) -> None:
    deep = installed.model_copy(update={"runtime_directory": installed.runtime_directory / ("x" * 100)})
    installation.settings_file().write_text(deep.model_dump_json())
    assert "too long" in look("files").found and "runtime_directory" in look("files").found


def test_without_an_installation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PANESTRIA_HOME", str(tmp_path / "nothing"))
    monkeypatch.delenv(installation.DATABASE_URL, raising=False)
    monkeypatch.setattr(doctor, "state_directory", lambda: tmp_path / "state")
    for name in ("files", "database"):
        assert look(name).status == "PROBLEM" and "`panestria setup`" in look(name).advice
    assert look("model").status == "PROBLEM"
    assert look("disk").status == "OK"  # Measured where the folder will be.
    # `uv venv` has made the folder, with the umask of Ubuntu. Setup repairs that, so it is no advice of its own.
    (tmp_path / "nothing").mkdir()
    (tmp_path / "nothing").chmod(0o775)
    assert "not set up yet" in look("files").found
    (tmp_path / "nothing").rmdir()
    assert not (tmp_path / "nothing").exists()


@pytest.fixture
def running(installed: LocalApplicationSettings) -> Iterator[PrimaryLease]:
    """Holds the lock of the server of this installation. test_doctor_and_server.py has real servers."""
    lease = PrimaryLease(installed.runtime_directory)
    lease.acquire()
    yield lease
    lease.release()


def test_the_port(installed: LocalApplicationSettings, running: PrimaryLease) -> None:
    assert look("port") == Check("port", "OK", "Panestria is running")  # It does not listen yet.
    with socket.create_server(("127.0.0.1", installed.bind_port)):
        assert look("port") == Check("port", "OK", f"Panestria is running on port {installed.bind_port}")
        running.release()
        check = look("port")  # Another program, also another Panestria of this user.
        assert check.status == "PROBLEM" and f"sport = :{installed.bind_port}" in check.advice
        without = doctor.port_check(None, wanted=installed.bind_port)
        assert without.status == "PROBLEM" and f"--port {installed.bind_port + 1}" in without.advice


def test_a_server_whose_settings_were_lost_still_runs(
    installed: LocalApplicationSettings, running: PrimaryLease
) -> None:
    installation.settings_file().unlink()
    assert doctor.is_running()


def test_a_question_needs_free_memory_also_while_the_server_runs(
    installed: LocalApplicationSettings, running: PrimaryLease, monkeypatch: pytest.MonkeyPatch
) -> None:
    little = HostCapacity(logical_cores=8, ram_available_gib=3.0, on_ac_power=True)
    monkeypatch.setattr(doctor, "read_host_capacity", lambda: little)
    assert look("memory").status == "PROBLEM"


def test_a_free_port_and_one_that_never_answers(installed: LocalApplicationSettings) -> None:
    assert "is free" in look("port").found
    with socket.create_server(("127.0.0.1", installed.bind_port)):
        assert look("port").status == "PROBLEM"
    assert doctor.port_check(None, wanted=installed.bind_port).status == "OK"


def test_claude_code_is_optional_and_is_not_started(programs: Path) -> None:
    assert look("claude").status == "OPTIONAL" and CLAUDE_VERSION in look("claude").advice
    ran = programs / "ran"
    for version, status in (("2.0.0", "OPTIONAL"), (CLAUDE_VERSION, "OK")):
        program = programs / "versions" / version
        program.parent.mkdir(exist_ok=True)
        program.write_text(f"#!/bin/sh\ntouch {ran}\n")
        program.chmod(0o755)
        (programs / "claude").unlink(missing_ok=True)
        (programs / "claude").symlink_to(program)
        assert look("claude").status == status and version in look("claude").found
    package = programs / "node_modules/@anthropic-ai/claude-code"
    package.mkdir(parents=True)
    (package / "package.json").write_text(json.dumps({"version": CLAUDE_VERSION}))
    (package / "cli.js").write_text("")
    (package / "cli.js").chmod(0o755)
    (programs / "claude").unlink()
    (programs / "claude").symlink_to(package / "cli.js")
    assert look("claude").status == "OK"
    assert not ran.exists()


def test_nothing_about_claude_code_keeps_ask_from_running(programs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    package = programs / "claude-code"
    package.mkdir()
    (package / "package.json").write_text("{")
    (package / "cli.js").write_text("")
    (package / "cli.js").chmod(0o755)
    (programs / "claude").symlink_to(package / "cli.js")
    assert look("claude").status == "OPTIONAL"
    monkeypatch.setattr(doctor, "ALL_SECONDS", 0.2)
    (check,) = examine([("claude", lambda: time.sleep(5) or Check("claude", "OK", ""))])
    assert check.status == "OPTIONAL"


def test_an_error_in_a_check_is_a_problem_without_its_text() -> None:
    def broken() -> Check:
        raise RuntimeError(PASSWORD)

    (check,) = examine([("odd", broken)])
    assert check.status == "PROBLEM" and "RuntimeError" in check.found and PASSWORD not in repr(check)


def test_a_check_that_hangs_delays_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "ALL_SECONDS", 0.2)
    started = time.monotonic()
    checks = examine(
        [("slow", lambda: time.sleep(5) or Check("slow", "OK", "")), ("fast", lambda: Check("fast", "OK", ""))]
    )
    assert [check.status for check in checks] == ["PROBLEM", "OK"] and time.monotonic() - started < 2


def test_the_answer_of_the_command(monkeypatch: pytest.MonkeyPatch) -> None:
    checks = [Check("one", "OK", "fine"), Check("two", "OPTIONAL", "missing", "Run `two`.")]
    monkeypatch.setattr("panestria.cli.doctor.examine", lambda: checks)
    result = CliRunner().invoke(app, ["doctor"])
    assert result.exit_code == 0 and "Ask can run" in result.output
    assert [line.split()[0] for line in result.output.splitlines()[:2]] == ["OK", "OPTIONAL"]
    checks.append(Check("three", "PROBLEM", "broken", "Run `three`."))
    result = CliRunner().invoke(app, ["doctor"])
    assert result.exit_code == 1 and "Run `three`." in result.output and "Problems: 1" in result.output
    result = CliRunner().invoke(app, ["doctor", "--json"])
    body = json.loads(result.output)
    assert result.exit_code == 1 and body["ask_can_run"] is False
    assert [check["status"] for check in body["checks"]] == ["OK", "OPTIONAL", "PROBLEM"]


def test_it_answers_in_time_and_tells_no_secret(installed: LocalApplicationSettings, programs: Path) -> None:
    """Docker, the database and the port accept a connection and then say nothing."""
    hang = f"sleep 60 & echo $! >> {programs}/children; wait"
    fake_docker(programs, hang, hang)
    with socket.create_server(("127.0.0.1", 0)) as silent, socket.create_server(("127.0.0.1", installed.bind_port)):
        address = f"postgresql://someone:{PASSWORD}@127.0.0.1:{silent.getsockname()[1]}/nothing"
        installation.database_file().write_text(address)
        clean = {key: value for key, value in os.environ.items() if key != installation.DATABASE_URL}
        started = time.monotonic()
        result = subprocess.run(
            [sys.executable, "-m", "panestria.cli.main", "doctor"],
            env=clean, capture_output=True, text=True, timeout=60, check=False,
        )  # fmt: skip
    assert time.monotonic() - started < 10
    assert result.returncode == 1 and "Docker does not answer" in result.stdout
    assert "The database does not answer" in result.stdout
    said = result.stdout + result.stderr
    assert PASSWORD not in said and installed.token_file.read_text() not in said and address not in said
    assert "Traceback" not in said
    # And nothing goes on running.
    children = [Path("/proc", pid, "stat") for pid in (programs / "children").read_text().split()]
    assert children and all(not child.exists() or ") Z " in child.read_text() for child in children)
