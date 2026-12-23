"""Measure how fast Panestria is and what it uses on this computer.

    make perf                          every part except the model
    make perf-ask                      real answers with the local model
    uv run --frozen python tools/perf server git --compare earlier.json

It works in disposable containers and a temporary folder, and it leaves the
owner's database, services and files alone. See docs/testing/BENCHMARK.md.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import tempfile
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path

import ask
import build
import server
import start
from common import ROOT, CannotMeasure, Report, machine, output, row, save, steady_clock

PARTS = {
    "commands": start.measure_commands,
    "server": server.measure,
    "git": build.measure_git,
    "sandbox": build.measure_sandbox,
    "health": start.measure_health_check,
    "ask": ask.measure,
}

SOURCES = ("src", "migrations", "tools/perf", "compose.yaml", "pyproject.toml", "uv.lock")


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="tools/perf", description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("parts", nargs="*", metavar="PART", help=f"{', '.join(PARTS)} (default: all except ask)")
    parser.add_argument("--quick", action="store_true", help="tiny amounts; shows that it works, not how fast it is")
    parser.add_argument("--output", type=Path, help="the JSON file to write (default: a new one in .panestria-metrics)")
    parser.add_argument("--compare", type=Path, help="the JSON file of an earlier run on the same computer")
    chosen = parser.parse_args(arguments)
    unknown = set(chosen.parts) - set(PARTS)
    if unknown:
        parser.error(f"unknown part: {', '.join(sorted(unknown))}")
    earlier = {}
    if chosen.compare:
        before = json.loads(chosen.compare.read_text())
        if before["quick"] != chosen.quick:
            parser.error("a quick run can only be compared with a quick run")
        earlier = {each["name"]: each for each in before["results"]}
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # Ends normally, so that every container is removed.
    os.environ.pop("PYTHONDONTWRITEBYTECODE", None)  # The product is measured with compiled files, as installed.
    report, started = Report(), datetime.now(UTC)
    target = chosen.output or ROOT / f".panestria-metrics/perf-{started:%Y%m%d-%H%M%S}.json"
    try:
        body = {
            "schema_version": 1,
            "commit": output("git", "-C", str(ROOT), "rev-parse", "HEAD"),
            "changed_files": bool(output("git", "-C", str(ROOT), "status", "--porcelain", "--", *SOURCES)),
            "started_at": started.isoformat(timespec="seconds"),
            "quick": chosen.quick,
            "machine": machine(),
            "load_before": [round(each, 2) for each in os.getloadavg()],
        }
        with tempfile.TemporaryDirectory(prefix="panestria-perf-") as folder:
            for part in dict.fromkeys(chosen.parts or [name for name in PARTS if name != "ask"]):
                own = Path(folder, part)
                own.mkdir()
                with nullcontext() if chosen.quick or part == "ask" else steady_clock():  # A model keeps its own busy.
                    PARTS[part](report, own, chosen.quick)
    except CannotMeasure as reason:
        print(f"Cannot measure: {reason}", file=sys.stderr)
        return 1
    save(target, {**body, "load_after": [round(each, 2) for each in os.getloadavg()], "results": report.results})
    if earlier:
        print("\nCompared with the earlier run:")
        for result in report.results:
            print(row(result, earlier.get(result["name"])))
    print(f"\nWritten to {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
