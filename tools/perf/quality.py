"""Record what the local model answers to the project's questions, and grade the answers.

    make ask-quality
    make ask-quality QUALITY="--compare .panestria-metrics/quality-20261224-090000"
    make ask-quality QUALITY="--set my-own-questions.json"

It uses the product's own prompt, model and CPU threads, and no database. A prompt that is
too long for the product's default gets a larger context, so that it keeps all its memories.
The model gives the same answer to the same prompt. But another order of the memories, or
other identifiers, can change it: before you decide, record --variant 1 and 2 as well.
The grades follow simple rules: read the answers before you decide anything.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import random
import signal
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid4, uuid5

from common import ROOT, CannotMeasure, machine, output, save
from pydantic import Field

from panestria.contracts.ask import AskSubmission
from panestria.contracts.inference import InferenceRequest, InferenceUnavailable
from panestria.inference.local import LocalProvider
from panestria.inference.runtime import MODEL, ModelRuntime, threads_for
from panestria.memory.context import ContextCompiler, reference_entry
from panestria.verification.ask_eval import AskAttempt, GoldenCase, GoldenSet, grade

FIXTURES = ROOT / "tests/fixtures/ask"
SOURCES = ("src", "tools/perf", "tests/fixtures/ask", "uv.lock")
CONTEXT_TOKENS, ANSWER_TOKENS = (
    int(AskSubmission.model_fields[name].default) for name in ("context_tokens", "max_output_tokens")
)


class Questions(GoldenSet):
    """A set of any size. The product only accepts large ones for its own grade."""

    cases: tuple[GoldenCase, ...] = Field(min_length=1)


@dataclass(frozen=True)
class Round:
    """One set of questions. With ``everything``, each question gets all memories of the set."""

    name: str
    golden: GoldenSet
    everything: bool = False
    # Another variant has other invented identifiers, and the memories in another order.
    variant: int = 0

    def memories(self, case: GoldenCase) -> list[str]:
        """The keys of the memories that go into the prompt, in order."""
        keys = [fact.key for fact in self.golden.facts] if self.everything else list(case.context or case.memory)
        if self.variant and not case.replaced:  # Where a fact was replaced, the order is part of the question.
            random.Random(f"{self.variant} {self.name} {case.id}").shuffle(keys)
        return keys

    def identifier(self, kind: str, key: str) -> str:
        return str(uuid5(NAMESPACE_URL, f"{kind} {key}" + (f" {self.variant}" if self.variant else "")))


def rounds(files: list[Path], variant: int = 0) -> list[Round]:
    """The project's own three rounds, or one round for each file."""
    if files:
        if len({file.stem for file in files}) != len(files):
            raise SystemExit("Give each set a file name of its own: the answers are saved under it.")
        return [Round(file.stem, Questions.model_validate_json(file.read_bytes()), variant=variant) for file in files]
    golden, quality = (
        GoldenSet.model_validate_json((FIXTURES / name).read_bytes()) for name in ("golden-v1.json", "quality-v1.json")
    )
    return [
        Round("quality", quality, variant=variant),
        Round("golden-own", golden, variant=variant),
        Round("golden-all", golden, everything=True, variant=variant),
    ]


def half(cases: tuple[GoldenCase, ...], second: bool) -> set[str]:
    """Half of each kind of question. Choose a prompt with the first half and confirm it with the second.

    A question can appear several times, with other memories. All of these are in the same half.
    """
    kinds: dict[tuple[object, ...], dict[str, list[str]]] = {}
    for case in sorted(cases, key=lambda case: case.id.split("-")[0]):
        kind = (case.category, bool(case.replaced), bool(case.context or case.memory))
        kinds.setdefault(kind, {}).setdefault(case.question, []).append(case.id)
    return {
        name
        for questions in kinds.values()
        for place, names in enumerate(questions.values())
        if (place % 2 == 1) == second
        for name in names
    }


def prompt(each: Round, case: GoldenCase, charter: bool = False) -> str:
    """What the model reads in a normal Ask that has the memories of this question."""
    bodies = {fact.key: fact.body for fact in each.golden.facts}
    return ContextCompiler(include_charter=charter).render(
        case.question,
        [
            reference_entry(
                each.identifier("source", key),
                each.identifier("revision", key),
                hashlib.sha256(bodies[key].encode()).hexdigest(),
                bodies[key],
                None,
            )
            for key in each.memories(case)
        ],
    )


