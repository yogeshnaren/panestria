"""E35: no new raw test reports in Git, and none of the old ones goes. See docs/TASK_PR_WORKFLOW.md."""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).parents[2]
LARGEST = 256 * 1024


def test_evidence_gets_no_new_raw_reports_and_loses_none() -> None:
    listing = subprocess.run(
        ("git", "ls-tree", "-r", "-l", "-z", "HEAD", "evidence"), cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    reports, large = [], []
    for entry in listing.rstrip("\0").split("\0"):
        facts, name = entry.split("\t")
        if name.endswith((".xml", ".log")):
            reports.append(name)
        elif int(facts.split()[3]) > LARGEST:
            large.append(name)
    assert (len(reports), len(large)) == (421, 3), "Put a summary and the SHA-256 there instead of a raw report."
