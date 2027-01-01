"""The offer of the graphics card: once, only to a person, and never without saying so if the card cannot be used.

No test uses a real card. The programs and files that name one are made here.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from typer.testing import CliRunner

from panestria.cli import setup
from panestria.cli.main import app
from panestria.config_local import (
    LocalApplicationRejected,
    LocalApplicationSettings,
    choose_graphics_card,
    create_local_token,
    load_local_settings,
)
from panestria.contracts.hardware import Accelerator
from panestria.contracts.inference import InferenceUnavailable
from panestria.explanations import EXPLANATIONS
from panestria.fsutil import make_private_folders, write_private
from panestria.inference import graphics_card, runtime
from panestria.ops import doctor
from panestria.resources.admission import CARD_GIB

CARD = Accelerator(vendor="nvidia", name="Synthetic 4060", total_gib=8.0, free_gib=7.0)


@pytest.fixture
def settings_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    local, models = home / "local", home / "models"
    make_private_folders(local)
    for part in ("blobs", "manifests"):
        make_private_folders(models / part)
    settings = LocalApplicationSettings(
        schema_version=1, owner_id=uuid4(), project_id=uuid4(), token_file=local / "local.token",
        model_cache=models, runtime_directory=local / "runtime",
    )  # fmt: skip
    create_local_token(settings.token_file)
    write_private(local / "local.json", settings.model_dump_json().encode())
    monkeypatch.setenv("PANESTRIA_HOME", str(home))
    monkeypatch.setattr(doctor, "local_model_refusal", lambda: None)
    monkeypatch.setattr(doctor, "state_directory", lambda: tmp_path / "state")
    monkeypatch.setattr(graphics_card, "seen", lambda: CARD)
    monkeypatch.setattr(runtime, "card_files", lambda: ([], {}))
    monkeypatch.setattr(runtime, "require_gpu_driver", lambda: None)
    return local / "local.json"


def choice(path: Path) -> bool | None:
    return load_local_settings(path)[0].graphics_card


def refuse(monkeypatch: pytest.MonkeyPatch, name: str, code: str) -> None:
    def refused() -> None:
        raise InferenceUnavailable(code)

    monkeypatch.setattr(runtime, name, refused)


def offer(path: Path) -> None:
    setup._offer_graphics_card(load_local_settings(path)[0])


@pytest.mark.parametrize("answer", [True, False])
def test_it_is_offered_once(
    settings_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], answer: bool
) -> None:
    asked = []
    monkeypatch.setattr(setup, "_somebody_is_here", lambda: True)
    monkeypatch.setattr(setup.typer, "confirm", lambda text, **how: asked.append(how["default"]) or answer)
    monkeypatch.setattr(doctor, "is_running", lambda: True)
    offer(settings_file)
    assert choice(settings_file) is answer and asked == [False]  # Enter alone is a no.
    assert ("Restart Panestria now" in capsys.readouterr().err) is answer
    offer(settings_file)
    assert choice(settings_file) is answer and len(asked) == 1


def test_nobody_is_asked_where_it_cannot_be_used(settings_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(setup.typer, "confirm", lambda *_, **__: pytest.fail("It was offered"))
    monkeypatch.setattr(setup, "_somebody_is_here", lambda: False)
    offer(settings_file)  # A script.
    monkeypatch.setattr(setup, "_somebody_is_here", lambda: True)
    for card in (None, CARD.model_copy(update={"total_gib": CARD_GIB - 0.1})):
        with monkeypatch.context() as patch:
            patch.setattr(graphics_card, "seen", lambda card=card: card)
            offer(settings_file)
    for name in ("card_files", "require_gpu_driver"):
        with monkeypatch.context() as patch:
            refuse(patch, name, "gpu_initialization_unavailable")
            offer(settings_file)
    settings = load_local_settings(settings_file)[0].model_copy(update={"pin_model_manifest": True})
    setup._offer_graphics_card(settings)
    assert choice(settings_file) is None  # So it is offered when the card works again.


def test_the_command_turns_it_on_and_off(settings_file: Path) -> None:
    before = json.loads(settings_file.read_text())
    for word, use in (("on", True), ("off", False), ("off", False)):
        done = CliRunner().invoke(app, ["model", "graphics-card", word, "--json"])
        assert done.exit_code == 0, done.output
        assert json.loads(done.stdout) == {
            "schema_version": 1, "status": "READY", "graphics_card": use, "restart_needed": False,
        }  # fmt: skip
        assert choice(settings_file) is use and settings_file.stat().st_mode & 0o777 == 0o600
    assert json.loads(settings_file.read_text()) == {**before, "graphics_card": False}
    assert CliRunner().invoke(app, ["model", "graphics-card", "maybe"]).exit_code == 2


@pytest.mark.parametrize("code", ["gpu_runtime_unsupported", "gpu_driver_library_missing", "gpu_ollama_files_missing"])
def test_a_card_that_cannot_be_used_is_not_turned_on(
    settings_file: Path, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    refuse(monkeypatch, "card_files", code)
    refused = CliRunner().invoke(app, ["model", "graphics-card", "on", "--json"])
    body = json.loads(refused.stderr.splitlines()[-1])
    assert refused.exit_code == 2 and body["code"] == code and choice(settings_file) is None
    assert body["found"] + ". " + body["advice"] == EXPLANATIONS[code]
    assert CliRunner().invoke(app, ["model", "graphics-card", "off"]).exit_code == 0  # This always works.


def test_what_is_a_problem(settings_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert graphics_card.problem() is None
    small = CARD.model_copy(update={"total_gib": CARD_GIB - 0.1})
    # The driver computes, but the memory cannot be read: nobody could say whether there is room for a question.
    for card, code in ((None, "gpu_initialization_unavailable"), (small, "gpu_memory_too_small")):
        monkeypatch.setattr(graphics_card, "seen", lambda card=card: card)
        assert graphics_card.problem() == code and code in EXPLANATIONS
    refuse(monkeypatch, "require_gpu_driver", "gpu_initialization_unavailable")
    monkeypatch.setattr(graphics_card, "seen", lambda: CARD)
    assert graphics_card.problem() == "gpu_initialization_unavailable"


def test_a_pinned_model_and_the_card_exclude_each_other(settings_file: Path) -> None:
    pinned = load_local_settings(settings_file)[0].model_copy(update={"pin_model_manifest": True})
    write_private(settings_file, pinned.model_dump_json().encode())
    with pytest.raises(LocalApplicationRejected, match="^graphics_card_and_pinned_model$"):
        choose_graphics_card(settings_file, True)
    assert choose_graphics_card(settings_file, False).graphics_card is False
    both = pinned.model_copy(update={"graphics_card": True})
    write_private(settings_file, both.model_dump_json().encode())
    with pytest.raises(LocalApplicationRejected, match="^invalid_local_configuration$"):
        load_local_settings(settings_file)


def test_doctor(settings_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def look() -> doctor.Check:
        (check,) = doctor.examine([entry for entry in doctor.EVERYTHING if entry[0] == "graphics"])
        return check

    with monkeypatch.context() as patch:  # Before the answer, the driver is not asked: that wakes the card.
        patch.setattr(runtime, "require_gpu_driver", lambda: pytest.fail("The driver was asked"))
        offered = look()
    assert offered.status == "OPTIONAL" and "Synthetic 4060" in offered.found and "graphics-card on" in offered.advice
    choose_graphics_card(settings_file, True)
    assert look() == doctor.Check("graphics", "OK", "The model may use the graphics card")
    refuse(monkeypatch, "require_gpu_driver", "gpu_initialization_unavailable")
    broken = look()
    assert broken.status == "PROBLEM" and "takes the processor" in broken.found and not broken.stops_setup
    choose_graphics_card(settings_file, False)
    assert look().status == "OK" and "as you chose" in look().found
    monkeypatch.setattr(doctor, "runs_without_model", lambda: True)
    assert "Not needed" in look().found
    monkeypatch.setattr(doctor, "runs_without_model", lambda: False)
    monkeypatch.setattr(doctor, "own_settings", lambda: 1 // 0)
    assert look().status == "OPTIONAL"  # Ask can run, whatever is wrong with this look.


@pytest.mark.parametrize("yes,small,offers", [(False, False, 1), (True, False, 0), (False, True, 0)])
def test_setup_offers_it(
    settings_file: Path, monkeypatch: pytest.MonkeyPatch, yes: bool, small: bool, offers: int
) -> None:
    """Everything else that setup does has its own tests, and is left out here."""
    settings, offered = load_local_settings(settings_file)[0], list[object]()
    for module, name, value in (
        (setup, "_stored_database", None), (setup.database, "belongs_to_setup", True), (setup, "_missing_images", []),
        (setup, "_models_folder", settings.model_cache), (setup, "_missing_model", []), (setup, "_agree", None),
        (setup.setup_restore, "require_finished", None), (setup.database, "provide", "postgresql://127.0.0.1/none"),
        (setup, "_migrate", None), (setup, "_prepare_worker", None), (setup, "_leave_out_model", None),
        (setup, "_bring_model", None), (setup, "_prepare_owner", settings), (doctor, "runs_without_model", small),
    ):  # fmt: skip
        monkeypatch.setattr(module, name, lambda *_, value=value, **__: value)
    monkeypatch.setenv("PANESTRIA_DATABASE_URL", "")  # So that the address of this test does not stay.
    monkeypatch.setattr(setup, "_offer_graphics_card", lambda given: offered.append(given) or given)
    folder = SimpleNamespace(restoring="a backup")
    assert setup._set_up(folder, yes, None, None, None) == (settings, None)
    assert offered == [settings] * offers and folder.restoring is None


@pytest.mark.parametrize(
    "said,card",
    [
        ("echo 'Synthetic, with a comma, 8188, 7000'", ("Synthetic, with a comma", 8188 / 1024, 7000 / 1024)),
        ("echo 'Synthetic, [N/A], [N/A]'", None),
        ("echo 'Failed to initialize NVML: Driver/library version mismatch'; exit 18", None),
        ("true", None),
        ("sleep 20", None),
    ],
)
def test_reading_the_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, said: str, card: tuple[str, float, float] | None
) -> None:
    program = tmp_path / "nvidia-smi"
    program.write_text(f"#!/bin/sh\n{said.replace('sleep', 'exec sleep')}\n")
    program.chmod(0o755)
    run = graphics_card.subprocess.run

    def instead(command: list[str], **how: object) -> object:
        return run([str(program), *command[1:]], **{**how, "timeout": 1})

    monkeypatch.setattr(graphics_card.subprocess, "run", instead)
    found = graphics_card.seen()
    assert (found and (found.name, found.total_gib, found.free_gib)) == card


def test_the_files_of_a_card(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "DRIVER_LIBRARIES", tmp_path)
    monkeypatch.setattr(runtime, "OLLAMA_LIBRARIES", tmp_path / "ollama")
    real = Path.exists
    monkeypatch.setattr(Path, "exists", lambda self: str(self).startswith("/dev/nvidia") or real(self))
    with pytest.raises(InferenceUnavailable, match="^gpu_driver_library_missing$"):
        runtime.card_files()
    for name in ("libcuda.so.1", "libnvidia-ml.so.1"):
        (tmp_path / name).write_bytes(b"")
    with pytest.raises(InferenceUnavailable, match="^gpu_ollama_files_missing$"):
        runtime.card_files()
    (tmp_path / "ollama/cuda_v12").mkdir(parents=True)
    (tmp_path / "ollama/cuda_v12/libggml-cuda.so").write_bytes(b"")
    devices, libraries = runtime.card_files()
    assert [device.name for device in devices] == ["nvidia0", "nvidiactl", "nvidia-uvm", "nvidia-uvm-tools"]
    assert sorted(libraries) == ["libcuda.so.1", "libnvidia-ml.so.1"]
    monkeypatch.setattr(Path, "exists", lambda self: not str(self).startswith("/dev/nvidia") and real(self))
    with pytest.raises(InferenceUnavailable, match="^gpu_runtime_unsupported$"):
        runtime.card_files()
