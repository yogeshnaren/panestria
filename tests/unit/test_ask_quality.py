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


def in_the_tool(program: str) -> str:
    """Run a program that has loaded the tool. Its folder is not a package."""
    program = "import sys; sys.path.insert(0, 'tools/perf'); import quality\n" + program
    return subprocess.run([sys.executable, "-c", program], cwd=ROOT, capture_output=True, text=True, check=True).stdout


def test_e1_the_two_halves_ask_different_questions_of_the_same_kinds():
    shown = in_the_tool(
        "from collections import Counter\n"
        "for each in quality.rounds([]):\n"
        "    halves = [quality.half(each.golden.cases, late) for late in (False, True)]\n"
        "    assert not halves[0] & halves[1] and halves[0] | halves[1] == {case.id for case in each.golden.cases}\n"
        "    asked = [{case.question for case in each.golden.cases if case.id in names} for names in halves]\n"
        "    assert not asked[0] & asked[1]\n"
        "    kinds = [Counter((case.category, bool(case.replaced), len(case.context)) for case in each.golden.cases\n"
        "                     if case.id in names) for names in halves]\n"
        "    assert all(abs(kinds[0][kind] - kinds[1][kind]) <= 1 for kind in kinds[0] | kinds[1]), kinds\n"
        "    print(each.name, *map(len, halves))\n"
    )
    assert shown.splitlines() == ["quality 55 55", "golden-own 27 25", "golden-all 27 25"]


def test_e1_a_variant_changes_identifiers_and_order_but_no_question_and_no_replaced_fact():
    in_the_tool(
        "normal, other = quality.rounds([]), quality.rounds([], 1)\n"
        "moved = 0\n"
        "for one, two in zip(normal, other, strict=True):\n"
        "    for case in one.golden.cases:\n"
        "        assert sorted(one.memories(case)) == sorted(two.memories(case))\n"
        "        assert two.memories(case) == quality.rounds([], 1)[other.index(two)].memories(case)\n"
        "        moved += one.memories(case) != two.memories(case)\n"
        "        assert not case.replaced or one.memories(case) == two.memories(case)\n"
        "        assert all(one.identifier('source', key) != two.identifier('source', key) for key in case.memory)\n"
        "assert moved > 50\n"
    )


def test_e1_only_with_its_option_every_question_is_asked_with_the_charter():
    shown = in_the_tool(
        "import json\n"
        "each = quality.rounds([])[0]\n"
        "chosen = {case.id for case in each.golden.cases[:3]}\n"
        "asked = []\n"
        "def ask(_provider, text):\n"
        "    asked.append('assistant_charter' in json.loads(text))\n"
        "    return 'Zig', 1.0, True\n"
        "quality.ask = ask\n"
        "quality.record(None, each, chosen, True)\n"
        "quality.record(None, each, chosen)\n"
        "print(*asked)\n"
    )
    assert shown.split() == ["True"] * 3 + ["False"] * 3


def test_e1_a_question_without_an_answer_is_asked_once_more_and_both_attempts_are_kept(tmp_path):
    shown = in_the_tool(
        "from pathlib import Path\n"
        "each = quality.rounds([])[0]\n"
        "case = next(case for case in each.golden.cases if case.id == 'fact-parser-3')\n"
        "replies = iter([('', None, False), ('Zig', 1.0, True)])\n"
        "quality.ask = lambda _provider, _text: next(replies)\n"
        "attempts = quality.record(None, each, {case.id})\n"
        "print([(given.attempt, given.answer, given.completed) for given in attempts])\n"
        f"folder = Path({str(tmp_path)!r})\n"
        "(folder / 'quality.jsonl').write_text(''.join(given.model_dump_json() + '\\n' for given in attempts))\n"
        "quality.show([each], folder, None)\n"
    )
    assert "[(1, '', False), (2, 'Zig', True)]" in shown and "1 of 1" in shown


def test_e1_a_folder_without_answers_and_two_sets_with_one_name_are_refused(tmp_path):
    same = "tests/fixtures/ask/quality-v1.json"
    for arguments in (("--grade", str(tmp_path)), ("--grade", str(tmp_path), "--set", same, "--set", same)):
        command = [sys.executable, "tools/perf/quality.py", *arguments]
        assert subprocess.run(command, cwd=ROOT, capture_output=True).returncode == 1
    # Said at once, not after every question has been asked.
    command = [sys.executable, "tools/perf/quality.py", "--compare", str(tmp_path)]
    refused = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
    assert refused.returncode == 1 and "no recorded answers" in refused.stderr