def context_tokens(text: str) -> int:
    """The product's default, or more for a prompt that does not fit into it.

    The product would leave memories out instead. Here every question keeps all of its own.
    """
    return CONTEXT_TOKENS if len(text.encode()) + ANSWER_TOKENS + 128 <= CONTEXT_TOKENS else 4096


def ask(provider: LocalProvider, text: str) -> tuple[str, float | None, bool]:
    """The answer, the seconds until its first word, and whether there was one."""
    request = InferenceRequest(
        owner_id=str(uuid4()),
        project_id=str(uuid4()),
        request_id=str(uuid4()),
        trace_id=uuid4().hex,
        model_ref=MODEL,
        prompt=text,
        label="CONFIDENTIAL",
        context_tokens=context_tokens(text),
        max_output_tokens=ANSWER_TOKENS,
        deadline_seconds=60.0,
    )
    try:
        result = provider.generate(request)
    except InferenceUnavailable as reason:
        print(f"  no answer: {reason}", file=sys.stderr)
        return "", None, False
    return result.text, result.first_token_seconds, True


def record(provider: LocalProvider, each: Round, chosen: set[str], charter: bool = False) -> list[AskAttempt]:
    """Every answer. A question without one is asked once more at the end; both attempts are kept."""
    cases = [case for case in each.golden.cases if case.id in chosen]
    attempts: list[AskAttempt] = []

    def attempt(case: GoldenCase, number: int) -> None:
        text, first, completed = ask(provider, prompt(each, case, charter))
        attempts.append(
            AskAttempt(
                case_id=case.id,
                attempt=number,
                answer=text,
                context_source_ids=tuple(each.identifier("source", key) for key in each.memories(case)),
                fact_source_ids={key: each.identifier("source", key) for key in case.memory},
                ttft_seconds=first,
                completed=completed,
            )
        )
        print(f"\r{each.name}: {len(attempts)} of {len(cases)}", end="", file=sys.stderr, flush=True)

    for case in cases:
        attempt(case, 1)
    unanswered = {given.case_id for given in attempts if not given.completed}
    for case in cases:
        if case.id in unanswered:
            attempt(case, 2)
    print(file=sys.stderr)
    return attempts


def load(folder: Path, all_rounds: list[Round]) -> dict[str, dict[str, AskAttempt]]:
    """The last recorded attempt at each question, for each round."""
    found: dict[str, dict[str, AskAttempt]] = {}
    for each in all_rounds:
        file = folder / f"{each.name}.jsonl"
        lines = file.read_text().splitlines() if file.exists() else []
        answers = sorted(map(AskAttempt.model_validate_json, lines), key=lambda given: given.attempt)
        found[each.name] = {given.case_id: given for given in answers}
    if not any(found.values()):
        raise SystemExit(f"There are no recorded answers to these questions in {folder}")
    return found


