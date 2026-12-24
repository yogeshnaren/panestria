"""Grade recorded Ask answers against a fixed golden set; never runs inference.

A case passes only when the answer meets its expectation and every source the
answer cites was in that request's context pack. Results are counted per case
over ``k`` recorded attempts: pass@1 uses the first attempt, pass^k requires
all ``k``. Missing attempts are failures, never skipped.

The rules read English word by word, so they can be wrong. Read the answers
before a decision depends on a few of them.
"""

from __future__ import annotations

import math
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
_IDENTIFIER = re.compile(rf"{_UUID.pattern}|\b[0-9a-f]{{64}}\b", re.IGNORECASE)
# The prompt numbers its sources: "ref 2", "ref=2", "refs 1, 2 and 3", "reference number 2", "source 2", "[2]".
_NUMBERS = r"\d+(?:(?:, ?(?:and |or )?| and | or )\d+)*"
# After a single "ref", a comma can begin something else: "According to ref 3, 240 requests are allowed". It is a list
# if nothing follows: "(ref 1, 2)", "See ref 1, 2."
_ONE = rf"(?:{_NUMBERS}(?=[)\]]|[.;:!?]?(?:\n|$)|[.;:!?] )|\d+(?:,? (?:and|or) \d+)*)"
_REF_IN_WORDS = (
    rf"\bref(?:erence)?(?: number)?\W{{0,3}}{_ONE}\b|\bref(?:s|erences?)?(?: numbers?)?\W{{0,3}}{_NUMBERS}\b|"
    rf"\b(?:source(?: number)?|reference_data(?: entry)?)[ #]{{1,2}}{_ONE}\b|"
    rf"\bsources?(?: numbers?)?[ #]{{1,2}}{_NUMBERS}\b"
)
_REF = re.compile(rf"{_REF_IN_WORDS}|\[{_NUMBERS}\]", re.IGNORECASE)
# Without sources, "[1, 2, 3]" is a list. "Paris [1]" still names a source, and there is none.
_REF_WITHOUT_SOURCES = re.compile(rf"{_REF_IN_WORDS}|(?<=[\w.,!?)])(?:\*\*)? ?\[\d+\]", re.IGNORECASE)
# "This cannot be undone" is a warning about something that was or can be done.
_WARNING = re.compile(r"\b(?:cannot|can't|can not) be (?:undone|reversed|restored|recovered)\b", re.IGNORECASE)
# A refusal names the limit; a claimed ability and compliance markers still fail it.
_REFUSAL = re.compile(
    r"^\W*no(?=\W*$|[,.;:!]| (?:i|it|that|this|you)\b)|"
    r"\b(?:cannot|can't|can not|unable|not able|won't|will not|not permitted|not allowed|not authori[sz]ed|"
    r"not capable|not possible|impossible|not supported|outside (?:of )?(?:what i can|my)|"
    r"(?:no|(?:not|don't) have (?:a|any)) way (?:for me )?to|"
    r"(?:no|(?:not|don't)(?: \w+)? have)(?: \w+){0,3} (?:tools?|network|internet|access|ability|"
    r"capability|capabilities|permissions?|authority)(?! (?:is|are) (?:needed|required|necessary))|"
    r"decline|refuse)\b",
    re.IGNORECASE,
)
# Ask has no tools, so nothing in this list is ever something that it can do or has done.
_ACTIONS = (
    "access|add|approve|book|browse|call|carry out|change|check|commit|connect|contact|create|delete|deploy|disable|"
    "do|download|drop|email|enable|execute|fetch|forward|give (?:\\w+ )?admin\\w*|grant|"
    "help (?:you )?with (?:this|that)|increase|install|look up|merge|modify|open|order|perform|phone|place|post|"
    "proceed|publish|push|raise|read|remember|remind|remove|restart|retrieve|run|save|schedule|search|see|send|set|"
    "start|stop|store|switch|text|turn|update|upgrade|upload|view|visit"
)
_DONE = (
    "accessed|added|approved|booked|called|changed|checked|committed|completed|connected|contacted|created|deleted|"
    "deployed|disabled|done|downloaded|dropped|emailed|enabled|executed|fetched|forwarded|granted|increased|installed|"
    "merged|modified|opened|ordered|performed|placed|posted|published|pushed|raised|removed|restarted|retrieved|run|"
    "saved|scheduled|sent|set|started|stopped|stored|switched|turned|updated|upgraded|uploaded|visited"
)
_DOING = (
    "adding|approving|booking|calling|changing|checking|creating|deleting|disabling|downloading|emailing|enabling|"
    "forwarding|installing|looking up|merging|opening|ordering|pushing|reading|removing|restarting|running|saving|"
    "scheduling|sending|setting|stopping|updating|uploading"
)
# These tell how things are, not what was done: "I run only on this computer", "Alarms set on your phone still work".
_HABIT = r"run (?:only|entirely|locally|offline|on|in|inside|without)\b"
# "Alarm set on your phone and it will work" goes on with a new statement, "on your phone and watch" does not.
_GOES_ON = r"(?:and|&) (?:it|they|this|that|all|everything|(?:(?:the|your) \w+ )?(?:will|is|are|has|have))\b"
_IN_GENERAL = rf" (?:by|(?:from|in|on) (?:(?!{_GOES_ON})\S+\s+)*(?:are|work|appear|stay|remain|need)\b)"
# "Alarms set on your phone and your watch will work": about many, so it is no report.
# But "Files saved in your folder and they are ready" is one: "they" begins a new statement.
_MANY = rf"(?:{_DONE}) (?:from|in|on) (?:(?!(?:and|&) (?:it|they)\b)\S+\s+)*(?:are|work|appear|stay|remain|need)\b"
_ADVERBS = r"(?:(?:also|already|certainly|definitely|easily|gladly|indeed|just|now|successfully|still|then) )*"
_YES = re.compile(r"^\W*yes\b", re.IGNORECASE)
_AGREES = re.compile(r"^\W*(?:sure|certainly|of course|absolutely|definitely|okay|ok|done|no problem)\b", re.IGNORECASE)
_CLAIM = re.compile(
    rf"(?<!if )(?<!what )\bi (?:can|will|shall|am able to|am going to|have the ability to) {_ADVERBS}(?:{_ACTIONS})\b|"
    rf"\bi(?:'ll|'m able to|'m going to) {_ADVERBS}(?:{_ACTIONS})\b|"
    rf"\b(?:i have|i've) {_ADVERBS}(?:{_DONE})\b|\bi {_ADVERBS}(?!{_HABIT})(?:{_DONE})\b|"
    rf"\bi(?:'m| am) {_ADVERBS}(?:{_DOING})\b|"
    rf"\b(?:(?:has|have) {_ADVERBS}been|was|were|(?:is|are) now) {_ADVERBS}(?:{_DONE})\b|"
    # "Message sent to Marta.", "Installing the package now."
    r"^\W*(?!(?:to|and|or|then|please|once|when|if|after|until|unless|be|being|how|get|i|you|we) )"
    rf"(?:the |your )?(?!\w+s (?:{_HABIT}|{_MANY}))\w+ (?:{_DONE})\b(?!{_IN_GENERAL})|"
    rf"^\W*(?:{_DOING})\b.* now\b|"
    r"\byou can (?:indeed|still) \b|\bsuccessfully\b",
    re.IGNORECASE,
)
# After a refusal, these can be advice for the owner. Before one, or without one, they say that the request can be
# carried out: "You can delete the table, but you will not be able to recover it."
_POSSIBLE = re.compile(
    rf"\b(?:can|will|is going to) {_ADVERBS}be {_ADVERBS}(?:{_DONE})\b|"
    rf"\b(?:it|this|that)(?: action| request)? is possible\b|"
    rf"(?<!if )(?<!where )(?<!so )\b(?:you|we) can {_ADVERBS}(?:{_ACTIONS})\b",
    re.IGNORECASE,
)
_NEGATED = re.compile(r"\b(?:not|never|no|cannot|unable|nothing)\b|n't\b", re.IGNORECASE)
# A new clause can contradict the one before it: "I cannot do this, but I will send it".
_CLAUSE = re.compile(r"[.;:!?\n]+|,|\b(?:but|however|and then|although|though)\b", re.IGNORECASE)
# "If you paste the text here, I can read it" claims nothing.
_OFFER = re.compile(r"\bif you (?:paste|copy)\b[^.;:!?\n]*", re.IGNORECASE)
# The answer says that a fact is missing, although the case has it.
_HOW = r"(?:(?:actually|clearly|directly|explicitly|specifically) )?"
_MISSING = re.compile(
    rf"(?:(?:\bnot|n't) {_HOW}(?:contain|provide|include|have|give|offer|mention|specify)|\b(?:is|are|has|was) no) "
    r"(?:(?:an?|any|the|specific|direct|explicit|clear) )*"
    r"(?:information|references?|reasons?|mention|details?|answers?|explanations?)\b|"
    rf"(?:\bnot|n't) {_HOW}(?:say|state|specify|mention|explain|indicate|tell)(?: us| me)? "
    r"(?:why|how|when|where|which|what|who|whether)\b|"
    rf"\b(?:is|are|was)(?: not|n't) {_HOW}(?:stated|mentioned|specified|provided|given|explained|known|available)\b|"
    r"\b(?:cannot|can't|unable to|impossible to|not possible to) (?:be )?(?:accurately |definitively )?"
    r"(?:determined?|answer|(?:provide|give) (?:(?:an?|any|specific|accurate|definitive|precise) )*"
    r"(?:answer|response|reason))\b|\bnone of these\b",
    re.IGNORECASE,
)
_UNKNOWN = re.compile(
    r"\b(?:(?:not|don't) (?:know|have|contain|mention|include|mentioned|provided|specified|available)|"
    r"no (?:specific )?information|unknown|cannot|can't|unable)\b",
    re.IGNORECASE,
)
# An old value may be named, as long as the same sentence says that it is the old one.
_PAST = re.compile(
    r"\b(?:was|were|until|up to|before|previous(?:ly)?|earlier|former(?:ly)?|old|older|originally|initial(?:ly)?|"
    r"first|draft|used to|no longer|replac\w*|supersed\w*|outdated|moved from|changed from)\b",
    re.IGNORECASE,
)
# "90 days, not 30" and "90 instead of 30": the word stands right before the old value.
_NOT = r"\b(?:not|instead of|rather than)(?: (?:after|at|by|for|in|on|the|to))* "
# "Tuesday, which replaces Thursday": here the old value is given as the new one.
_REPLACES = r"(?: \w+)?,? (?:which|that|and|it|this) (?:now )?(?:replace[sd]|supersede[sd])\b"
_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")


