"""The real ``panestria`` command with a synthetic model, for tests that kill it: FOLDER ARGUMENTS...

The server, its lock, its database rows and its model container are the product's own. Only the files of the engine
and of the model are small ones from FOLDER, and the computer always has enough memory.
"""

import hashlib
import sys
from pathlib import Path

from panestria.api import local_server
from panestria.assets import skills_archive
from panestria.cli.main import app
from panestria.inference import local, runtime
from panestria.resources.hardware import HardwareProbe

folder = Path(sys.argv[1])
assert local.MODEL_DIGEST == runtime.MODEL_DIGEST  # The model still names the pinned digest.
manifest = folder / "models/manifests/registry.ollama.ai/library/qwen2.5/1.5b-instruct"
runtime.MODEL_DIGEST = hashlib.sha256(manifest.read_bytes()).hexdigest()
runtime.OLLAMA_BINARY, runtime.OLLAMA_LIBRARIES = folder / "engine/ollama", folder / "engine/libraries"
runtime.BRIDGE = Path(__file__).with_name("crash_model.py")

machine = HardwareProbe(skills_archive()).collect(preset="omen-8gb")
local_server.HardwareProbe.collect_cpu = lambda self: machine
local_server.read_host_capacity = lambda: machine

sys.argv = ["panestria", *sys.argv[2:]]
app()
