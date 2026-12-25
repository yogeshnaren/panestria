"""Collect the files of a release: the wheel, its pinned dependencies, install.sh and the checksums.

    uv build --out-dir dist && python3 tools/release_files.py dist OUTPUT_FOLDER

Lists of components (``sbom-*.json``) in the first folder come along. ``.github/workflows/release.yml`` and the
``wheel-install`` job of CI use this script, so that CI tests what a user gets.
"""

from __future__ import annotations

import hashlib
import shutil
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def collect(built: Path, output: Path) -> str:
    version = str(tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"])
    output.mkdir(parents=True, exist_ok=False)
    wheel, runtime = output / f"panestria-{version}-py3-none-any.whl", output / "runtime.txt"
    shutil.copyfile(built / wheel.name, wheel)
    shutil.copyfile(ROOT / "constraints/runtime.txt", runtime)
    for components in sorted(built.glob("sbom-*.json")):
        shutil.copyfile(components, output / components.name)
    script = (ROOT / "tools/install.sh").read_text()
    for name, value in {
        "version": version,
        "wheel_sha256": sha256(wheel),
        "runtime_sha256": sha256(runtime),
    }.items():
        placeholder = f"\n{name}='@{name.upper()}@'\n"
        if script.count(placeholder) != 1:
            raise SystemExit(f"tools/install.sh has no place for {name}")
        script = script.replace(placeholder, f"\n{name}='{value}'\n")
    (output / "install.sh").write_text(script)
    sums = [f"{sha256(path)}  {path.name}\n" for path in sorted(output.iterdir())]
    (output / "SHA256SUMS").write_text("".join(sums))
    return version


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    print(collect(Path(sys.argv[1]), Path(sys.argv[2])))