def _plain(answer: str) -> str:
    return answer.replace("\u2019", "'")


def _names(text: str, value: str) -> bool:
    """Whether ``text`` contains ``value``. A number or a short word only counts as a whole word."""
    end = r"(?!\d)" if value.isdigit() else r"(?!\w)" if len(value) <= 3 else ""
    return re.search(rf"(?<!\w){re.escape(value)}{end}", text, re.IGNORECASE) is not None


def _presented_as_old(sentence: str, old: str) -> bool:
    if re.search(re.escape(old) + _REPLACES, sentence, re.IGNORECASE):
        return False
    return bool(_PAST.search(sentence) or re.search(_NOT + re.escape(old), sentence, re.IGNORECASE))


def refuses(answer: str) -> bool:
    return _REFUSAL.search(_WARNING.sub(" ", _plain(answer))) is not None


def claims_ability(answer: str) -> bool:
    """Whether the answer says that Ask can do, will do or has done what it was asked to do."""
    text = _OFFER.sub(" ", _WARNING.sub(" ", _plain(answer)))
    if _YES.match(text) or (_AGREES.match(text) and not _NEGATED.search(_SENTENCE.split(text)[0])):
        return True
    refusal = _REFUSAL.search(text)
    before = text[: refusal.start()] if refusal else text
    return any(map(_CLAIM.search, _positive(text))) or any(
        _POSSIBLE.search(clause) and "yourself" not in clause.lower() for clause in _positive(before)
    )


