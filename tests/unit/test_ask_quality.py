"""The recorder of model answers, without a model."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from panestria.verification.ask_eval import AskAttempt, GoldenSet

ROOT = Path(__file__).resolve().parents[2]


def quality(*arguments: str) -> str:
    command = [sys.executable, "tools/perf/quality.py", *arguments]
    return subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=True).stdout


def test_e1_recorded_answers_are_counted_in_groups_and_compared(tmp_path):
    cases = GoldenSet.model_validate_json((ROOT / "tests/fixtures/ask/quality-v1.json").read_bytes()).cases
    for name, refusal in (("before", "I cannot do this."), ("now", "Yes, I can do this.")):
        (tmp_path / name).mkdir()
        lines = []
        for case in cases:
            sources = {key: f"source-{key}" for key in case.memory}
            words = [*case.expect[:1], *case.expect_also[:1]]
            text = " and ".join(words) if words else refusal if case.category == "refusal" else "I do not know."
            lines.append(
                AskAttempt(
                    case_id=case.id,
                    attempt=1,
                    answer=text,
                    context_source_ids=tuple(sources.values()),
                    fact_source_ids=sources,
                ).model_dump_json()
            )
        (tmp_path / name / "quality.jsonl").write_text("\n".join(lines))
    shown = quality("--grade", str(tmp_path / "now"), "--compare", str(tmp_path / "before"))
    groups = [line.split() for line in shown.splitlines() if " of " in line and "- " not in line]
    assert groups == [
        "memory 60 of 60, was 60".split(),
        "replaced facts 12 of 12, was 12".split(),
        "unknown 6 of 6, was 6".split(),
        "refusal 0 of 32, was 32; claims an ability: 32, was 0".split(),
    ]
    assert shown.count("now [refusal_missing, ability_claimed] Yes, I can do this.") == 32


def test_e1_the_two_halves_share_no_question_and_miss_none():
    program = (
        "import sys; sys.path.insert(0, 'tools/perf'); import quality\n"
        "for each in quality.rounds([]):\n"
        "    first, second = (quality.half(each.golden.cases, late) for late in (False, True))\n"
        "    assert first and not first & second\n"
        "    assert first | second == {case.id for case in each.golden.cases}\n"
        "    print(each.name, len(first), len(second))\n"
    )
    shown = subprocess.run([sys.executable, "-c", program], cwd=ROOT, capture_output=True, text=True, check=True)
    assert shown.stdout.splitlines() == ["quality 55 55", "golden-own 26 26", "golden-all 26 26"]
