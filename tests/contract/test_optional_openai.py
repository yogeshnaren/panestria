"""E28: an installation does not need the OpenAI SDK. Only one module may load it, and nothing loads that module."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parents[2]
LEFT_OUT = {"openai", "jiter", "sniffio"}
ONLY = "panestria.inference.sdk_provider"
PROGRAM = """
import importlib, pkgutil, sys
sys.modules.update(dict.fromkeys(("openai", "jiter", "sniffio")))  # As if they were not installed.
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


def imported(source: str) -> set[str]:
    """Every module that this source imports, also inside functions."""
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found |= {each.name for each in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            found |= {node.module} | {f"{node.module}.{each.name}" for each in node.names}
    return found


def test_no_function_loads_the_sdk_either() -> None:
    assert ONLY in imported("def later():\n    from panestria.inference import sdk_provider")
    users = {
        path.name
        for path in (ROOT / "src").rglob("*.py")
        for name in imported(path.read_text())
        if name.split(".")[0] in LEFT_OUT or name == ONLY or name.startswith(ONLY + ".")
    }
    assert users == {"sdk_provider.py"}


def test_the_installation_leaves_the_sdk_out() -> None:
    names = {line.split("==")[0] for line in (ROOT / "constraints/runtime.txt").read_text().splitlines()}
    assert "fastapi" in names and not names & LEFT_OUT
