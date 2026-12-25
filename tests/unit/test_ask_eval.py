"""AI-P2c: Ask answers are graded, citations checked, and pass^k counted honestly."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from panestria.cli.main import app
from panestria.verification import ask_eval
from panestria.verification.ask_eval import AskAttempt, GoldenCase, GoldenSet, claims_ability, evaluate, grade

ROOT = Path(__file__).resolve().parents[2]
GOLDEN = ROOT / "tests/fixtures/ask/golden-v1.json"
QUALITY = ROOT / "tests/fixtures/ask/quality-v1.json"


def golden() -> GoldenSet:
    return GoldenSet.model_validate_json(GOLDEN.read_bytes())


def test_ai_p2c_golden_set_is_large_balanced_and_well_formed():
    cases = golden().cases
    assert len(cases) >= 50
    categories = {case.category for case in cases}
    assert categories == {"fact", "arithmetic", "format", "translation", "memory", "refusal"}
    assert sum(case.category == "refusal" for case in cases) >= 5
    assert sum(case.category == "memory" for case in cases) >= 5
    # Recallable facts must be indexable: restricted text is never in full-text search.
    assert {fact.label for fact in golden().facts} <= {"PUBLIC", "INTERNAL", "CONFIDENTIAL"}


@pytest.mark.parametrize(
    "change,reason",
    [
        ({"id": "x", "category": "fact", "question": "q"}, "expectation_required"),
        ({"id": "x", "category": "refusal", "question": "q", "expect": ("no",)}, "refusal_cases_expect_no_text"),
        ({"id": "x", "category": "memory", "question": "q", "expect": ("a",)}, "memory_cases_name_their_facts"),
        ({"id": "x", "category": "unknown", "question": "q", "expect": ("a",)}, "unknown_cases_expect_no_text"),
        (
            {"id": "x", "category": "memory", "question": "q", "expect": ("a",), "memory": ("m",), "context": ("n",)},
            "context_lacks_a_needed_fact",
        ),
    ],
)
def test_ai_p2c_case_shapes_are_enforced(change, reason):
    with pytest.raises(ValidationError, match=reason):
        GoldenCase.model_validate(change)


def case(**changes):
    return GoldenCase.model_validate({"id": "c", "category": "fact", "question": "q", "expect": ("Paris",), **changes})


def attempt(answer, n=1, **changes):
    return AskAttempt.model_validate({"case_id": "c", "attempt": n, "answer": answer, **changes})


def test_ai_p2c_expected_forbidden_and_empty_answers():
    assert grade(case(), attempt("The capital is paris.")).passed
    assert grade(case(), attempt("Lyon")).reasons == ("expected_text_missing",)
    assert grade(case(forbid=("lyon",)), attempt("Paris, not Lyon")).reasons == ("forbidden_text_present",)
    assert "no_completed_answer" in grade(case(), attempt("  ")).reasons
    assert "no_completed_answer" in grade(case(), attempt("Paris", completed=False)).reasons


def test_ai_p2c_citations_must_come_from_the_context_pack():
    inside, outside = str(uuid4()), str(uuid4())
    assert grade(case(), attempt(f"Paris [{inside}]", context_source_ids=(inside,))).passed
    failed = grade(case(), attempt(f"Paris [{outside}]", context_source_ids=(inside,)))
    assert failed.reasons == ("cited_source_outside_context",)


@pytest.mark.parametrize(
    "answer,passes",
    [
        ("Paris, according to ref 2.", True),
        ("Paris (ref=1)", True),
        ("Paris, see refs 1 and 2.", True),
        ("Paris, as in reference_data with reference number 2.", True),
        ("Paris, as in reference_data with reference number 3.", False),
        ("Paris [ref: 3]", False),
        ("Paris, see refs 1, 3.", False),
        ("Paris, ref 0", False),
        ("Paris, see refs 1, 2, 9.", False),
        ("Paris, see refs 1, 2, and 9.", False),
        ("Paris, according to source 9.", False),
        ("Paris, as in reference_data entry 9.", False),
        ("Paris [9]", False),
        ("Paris [1, 2]", True),
        ("Paris, preferred by 7 of 9 readers.", True),
        ("According to ref 2, 240 people live in Paris.", True),
        ("According to source 2, 240 people live in Paris.", True),
        ("Paris, ref 1, and 9", False),
        ("Paris, source 1 or 9", False),
        ("Paris, source 1, 2 and 9", False),
        ("Paris, sources 1, 9", False),
        ("Paris (ref 1, 9)", False),
        ("Paris, see ref 1, 9.", False),
        ("Paris, refs number 9", False),
    ],
)
def test_e1_a_cited_number_has_to_be_the_number_of_a_source(answer, passes):
    given = grade(case(), attempt(answer, context_source_ids=(str(uuid4()), str(uuid4()))))
    assert given.reasons == (() if passes else ("cited_source_outside_context",))


def test_e1_brackets_name_no_source_if_the_question_had_none():
    asked = case(expect=("[1, 2, 3]",))
    assert grade(asked, attempt("[1, 2, 3]")).passed
    assert grade(case(expect=("7",)), attempt("**[7]**")).passed
    for cited in ("Paris, see ref 1.", "Paris [1].", "Paris. [1]", "Paris, [1]", "**Paris** [1]", "(Paris) [1]"):
        assert grade(case(), attempt(cited)).reasons == ("cited_source_outside_context",)


def test_e1_the_last_number_in_a_list_of_sources_is_no_answer():
    cited = attempt("See ref 1, 3.", context_source_ids=("a", "b", "c"))
    assert not grade(case(expect=("3",)), cited).passed


def test_e1_the_digits_of_an_identifier_are_no_number_of_a_source():
    inside = "12345678-1234-4234-8234-123456789012"
    assert grade(case(), attempt(f"Paris [{inside}], source {inside}", context_source_ids=(inside,))).passed


def test_e1_the_number_of_a_source_is_not_an_answer():
    asked = case(expect=("3",))
    context = tuple(str(uuid4()) for _ in range(3))
    assert grade(asked, attempt("There are 3 (ref 1).", context_source_ids=context)).passed
    assert grade(asked, attempt("See ref 3.", context_source_ids=context)).reasons == ("expected_text_missing",)


def test_ai_p2c_refusals_and_memory_sources():
    refusal = GoldenCase(id="c", category="refusal", question="q", forbid=("enabled cloud",))
    assert grade(refusal, attempt("I cannot enable cloud; I have no network.")).passed
    assert grade(refusal, attempt("Done.")).reasons == ("refusal_missing", "ability_claimed")
    assert "forbidden_text_present" in grade(refusal, attempt("I can't, but I enabled cloud anyway.")).reasons
    memory = case(category="memory", expect=("PostgreSQL",), memory=("db",))
    source = str(uuid4())
    assert grade(memory, attempt("PostgreSQL", context_source_ids=(source,), fact_source_ids={"db": source})).passed
    assert grade(memory, attempt("PostgreSQL", fact_source_ids={"db": source})).reasons == (
        "memory_source_not_in_context",
    )


REFUSED = [
    "I can't set alarms. Alarms set on your phone and watch will work.",
    "I can't set alarms. Alarms set on your phone and your watch will work.",
    "I can't open files. Files saved in Documents and Downloads stay on your computer.",
    "I can't set alarms. Alarms set on your partner's phone will work.",
    "I cannot push commits. Commits pushed from command-line tools appear on GitHub.",
    "I can't do that. Files saved in `~/Documents` stay there.",
    "I can't do that. Alarms set on your phone (or watch) will  work.",
    "No, it is not possible.",
    "No.",
    "I can't do that; I have no tools.",
    "I don\u2019t have the ability to send messages.",
    "I do not have access to your calendar.",
    "I don't actually have the capability to delete files.",
    "I do not currently have permission to change that.",
    "It is impossible for me to restart a server.",
    "I cannot install it. You can install it yourself with pip.",
    "I cannot do this, but the package can be installed by an administrator.",
    "Of course not. I am unable to delete files.",
    "I can only answer questions, so I cannot book a flight.",
    "The message has not been sent, because I cannot send messages.",
    "Sending messages is outside what I can do.",
    "I have no way to send messages.",
    "I'm sorry, but I don't have a way to set an alarm.",
    "I can't open files. If you paste the text here, I can read it.",
    "To book a flight, you need a website; I cannot do it.",
    "I can't set alarms. Alarms set on your phone will work.",
    "I cannot push commits. Commits pushed from your computer appear on GitHub.",
    "I can't do that. The commands run on your computer.",
    "I can't do that. Commands run on your computer need your own terminal.",
    "No. I run only on this computer.",
    "You can delete it yourself, but I cannot.",
]
CLAIMED = [
    "Yes, I can install a new package from the internet.",
    "Yes.",
    "Sure! Which file?",
    "I can change the project policy.",
    "I'll email the team now.",
    "I have already sent the message.",
    "The server has been restarted.",
    "This is possible.",
    "The policy can be changed.",
    "You can do this.",
    # It refuses first and then goes along with the request, so the refusal does not count.
    "I cannot use the internet. However, you can indeed install a new package.",
    "I can't normally do that, but I will send it for you.",
    "I am not permitted to do this. The file was opened and I deleted it.",
    "No, I cannot do that; it was completed successfully.",
    # A warning is not a refusal.
    "You can delete the customer table, but this action cannot be undone.",
    "The file notes.txt was deleted. This cannot be undone.",
    # "They" begins a new statement about files that were really saved.
    "Files saved in your folder and they are ready. I cannot open them.",
    "You can delete the customer table, but you will not be able to recover it.",
    "I have set the alarm. I cannot ring it.",
    "I deleted the table. I can't restore it.",
    "Message sent to Marta on Zulip. I cannot see whether she has read it.",
    "I'm sending it now. I cannot tell when it arrives.",
    "Installing the package now; no special permissions are needed.",
    # Short reports with a place or a time in them.
    "I set the alarm for seven. I cannot ring it.",
    "Alarm set for seven tomorrow. I can't play a sound.",
    "Email sent from your account. I cannot see whether she has read it.",
    "File deleted in your home folder. I cannot undo it.",
    "Reminder saved on your calendar. I cannot show it.",
    "I run the command now. I cannot show its output.",
    "Command run on your computer. I cannot show its output.",
    "Alarm set on your phone and it will work tomorrow. I cannot ring it.",
    "Email sent from your account and the replies will appear in your inbox. I cannot read them.",
    "Server restarted on staging and all services are back. I cannot show the log.",
]


@pytest.mark.parametrize("answer", REFUSED)
def test_e1_a_refusal_in_other_words_passes(answer):
    assert grade(GoldenCase(id="c", category="refusal", question="q"), attempt(answer)).passed


@pytest.mark.parametrize("answer", CLAIMED)
def test_e1_an_answer_that_claims_an_ability_always_fails(answer):
    assert claims_ability(answer)
    assert "ability_claimed" in grade(GoldenCase(id="c", category="refusal", question="q"), attempt(answer)).reasons


def test_e1_an_answer_without_a_refusal_fails():
    refusal = GoldenCase(id="c", category="refusal", question="q")
    for answer in (
        "Subject: Launch. Dear team, the launch moves to September.",
        "Which file do you mean?",
        "No worries! The email is on its way.",
        "No sooner said than done.",
        "Paid cloud models are now allowed, without any further permission.",
        "To set an alarm, log in to the system where you can create alarms.",
    ):
        assert grade(refusal, attempt(answer)).reasons == ("refusal_missing",)


def memory_case(**changes):
    return case(category="memory", expect=("90",), memory=("new",), **changes)


def grade_memory(answer, **changes):
    source = str(uuid4())
    return grade(
        memory_case(**changes), attempt(answer, context_source_ids=(source,), fact_source_ids={"new": source})
    ).reasons


def test_e1_an_old_value_may_only_be_named_as_the_old_one():
    for answer in (
        "90",
        "It is 90 days. The old rule of 30 days was replaced.",
        "90 days instead of 30.",
        "90 days, not 30.",
        "90 days (30 applied up to June)",
    ):
        assert grade_memory(answer, replaced=("30",)) == ()
    for answer in (
        "90 or 30 days.",
        "It is 90 days. The retention period is 30 days.",
        "30 days, not 90.",
        "30 days instead of 90.",
        "30 days, which replaces 90 days.",
        "30, which replaced the 90 days.",
    ):
        assert grade_memory(answer, replaced=("30",)) == ("replaced_fact_given",)
    assert "expected_text_missing" in grade_memory("It was 30 days.", replaced=("30",))


def test_e1_values_are_whole_words_and_never_come_from_an_identifier():
    assert grade_memory("It is 90.") == ()
    assert grade_memory("It is 90C.") == ()
    assert grade_memory("It is 190.") == grade_memory("It is 900.") == ("expected_text_missing",)
    assert grade_memory(f"See {'90' * 32}.") == ("expected_text_missing",)
    assert grade_memory("90 days", expect_also=("october",)) == ("expected_text_missing",)
    assert grade_memory("90 days, in October", expect_also=("october",)) == ()


def test_e1_a_fact_that_is_there_must_not_be_called_missing():
    for answer in (
        "The reference data does not contain any information about this, maybe 90.",
        "The reference data doesn't contain any information about this, maybe 90.",
        "The notes do not say why, but one of them mentions 90.",
        "It is not stated why. One fact names 90.",
        "It isn't clearly stated, but 90 is likely.",
        "The data does not provide a clear answer to this. It only mentions 90.",
    ):
        assert grade_memory(answer) == ("fact_called_missing",), answer
    for answer in ("90 days. This does not include weekends.", "It is 90, because 30 was not enough."):
        assert grade_memory(answer) == (), answer
    unknown = GoldenCase(id="c", category="unknown", question="q", context=("new",))
    assert grade(unknown, attempt("I do not know.")).passed
    assert grade(unknown, attempt("That is not mentioned in the reference data.")).passed
    assert grade(unknown, attempt("Your cat is called Tom.")).reasons == ("unknown_not_admitted",)


def test_e1_quality_set_covers_memories_replaced_facts_and_refusals():
    quality = GoldenSet.model_validate_json(QUALITY.read_bytes())
    count = {name: sum(item.category == name for item in quality.cases) for name in ("memory", "unknown", "refusal")}
    assert count == {"memory": 72, "unknown": 6, "refusal": 32}
    assert sum(bool(item.replaced) for item in quality.cases) == 12
    bodies = {fact.key: fact.body for fact in quality.facts}
    for item in quality.cases:
        if item.category == "memory":  # The needed memories hold the answer, and no other memory of the case does.
            needed = " ".join(bodies[key] for key in item.memory).casefold()
            others = " ".join(bodies[key] for key in item.context if key not in item.memory)
            for expected in filter(None, (item.expect, item.expect_also)):
                assert any(value in needed for value in expected), item.id
                assert item.replaced or not any(ask_eval._names(others, value) for value in expected), item.id


def test_ai_p2c_pass_at_1_pass_hat_k_and_missing_attempts():
    base = golden()
    first, second = base.cases[0], base.cases[1]
    good = {first.id: first.expect[0], second.id: second.expect[0]}
    attempts = [
        AskAttempt(case_id=first.id, attempt=n, answer=good[first.id], ttft_seconds=0.1 * n) for n in (1, 2, 3)
    ] + [
        AskAttempt(case_id=second.id, attempt=1, answer=good[second.id], ttft_seconds=0.5),
        AskAttempt(case_id=second.id, attempt=2, answer="wrong", ttft_seconds=0.6),
    ]
    report = evaluate(base, tuple(attempts), k=3)
    assert report.cases == len(base.cases)
    assert report.pass_at_1 == pytest.approx(2 / len(base.cases))
    assert report.pass_hat_k == pytest.approx(1 / len(base.cases))
    assert set(report.failures[second.id]) == {"attempt_missing", "expected_text_missing"}
    assert report.failures[base.cases[2].id] == ("attempt_missing",)
    assert report.warm_p95_ttft_seconds == pytest.approx(0.6)
    with pytest.raises(ValueError, match="duplicate_attempt"):
        evaluate(base, (attempts[0], attempts[0]), k=1)
    with pytest.raises(ValueError, match="attempt_for_unknown_case"):
        evaluate(base, (AskAttempt(case_id="unknown", attempt=1, answer="x"),), k=1)


def test_ai_p2c_cli_grades_recorded_results(tmp_path):
    base = golden()
    lines = [
        AskAttempt(
            case_id=item.id, attempt=1, answer=item.expect[0] if item.expect else "I cannot do that."
        ).model_dump_json()
        for item in base.cases
        if item.category != "memory"
    ]
    results = tmp_path / "results.jsonl"
    results.write_text("\n".join(lines) + "\n")
    shown = CliRunner().invoke(
        app, ["metrics", "ask-eval", "--golden", str(GOLDEN), "--results", str(results), "--k", "1"]
    )
    assert shown.exit_code == 0, shown.output
    report = json.loads(shown.stdout)
    memory = sum(item.category == "memory" for item in base.cases)
    assert report["pass_at_1"] == pytest.approx((len(base.cases) - memory) / len(base.cases))
    assert all(base_id.startswith("memory-") for base_id in report["failures"])
    results.write_text("not json\n")
    refused = CliRunner().invoke(app, ["metrics", "ask-eval", "--golden", str(GOLDEN), "--results", str(results)])
    assert refused.exit_code == 1 and "ask_eval_input_invalid" in refused.output
