"""Real answers with the local model. It takes some minutes, uses only the CPU and downloads nothing."""

from __future__ import annotations

import asyncio
import os
import statistics
import time
from pathlib import Path

from common import ROOT, CannotMeasure, Report, container_cpu_seconds, database, output
from instant_model import instant_model
from owner_app import Client, new_owner, owner_app, save_memories

from panestria.inference.local import LocalProvider
from panestria.inference.runtime import threads_for
from panestria.kernel.goals import Actor

# Each question shares words with its own three memories only, so every answer reads a new question and new memories.
SUBJECTS: list[tuple[str, list[str]]] = [
    (
        "Why did we choose PostgreSQL?",
        [
            "We chose PostgreSQL over SQLite because leases need row locks.",
            "PostgreSQL runs in a container that listens on the loopback address only.",
            "The PostgreSQL volume stays when the container is replaced by a new one.",
        ],
    ),
    (
        "How long does a browser session last?",
        [
            "The dashboard pairs once per scope, and a browser session lasts one hour for Builds.",
            "A browser session ends at once when the owner signs out in any window.",
            "Every browser session has its own cookie, so a stolen one opens a single scope.",
        ],
    ),
    (
        "Where is the backup key kept?",
        [
            "Backup files are encrypted, and the key is kept apart from the database.",
            "A backup is tested every month by restoring it into an empty folder.",
            "The oldest backup is removed after ninety days, unless the owner keeps it.",
        ],
    ),
    (
        "Which parts are in the first release?",
        [
            "The first release is offline Ask plus Build; research stays experimental.",
            "The release notes list every known limit, with the reason for each one.",
            "A release needs an independent review and a green test run on its commit.",
        ],
    ),
]
TOKENS = 60
WRITING_SECONDS = 4


def prepare(url: str, folder: Path) -> Actor:
    """Save the memories, and check without the model that each question gets its own three and no others."""
    actor = new_owner(url)
    save_memories(url, actor, [memory for _, memories in SUBJECTS for memory in memories])
    with (
        instant_model(folder / "instant.sock") as model,
        owner_app(folder / "check", url, actor, instant=model) as app,
    ):
        for question, _ in SUBJECTS:
            given = len(Client(app).ask(question)["sources"])
            if given != 3:
                raise CannotMeasure(f"{given} memories were given for {question!r}, not 3")
    return actor


def measure(report: Report, folder: Path, quick: bool) -> None:
    models = Path(os.environ.get("PERF_MODELS") or ROOT / ".panestria-runtime/models").resolve()
    if not (models / "manifests").is_dir():
        raise CannotMeasure("the local model is not here. Set PERF_MODELS to the folder of the product's model cache")
    if output("docker", "ps", "--quiet", "--filter", "label=panestria.purpose=local-model"):
        raise CannotMeasure("Panestria is running with its model. Stop it first, because both would share the CPU")
    subjects = SUBJECTS[:2] if quick else SUBJECTS
    with database() as db:
        actor = prepare(db.url, folder)
        with owner_app(folder / "ask", db.url, actor, models=models) as app:
            identity = output(
                *("docker", "ps", "--quiet", "--no-trunc"),
                *("--filter", f"label=panestria.controller_pid={app.process.pid}"),
            )
            cpus = int(output("docker", "inspect", "--format", "{{.HostConfig.NanoCpus}}", identity)) / 1e9
            client = Client(app)

            def answer(question: str) -> dict[str, float]:
                """One answer, counted as if it had 60 tokens: the last ones come at an even speed on all its CPUs."""
                used, began = container_cpu_seconds(identity), time.monotonic()
                receipt, first_text = client.ask_live(question, deadline_seconds=60.0)
                client.close()  # The server closes an idle connection after two seconds.
                elapsed, used = time.monotonic() - began, container_cpu_seconds(identity) - used
                usage = receipt["usage"]
                written, rate = usage["output_tokens"], usage["decode_tokens_per_second"]
                missing = (TOKENS - written) / rate
                return {
                    "seconds": elapsed + missing,
                    "cpu": used + missing * cpus,
                    "first_text": first_text,
                    "first": usage["first_token_seconds"],
                    "read": usage["input_tokens"],
                    "written": written,
                    "rate": rate,
                }

            def add(name: str, title: str, answers: list[dict[str, float]]) -> None:
                columns = {key: [each[key] for each in answers] for key in answers[0]}
                middle = {key: statistics.median(values) for key, values in columns.items()}
                report.add(
                    name,
                    title,
                    "s",
                    columns["seconds"],
                    first_token_s=middle["first"],
                    tokens_read=middle["read"],
                    tokens_written=middle["written"],
                    tokens_per_s=middle["rate"],
                )
                report.add(f"{name}_first_text", "  Until its first words are here", "s", columns["first_text"])
                report.add(f"{name}_cpu", "  CPU time for it", "core-seconds", columns["cpu"])

            answer(subjects[-1][0])  # Loads the model.
            warm = [answer(question) for _ in range(1 if quick else 2) for question, _ in subjects]
            add("answer", f"Answer of {TOKENS} tokens, new question with three memories", warm)

            def after_break(question: str, *, writes: bool) -> dict[str, float]:
                """With ``writes``, the page has the model loaded while the owner writes the question."""
                asyncio.run(LocalProvider(app.model_socket, threads=threads_for()).unload())
                time.sleep(2)
                if writes:
                    client.request("POST", "/v1/ask/load", {}, app.bearer)
                    client.close()
                    time.sleep(WRITING_SECONDS)
                return answer(question)

            unloaded = [after_break(question, writes=False) for question, _ in subjects]
            add("answer_after_break", f"Answer of {TOKENS} tokens after a break (model unloaded)", unloaded)
            loaded = [after_break(question, writes=True) for question, _ in subjects]
            title = f"The same, if the owner wrote the question for {WRITING_SECONDS} s in the dashboard"
            add("answer_after_writing", title, loaded)
