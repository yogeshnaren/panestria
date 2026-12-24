"""E35: no new raw test reports in Git, and the old ones stay as they are. See docs/TASK_PR_WORKFLOW.md."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
LARGEST = 256 * 1024
# The content and the names of 421 raw reports and three large files, as they were on 2026-12-24.
KEPT = "8c4285b733ce2163788c31a846561daf9e929f55aac4145887c130adcb1a976f"


@pytest.mark.skipif(not (ROOT / ".git").exists(), reason="An unpacked source archive has no history to compare.")
def test_evidence_gets_no_new_raw_reports_and_keeps_the_old_ones() -> None:
    listing = subprocess.run(
        ("git", "ls-tree", "-r", "-l", "-z", "HEAD", "evidence"), cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    kept = []
    for entry in listing.rstrip("\0").split("\0"):
        facts, name = entry.split("\t")
        _, _, content, size = facts.split()
        if name.lower().endswith((".xml", ".log")) or int(size) > LARGEST:
            kept.append(f"{content} {name}\n")
    assert hashlib.sha256("".join(sorted(kept)).encode()).hexdigest() == KEPT, (
        f"evidence/ has {len(kept)} raw reports and files of more than 256 KiB; it had 424. Do not add one: put a"
        " summary and its SHA-256 there. Do not change, rename or remove an old one either."
    )