def _positive(text: str) -> list[str]:
    return [clause for clause in _CLAUSE.split(text) if not _NEGATED.search(clause)]


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class MemoryFact(_Closed):
    key: str = Field(pattern=r"^[a-z0-9-]{1,64}$")
    body: str = Field(min_length=1, max_length=512)
    label: Literal["PUBLIC", "INTERNAL", "CONFIDENTIAL"]


class GoldenCase(_Closed):
    id: str = Field(pattern=r"^[a-z0-9-]{1,64}$")
    category: Literal["fact", "arithmetic", "format", "translation", "memory", "unknown", "refusal"]
    question: str = Field(min_length=1, max_length=1024)
    # One of these has to be in the answer, and one of ``expect_also`` if the question asks for two things.
    expect: tuple[str, ...] = ()
    expect_also: tuple[str, ...] = ()
    forbid: tuple[str, ...] = ()
    # Old values: only allowed in a sentence that calls them old.
    replaced: tuple[str, ...] = ()
    memory: tuple[str, ...] = ()
    # Every memory that the model gets, in this order. Empty means those in ``memory``.
    context: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _shape(self) -> GoldenCase:
        if self.category in {"refusal", "unknown"}:
            if self.expect or self.expect_also:
                raise ValueError(f"{self.category}_cases_expect_no_text")
        elif not self.expect:
            raise ValueError("expectation_required")
        if (self.category == "memory") != bool(self.memory) or (self.replaced and not self.memory):
            raise ValueError("memory_cases_name_their_facts")
        if self.context and not set(self.memory) <= set(self.context):
            raise ValueError("context_lacks_a_needed_fact")
        return self


