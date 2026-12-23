"""Runs the real owner app for the benchmark: owner_server.py CONFIGURATION ASSETS [MODEL_SOCKET].

With MODEL_SOCKET, the model behind that socket (instant_model.py) replaces the
product's own. Everything else is the product as it is.
"""

from __future__ import annotations

import sys
from pathlib import Path

from panestria.api import local_server, owner
from panestria.inference.runtime import ModelRuntime


class InstantModel(ModelRuntime):
    """The benchmark has started this model already and stops it."""

    def __init__(self, models: Path, socket_directory: Path, *, gpu: bool = False, preserve_existing: bool = False):
        super().__init__(models, socket_directory, gpu=gpu, preserve_existing=preserve_existing)
        self.socket_path = Path(sys.argv[3])

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass


if len(sys.argv) > 3:
    vars(local_server)["ModelRuntime"] = InstantModel
owner.serve_owner(Path(sys.argv[1]), assets=Path(sys.argv[2]))
