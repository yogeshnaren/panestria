"""Collect the files of a release: the wheel, its pinned dependencies, install.sh and the checksums.

    uv build --out-dir dist && python3 tools/release_files.py dist OUTPUT_FOLDER

``.github/workflows/release.yml`` and the ``wheel-install`` job of CI use it, so that CI tests what a user gets.
"""

from __future__ import annotations

import hashlib
import shutil
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLACEHOLDER = "version='@VERSION@'"


def collect(built: Path, output: Path) -> str:
    version = str(tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"])
    output.mkdir(parents=True, exist_ok=False)
    wheel = built / f"panestria-{version}-py3-none-any.whl"
    shutil.copyfile(wheel, output / wheel.name)
    shutil.copyfile(ROOT / "constraints/runtime.txt", output / "runtime.txt")
    script = (ROOT / "tools/install.sh").read_text()
    if script.count(PLACEHOLDER) != 1:
        raise SystemExit("tools/install.sh has no place for the version")
    (output / "install.sh").write_text(script.replace(PLACEHOLDER, f"version='{version}'"))
    names = sorted(path.name for path in output.iterdir())
    sums = [f"{hashlib.sha256((output / name).read_bytes()).hexdigest()}  {name}\n" for name in names]
    (output / "SHA256SUMS").write_text("".join(sums))
    return version


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    print(collect(Path(sys.argv[1]), Path(sys.argv[2])))