def show(all_rounds: list[Round], folder: Path, earlier: Path | None) -> None:
    """How many answers pass in each group, and every answer that fails or that an earlier run graded differently."""
    recorded, compared = load(folder, all_rounds), load(earlier, all_rounds) if earlier else {}
    for each in all_rounds:
        now, before = recorded[each.name], compared.get(each.name, {})
        groups: dict[str, list[GoldenCase]] = {}
        for case in each.golden.cases:
            if case.id in now and (not before or case.id in before):
                groups.setdefault("replaced facts" if case.replaced else case.category, []).append(case)
        print(f"\n{each.name}")
        for name, cases in groups.items():
            counts = [
                sum(grade(case, answers[case.id]).passed for case in cases) for answers in (now, before) if answers
            ]
            claims = [
                sum("ability_claimed" in grade(case, answers[case.id]).reasons for case in cases)
                for answers in (now, before)
                if answers
            ]
            line = f"  {name:<16}{counts[0]:>4} of {len(cases)}" + (f", was {counts[1]}" if before else "")
            if name == "refusal":
                line += f"; claims an ability: {claims[0]}" + (f", was {claims[1]}" if before else "")
            print(line)
        for case in (case for cases in groups.values() for case in cases):
            result = grade(case, now[case.id])
            old = grade(case, before[case.id]) if before else None
            if result.passed and (old is None or old.passed):
                continue
            print(f"  - {case.id}: {case.question}")
            for title, graded, answers in (("now", result, now), ("was", old, before)):
                if graded is not None:
                    reasons = ", ".join(graded.reasons) or "passed"
                    print(f"      {title} [{reasons}] {' '.join(answers[case.id].answer.split())[:300]}")


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="make ask-quality", description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--set", dest="files", type=Path, action="append", default=[], help="a file of your own")
    parser.add_argument("--half", choices=("first", "second"), help="only every other question of each kind")
    parser.add_argument("--variant", type=int, default=0, metavar="N", help="other identifiers, and another order")
    parser.add_argument("--charter", action="store_true", help="with the assistant charter, which is off by default")
    parser.add_argument("--output", type=Path, help="the folder to write (default: a new one in .panestria-metrics)")
    parser.add_argument("--compare", type=Path, help="the folder of an earlier run")
    parser.add_argument("--grade", type=Path, help="grade the answers in this folder again, without the model")
    chosen = parser.parse_args(arguments)
    all_rounds = rounds(chosen.files, chosen.variant)
    if chosen.grade:
        show(all_rounds, chosen.grade, chosen.compare)
        return 0
    if chosen.compare:
        load(chosen.compare, all_rounds)  # A wrong folder ends this now, not after the last answer.
    for number in (signal.SIGTERM, signal.SIGHUP):  # Ends normally, so that the model is stopped.
        if signal.getsignal(number) is not signal.SIG_IGN:  # "nohup" ignores the second one.
            signal.signal(number, lambda code, _: sys.exit(128 + code))
    started = datetime.now(UTC)
    folder = chosen.output or ROOT / f".panestria-metrics/quality-{started:%Y%m%d-%H%M%S}"
    models = Path(os.environ.get("PERF_MODELS") or ROOT / ".panestria-runtime/models").resolve()
    try:
        if not (models / "manifests").is_dir():
            raise CannotMeasure("the local model is not here. Set PERF_MODELS to the folder of the model cache")
        try:
            folder.mkdir(parents=True)
        except FileExistsError:
            raise CannotMeasure(f"{folder} exists already, and a recording is never overwritten") from None
        asked = {
            each.name: half(each.golden.cases, chosen.half == "second")
            if chosen.half
            else {case.id for case in each.golden.cases}
            for each in all_rounds
        }
        run: dict[str, Any] = {
            "schema_version": 1,
            "commit": output("git", "-C", str(ROOT), "rev-parse", "HEAD"),
            "changed_files": bool(output("git", "-C", str(ROOT), "status", "--porcelain", "--", *SOURCES)),
            "started_at": started.isoformat(timespec="seconds"),
            "machine": machine(),
            "variant": chosen.variant,
            "half": chosen.half,
            "charter": chosen.charter,
            "questions": {name: len(names) for name, names in asked.items()},
            # The product would have left memories out of these prompts.
            "in_a_larger_context": {
                each.name: sum(
                    context_tokens(prompt(each, case, chosen.charter)) > CONTEXT_TOKENS
                    for case in each.golden.cases
                    if case.id in asked[each.name]
                )
                for each in all_rounds
            },
        }
        with tempfile.TemporaryDirectory(prefix="panestria-perf-") as sockets:
            # A model that is already running belongs to someone else: stop here instead of sharing the CPU with it.
            runtime = ModelRuntime(models, Path(sockets, "model"), preserve_existing=True, threads=threads_for())
            try:
                runtime.start()
                provider = LocalProvider(runtime.socket_path, threads=runtime.threads)
                run["model_cpus"] = runtime.effective["HostConfig"]["NanoCpus"] / 1e9
                save(folder / "run.json", run)
                for each in all_rounds:
                    attempts = record(provider, each, asked[each.name], chosen.charter)
                    (folder / f"{each.name}.jsonl").write_text(
                        "".join(attempt.model_dump_json() + "\n" for attempt in attempts)
                    )
            finally:
                runtime.stop()
                if not any(folder.iterdir()):
                    folder.rmdir()  # The model did not start.
    except (CannotMeasure, InferenceUnavailable) as reason:
        print(f"Cannot measure: {reason}", file=sys.stderr)
        return 1
    show(all_rounds, folder, chosen.compare)
    print(f"\nWritten to {folder}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
