"""Record what the local model answers to the project's questions, and grade the answers.

    make ask-quality
    make ask-quality QUALITY="--compare .panestria-metrics/quality-20261224-090000"
    make ask-quality QUALITY="--set my-own-questions.json"

It uses the product's own prompt, model and limits, only the CPU, and no database.
The model gives the same answer to the same prompt, so each question is asked once.
The grades follow simple rules: read the answers before you decide anything.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import signal
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5

from common import ROOT, CannotMeasure, machine, output, save
from pydantic import Field

from panestria.contracts.ask import AskSubmission
from panestria.contracts.inference import InferenceRequest, InferenceUnavailable
from panestria.inference.local import LocalProvider
from panestria.inference.runtime import MODEL, ModelRuntime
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

    def memories(self, case: GoldenCase) -> list[str]:
        """The keys of the memories that go into the prompt, in order."""
        return [fact.key for fact in self.golden.facts] if self.everything else list(case.context or case.memory)


def rounds(files: list[Path]) -> list[Round]:
    """The project's own three rounds, or one round for each file."""
    if files:
        return [Round(file.stem, Questions.model_validate_json(file.read_bytes())) for file in files]
    golden, quality = (
        GoldenSet.model_validate_json((FIXTURES / name).read_bytes()) for name in ("golden-v1.json", "quality-v1.json")
    )
    return [Round("quality", quality), Round("golden-own", golden), Round("golden-all", golden, everything=True)]


def half(cases: tuple[GoldenCase, ...], second: bool) -> set[str]:
    """Half of each kind of question. Choose a prompt with the first half and confirm it with the second."""
    ordered = [case.id for case in sorted(cases, key=lambda case: (case.category, case.id.split("-")[0]))]
    # First, second, second, first: questions that come in pairs then do not all give the same half their first one.
    return {name for place, name in enumerate(ordered) if (place % 4 in (1, 2)) == second}


def source_id(key: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"source {key}"))


def prompt(question: str, memories: list[tuple[str, str]]) -> str:
    """What the model reads in a normal Ask that has these memories, given as pairs of key and text."""
    return ContextCompiler().render(
        question,
        [
            reference_entry(
                source_id(key),
                str(uuid5(NAMESPACE_URL, f"revision {key}")),
                hashlib.sha256(body.encode()).hexdigest(),
                body,
                None,
            )
            for key, body in memories
        ],
    )


def ask(provider: LocalProvider, text: str) -> tuple[str, float | None, bool]:
    """The answer, the seconds until its first word, and whether there was one."""
    # The product leaves out memories that do not fit. Here every question keeps its own, in a larger context.
    fits = len(text.encode()) + ANSWER_TOKENS + 128 <= CONTEXT_TOKENS
    request = InferenceRequest(
        owner_id=str(uuid4()),
        project_id=str(uuid4()),
        request_id=str(uuid4()),
        trace_id=uuid4().hex,
        model_ref=MODEL,
        prompt=text,
        label="CONFIDENTIAL",
        context_tokens=CONTEXT_TOKENS if fits else 4096,
        max_output_tokens=ANSWER_TOKENS,
        deadline_seconds=60.0,
    )
    try:
        result = provider.generate(request)
    except InferenceUnavailable as reason:
        print(f"  no answer: {reason}", file=sys.stderr)
        return "", None, False
    return result.text, result.first_token_seconds, True


def record(provider: LocalProvider, each: Round, chosen: set[str]) -> list[AskAttempt]:
    bodies = {fact.key: fact.body for fact in each.golden.facts}
    attempts = []
    for case in each.golden.cases:
        if case.id not in chosen:
            continue
        given = [(key, bodies[key]) for key in each.memories(case)]
        text, first, completed = ask(provider, prompt(case.question, given))
        attempts.append(
            AskAttempt(
                case_id=case.id,
                attempt=1,
                answer=text,
                context_source_ids=tuple(source_id(key) for key, _ in given),
                fact_source_ids={key: source_id(key) for key in bodies},
                ttft_seconds=first,
                completed=completed,
            )
        )
        print(f"\r{each.name}: {len(attempts)} of {len(chosen)}", end="", file=sys.stderr, flush=True)
    print(file=sys.stderr)
    return attempts


def load(folder: Path, name: str) -> dict[str, AskAttempt]:
    file = folder / f"{name}.jsonl"
    lines = file.read_text().splitlines() if file.exists() else []
    return {attempt.case_id: attempt for attempt in map(AskAttempt.model_validate_json, lines)}


def show(all_rounds: list[Round], folder: Path, earlier: Path | None) -> None:
    """How many answers pass in each group, and every answer that fails or that an earlier run graded differently."""
    for each in all_rounds:
        now, before = load(folder, each.name), load(earlier, each.name) if earlier else {}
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
    parser.add_argument("--output", type=Path, help="the folder to write (default: a new one in .panestria-metrics)")
    parser.add_argument("--compare", type=Path, help="the folder of an earlier run")
    parser.add_argument("--grade", type=Path, help="grade the answers in this folder again, without the model")
    chosen = parser.parse_args(arguments)
    all_rounds = rounds(chosen.files)
    if chosen.grade:
        show(all_rounds, chosen.grade, chosen.compare)
        return 0
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # Ends normally, so that the model is stopped.
    started = datetime.now(UTC)
    folder = chosen.output or ROOT / f".panestria-metrics/quality-{started:%Y%m%d-%H%M%S}"
    models = Path(os.environ.get("PERF_MODELS") or ROOT / ".panestria-runtime/models").resolve()
    try:
        if not (models / "manifests").is_dir():
            raise CannotMeasure("the local model is not here. Set PERF_MODELS to the folder of the model cache")
        folder.mkdir(parents=True)
        run = {
            "schema_version": 1,
            "commit": output("git", "-C", str(ROOT), "rev-parse", "HEAD"),
            "changed_files": bool(output("git", "-C", str(ROOT), "status", "--porcelain", "--", *SOURCES)),
            "started_at": started.isoformat(timespec="seconds"),
            "machine": machine(),
        }
        with tempfile.TemporaryDirectory(prefix="panestria-perf-") as sockets:
            # A model that is already running belongs to someone else: stop here instead of sharing the CPU with it.
            runtime = ModelRuntime(models, Path(sockets, "model"), preserve_existing=True)
            try:
                runtime.start()
                provider = LocalProvider(runtime.socket_path)
                run["model_cpus"] = runtime.effective["HostConfig"]["NanoCpus"] / 1e9
                for each in all_rounds:
                    every = {case.id for case in each.golden.cases}
                    ids = half(each.golden.cases, chosen.half == "second") if chosen.half else every
                    attempts = record(provider, each, ids)
                    (folder / f"{each.name}.jsonl").write_text(
                        "".join(attempt.model_dump_json() + "\n" for attempt in attempts)
                    )
            finally:
                runtime.stop()
    except (CannotMeasure, InferenceUnavailable) as reason:
        print(f"Cannot measure: {reason}", file=sys.stderr)
        return 1
    save(folder / "run.json", run)
    show(all_rounds, folder, chosen.compare)
    print(f"\nWritten to {folder}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
