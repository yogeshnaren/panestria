"""E28: an installation does not need the OpenAI SDK. Only one module may load it, and nothing loads that module."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parents[2]
PROGRAM = """
import importlib, pkgutil, sys
sys.modules["openai"] = None  # As if it were not installed.
import panestria
ONLY = "panestria.inference.sdk_provider"
SCRIPTS = {"panestria.verification.sandbox_launch"}  # Runs alone in a sandbox and uses only the standard library.
names = [module.name for module in pkgutil.walk_packages(panestria.__path__, "panestria.")]
for name in names:
    if name != ONLY and name not in SCRIPTS and not name.endswith("__main__"):
        importlib.import_module(name)
assert ONLY in names and ONLY not in sys.modules
print(len(names))
"""


def test_everything_else_loads_without_the_sdk() -> None:
    loaded = subprocess.run((sys.executable, "-c", PROGRAM), capture_output=True, text=True, check=False)
    assert loaded.returncode == 0, loaded.stderr[-2000:]
    assert int(loaded.stdout) > 300


def test_the_installation_leaves_the_sdk_out() -> None:
    names = {line.split("==")[0] for line in (ROOT / "constraints/runtime.txt").read_text().splitlines()}
    assert "fastapi" in names and not names & {"openai", "jiter", "sniffio"}