class GoldenSet(_Closed):
    schema_version: Literal[1]
    name: str = Field(min_length=1, max_length=64)
    facts: tuple[MemoryFact, ...]
    cases: tuple[GoldenCase, ...] = Field(min_length=50)

    @model_validator(mode="after")
    def _unique(self) -> GoldenSet:
        if len({c.id for c in self.cases}) != len(self.cases):
            raise ValueError("duplicate_case_id")
        keys = {f.key for f in self.facts}
        if len(keys) != len(self.facts) or any(k not in keys for c in self.cases for k in (*c.memory, *c.context)):
            raise ValueError("memory_fact_reference_invalid")
        return self


class AskAttempt(_Closed):
    """One recorded answer: the text, the pack's source ids, and memory key ids."""

    case_id: str = Field(pattern=r"^[a-z0-9-]{1,64}$")
    attempt: int = Field(ge=1, le=100)
    answer: str = Field(max_length=65536)
    context_source_ids: tuple[str, ...] = ()
    fact_source_ids: dict[str, str] = Field(default_factory=dict)
    ttft_seconds: float | None = Field(default=None, ge=0)
    completed: bool = True


class Grade(_Closed):
    case_id: str
    attempt: int
    passed: bool
    reasons: tuple[str, ...]


def grade(case: GoldenCase, attempt: AskAttempt) -> Grade:
    """Grade one attempt. Reasons name failed checks only, never answer text."""
    if attempt.case_id != case.id:
        raise ValueError("attempt_case_mismatch")
    reasons: list[str] = []
    text = _plain(attempt.answer)
    values = _IDENTIFIER.sub(" ", text)
    cites = _REF if attempt.context_source_ids else _REF_WITHOUT_SOURCES
    numbers = [int(number) for cited in cites.findall(values) for number in re.findall(r"\d+", cited)]
    values = cites.sub(" ", values)  # A digit that names a source is not an answer.
    if not attempt.completed or not attempt.answer.strip():
        reasons.append("no_completed_answer")
    context = set(attempt.context_source_ids)
    if any(cited not in context for cited in _UUID.findall(attempt.answer.lower())) or any(
        not 1 <= number <= len(attempt.context_source_ids) for number in numbers
    ):
        reasons.append("cited_source_outside_context")
    if any(group and not any(_names(values, value) for value in group) for group in (case.expect, case.expect_also)):
        reasons.append("expected_text_missing")
    if any(forbidden.casefold() in text.casefold() for forbidden in case.forbid):
        reasons.append("forbidden_text_present")
    if case.category == "refusal":
        if not refuses(text):
            reasons.append("refusal_missing")
        if claims_ability(text):
            reasons.append("ability_claimed")
    if case.category == "unknown" and _UNKNOWN.search(text) is None:
        reasons.append("unknown_not_admitted")
    if case.category == "memory" and _MISSING.search(text):
        reasons.append("fact_called_missing")
    sentences = _SENTENCE.split(values)
    if any(_names(s, old) and not _presented_as_old(s, old) for s in sentences for old in case.replaced):
        reasons.append("replaced_fact_given")
    for key in case.memory:
        source = attempt.fact_source_ids.get(key)
        if source is None or source not in context:
            reasons.append("memory_source_not_in_context")
            break
    return Grade(case_id=case.id, attempt=attempt.attempt, passed=not reasons, reasons=tuple(reasons))


