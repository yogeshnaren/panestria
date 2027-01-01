"""Run `panestria` in a process of its own, with a very small model, and kill it with SIGKILL at a named place.

``python setup_support.py FUNCTION setup --yes …`` ends right after ``FUNCTION`` (``module:name``) has returned.
``-`` lets the command finish. The real Docker and a real database are used, but nothing is ever downloaded.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import sys
import threading
from collections.abc import Callable
from importlib import import_module
from pathlib import Path
from typing import Any

PARTS = [b'{"settings": 1}', bytes(range(256)) * 1000, b"license"]


def _sha256(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def small_manifest() -> bytes:
    entries = [{"digest": f"sha256:{_sha256(part)}", "size": len(part)} for part in PARTS]
    return json.dumps({"config": entries[0], "layers": entries[1:]}).encode()


def put_small_model(ollama: Path) -> None:
    (ollama / "blobs").mkdir(parents=True)
    for part in PARTS:
        (ollama / "blobs" / f"sha256-{_sha256(part)}").write_bytes(part)


def _die() -> None:
    os.kill(os.getpid(), signal.SIGKILL)


def _then_die(function: Callable[..., Any]) -> Callable[..., Any]:
    def run(*args: Any, **options: Any) -> None:
        function(*args, **options)
        _die()

    return run


def main() -> None:
    from panestria.cli import setup
    from panestria.cli.main import app
    from panestria.inference import runtime
    from panestria.ops import doctor, model_files

    model_files.MANIFEST = small_manifest()
    runtime.MODEL_DIGEST = _sha256(model_files.MANIFEST)
    model_files._SCHEMES = ()  # So a download would fail.
    model_files._ollama_folders = lambda: [Path(os.environ["OLLAMA_MODELS"])]
    doctor.BEFORE_SETUP = ()  # What this computer lacks, for example Ollama, does not matter here.
    setup._pull = lambda image: sys.exit(f"{image} is not on this computer")
    setup.prepare_compiled_library = lambda: "present"  # It takes long, and has its own tests.
    if os.environ.get("PRETEND_TOO_SMALL"):
        doctor.runs_without_model = lambda: True
        model_files._ollama_folders = lambda: sys.exit("Setup looks for the model")
    place = sys.argv.pop(1)
    if place == "during the migrations":
        upgrade = setup.db._upgrade

        def in_the_middle(config: Any) -> None:
            threading.Timer(0.4, _die).start()
            upgrade(config)
            _die()

        setup.db._upgrade = in_the_middle
    elif place != "-":
        module, name = place.split(":")
        found = import_module(module)
        if "." in name:  # A method.
            kind, name = name.split(".")
            found = getattr(found, kind)
        setattr(found, name, _then_die(getattr(found, name)))
    app()


if __name__ == "__main__":
    main()