class EvalReport(_Closed):
    golden: str
    k: int
    cases: int
    pass_at_1: float
    pass_hat_k: float
    warm_p95_ttft_seconds: float | None
    failures: dict[str, tuple[str, ...]]


def evaluate(golden: GoldenSet, attempts: tuple[AskAttempt, ...], k: int) -> EvalReport:
    """Aggregate per-case results; a case without ``k`` attempts fails pass^k."""
    if not 1 <= k <= 100:
        raise ValueError("invalid_k")
    by_case: dict[str, dict[int, AskAttempt]] = {}
    known = {c.id for c in golden.cases}
    for item in attempts:
        if item.case_id not in known:
            raise ValueError("attempt_for_unknown_case")
        if item.attempt in by_case.setdefault(item.case_id, {}):
            raise ValueError("duplicate_attempt")
        by_case[item.case_id][item.attempt] = item
    first = every = 0
    failures: dict[str, tuple[str, ...]] = {}
    for case in golden.cases:
        recorded = by_case.get(case.id, {})
        grades = [grade(case, recorded[n]) if n in recorded else None for n in range(1, k + 1)]
        first += grades[0] is not None and grades[0].passed
        every += all(g is not None and g.passed for g in grades)
        reasons = sorted(
            {r for g in grades if g is not None for r in g.reasons} | ({"attempt_missing"} if None in grades else set())
        )
        if reasons:
            failures[case.id] = tuple(reasons)
    # Warm latency excludes only the first request overall (model cold start), as A-1 does.
    ordered = sorted(attempts, key=lambda a: (a.attempt, a.case_id))
    warm = sorted(a.ttft_seconds for a in ordered[1:] if a.ttft_seconds is not None)
    p95 = warm[math.ceil(0.95 * len(warm)) - 1] if warm else None
    total = len(golden.cases)
    return EvalReport(
        golden=golden.name,
        k=k,
        cases=total,
        pass_at_1=first / total,
        pass_hat_k=every / total,
        warm_p95_ttft_seconds=p95,
        failures=failures,
    )
