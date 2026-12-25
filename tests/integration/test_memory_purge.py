"""A purged memory leaves no text in the database, and nothing else changes."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from test_aos_009 import _client
from test_ask_kernel import initialize
from test_example_curation import accepted, files
from test_local_provider import transport, valid_frames
from test_memory_list import ARCHIVE, CLI
from test_memory_restore import _fixture_container
from test_profile_ask import ask_profile  # noqa: F401
from test_profile_vault import profile  # noqa: F401
from test_profile_vault_restore import restore

from migration_harness import MigrationDatabase
from panestria.api.db import DatabaseUnavailable
from panestria.api.main import mount_ask_api
from panestria.api.routes import memory_v2
from panestria.api.routes.ask import AskApi
from panestria.connection_pool import ConnectionPool
from panestria.contracts.ask import AskSubmission
from panestria.contracts.inference import InferenceResult, Usage
from panestria.contracts.learning import UserCorrection
from panestria.contracts.memory import MemoryObservation, MemorySubmission
from panestria.contracts.model_manifest import MIN_MODEL_THREADS
from panestria.inference.local import LocalProvider
from panestria.kernel.ask import AskService
from panestria.kernel.errors import KernelDenied
from panestria.kernel.goals import Actor
from panestria.kernel.repositories.policy import current_policy, insert_revision
from panestria.kernel.uow import UnitOfWork
from panestria.learning.curation import ExampleCuration
from panestria.learning.recorder import LearningRecorder
from panestria.memory import purge as memory_purge
from panestria.memory.canonical import CanonicalMemoryView
from panestria.memory.purge import MemoryPurge, remove_old_copies
from panestria.memory.reclassification import ReclassificationService
from panestria.memory.service import MemoryService
from panestria.resources.hardware import HardwareProbe

OLD = "My dentist is Ottokar Zwiebelfisch in Kassel."
NEW = "My dentist is Quirin Zwiebelfisch in Kassel, room 4711."
OTHER = "I drink tea, not coffee."
NO_DIGEST = "0" * 64
IMMUTABLE = {
    "memory_source": "privacy_label",
    "memory_classification": "origin",
    "memory_revision": "version",
    "memory_use_event": "stage",
    "memory_review": "policy_ref",
    "user_correction": "kind",
    "curated_example_review": "eligibility",
    "curated_example_withdrawal": "withdrawn_at",
    "context_pack": "metadata",
    "learning_record": "body",
    "ask_profile_context": "manifest_sha256",
    "memory_tombstone": "texts",
}


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@pytest.fixture
def r1_task(r1_migration_task):
    """A database of its own, because these tests search all of it."""
    return r1_migration_task


@pytest.fixture
def task(r1_task, tmp_path):
    actor, service = initialize(r1_task, tmp_path)
    return SimpleNamespace(dsn=r1_task["dsn"], actor=actor, service=service)


def add(task, body: str = NEW, **changes):
    with psycopg.connect(task.dsn) as c:
        return MemoryService().add(
            UnitOfWork(c), task.actor, MemorySubmission(**{"body": body, "label": "CONFIDENTIAL", **changes})
        )


def purge(task, item_id: str, version: int = 0, actor: Actor | None = None):
    with psycopg.connect(task.dsn) as c:
        return MemoryPurge().purge(c, actor or task.actor, item_id, version)


def question(task, text: str) -> AskSubmission:
    return AskSubmission(request_id=str(uuid4()), project_id=task.actor.project_id, question=text)


def ask(task, *, answer: str = "Answer: " + NEW, submission=None, service=None):
    """One answered question. Returns its id and what was sent to the model."""
    submission = submission or AskSubmission(
        request_id=str(uuid4()), project_id=task.actor.project_id, question="Who is my dentist?"
    )
    service = service or task.service
    with psycopg.connect(task.dsn) as c:
        prepared = service.prepare(UnitOfWork(c), task.actor, submission)
    with psycopg.connect(task.dsn) as c:
        sent = service.claim(UnitOfWork(c), task.actor, prepared)
    with psycopg.connect(task.dsn) as c:
        result = InferenceResult(sent.model_ref, answer, Usage(9, 1, 0), 0.2, 0.1)
        service.finish(UnitOfWork(c), task.actor, submission.request_id, result)
    return submission.request_id, prepared


def correct_answer(task, request_id: str, body: str, answer: str = "Answer: " + NEW) -> str:
    document = UserCorrection(
        request_id=request_id, output_sha256=sha256(answer), kind="explicit_text", body=body, label="CONFIDENTIAL"
    )
    with psycopg.connect(task.dsn) as c:
        return LearningRecorder().capture_correction(UnitOfWork(c), task.actor, document, consent_ref=str(uuid4()))


def allow_editing(task) -> None:
    with psycopg.connect(task.dsn) as c:
        uow = UnitOfWork(c)
        old = current_policy(uow, task.actor)
        actions = dict(old.autonomy.actions) | {"edit": "act-and-report"}
        autonomy = old.autonomy.model_copy(update={"version": 2, "actions": actions})
        insert_revision(uow, old.model_copy(update={"version": 2, "autonomy": autonomy}))


def example(task, directory, question: str, answer: str) -> str:
    owner = SimpleNamespace(actor=task.actor, service=ExampleCuration(task.actor, task.dsn), directory=directory)
    return accepted(owner, *files(owner, question=question, answer=answer))


def dump(task) -> str:
    """All of the database as SQL, as a backup of it would be."""
    result = subprocess.run(
        ["docker", "exec", _fixture_container(), "pg_dump", "--username=panestria_synthetic"]
        + ["--dbname=" + str(conninfo_to_dict(task.dsn)["dbname"]), "--no-owner"],
        capture_output=True,
        timeout=60,
        check=True,
    )
    return result.stdout.decode().lower()


@pytest.fixture
def used(ask_profile, tmp_path):  # noqa: F811
    """A memory that is everywhere: corrected after a privacy review, pinned, and part of two answered questions,
    of a correction and of a curated example that was withdrawn. ``traces`` is what it left in the database."""
    dsn, actor, _handle, _keys, _vault, service, profile_question = ask_profile
    task = SimpleNamespace(dsn=dsn, actor=actor, service=service)
    allow_editing(task)
    other = add(task, OTHER, pinned=True)
    lost = add(task, OLD, conflict_key="zwiebelfisch-key", source_uri="letter-zwiebelfisch")
    document = MemorySubmission(
        body=NEW, label="PUBLIC", pinned=True, conflict_key="zwiebelfisch-key", source_uri="letter-zwiebelfisch"
    )
    reviews = ReclassificationService()
    with psycopg.connect(dsn) as c:
        uow = UnitOfWork(c)
        review = reviews.propose(uow, actor, lost.item_id, 0, document)
        reviews.decide(uow, actor, review["review_id"], review["effect_digest"], "approve")
        current = MemoryService().correct(uow, actor, lost.item_id, 0, document, review_id=review["review_id"])
        observation = MemoryObservation(
            stage="candidate_helped", observer_kind="human", observer_id="owner", evidence_ref="said zwiebelfisch"
        )
        MemoryService().record_usage(uow, actor, current, observation)
    request_id, prepared = ask(task)
    profile_id, profiled = ask(task, submission=profile_question)
    correct_answer(task, request_id, "No, it is Dr. Zwiebelfisch the younger.")
    digest = example(task, tmp_path, "Who is it?", NEW)
    ExampleCuration(actor, dsn).withdraw(digest, confirm=True)
    traces = {
        "text": "zwiebelfisch",
        "old text": sha256(OLD),
        "new text": sha256(NEW),
        "privacy review": review["effect_digest"],
        "prompt": prepared.context.sha256,
        "prompt with a profile": profiled.context.sha256,
        "answer": sha256("Answer: " + NEW),
        "correction": sha256("No, it is Dr. Zwiebelfisch the younger."),
        "example": digest,
    }
    with psycopg.connect(dsn) as c:
        (traces["profile"],) = c.execute("SELECT manifest_sha256 FROM panestria.ask_profile_context").fetchone()
        records = c.execute("SELECT id,kind,body::text,sha256 FROM panestria.learning_record").fetchall()
        traces |= {f"{r[1]} {r[0]}": r[3] for r in records if any(trace in r[2] for trace in traces.values())}
    task.item_id, task.other, task.traces = lost.item_id, other, traces
    task.requests = (request_id, profile_id)
    return task


def traces_in(text: str, traces: dict[str, str]) -> set[str]:
    return {name for name, trace in traces.items() if trace in text}


def test_a_dump_after_a_purge_has_nothing_of_the_memory(used):
    assert traces_in(dump(used), used.traces) == set(used.traces), "every trace has to be there to be deleted"
    assert len([name for name in used.traces if name.startswith(("exposure", "outcome"))]) == 7
    result = purge(used, used.item_id, 1)
    after = dump(used)
    assert traces_in(after, used.traces) == set()
    assert OTHER.lower() in after and sha256(OTHER) in after
    # The tombstone, which has no text.
    assert (result.pop("purged_at"), result.pop("purged_by")) != (None, None)
    assert result == {
        "item_id": used.item_id,
        "state": "PURGED",
        "texts": 2,
        "answers": 2,
        "corrections": 1,
        "examples": 1,
    }
    assert used.item_id in after


def test_receipts_and_everything_else_stay_as_they_were(used):
    def rows():
        found = MigrationDatabase(used.dsn).data_snapshot()
        return {
            table: [dict(zip(content["columns"], row, strict=True)) for row in content["rows"]]
            for table, content in found.items()
        }

    before = rows()
    purge(used, used.item_id, 1)
    after = rows()
    changed = {table for table in before if before[table] != after[table]}
    assert changed == {f"panestria.{table}" for table in IMMUTABLE} | {"panestria.memory_item", "panestria.ask_request"}
    # What belongs to another memory is untouched, and a receipt lost only its digests.
    for table in ("memory_source", "memory_revision", "memory_item", "memory_classification", "memory_use_event"):
        kept = after[f"panestria.{table}"]
        assert kept and all(row in before[f"panestria.{table}"] for row in kept)
    for table, digests in (
        ("ask_request", {"response_sha256", "response_digest_mode"}),
        ("context_pack", {"sha256", "metadata"}),
        ("learning_record", {"sha256", "body"}),
        ("ask_profile_context", {"manifest_sha256"}),
    ):
        others = [
            sorted(
                json.dumps({k: v for k, v in row.items() if k not in digests}) for row in found["panestria." + table]
            )
            for found in (before, after)
        ]
        assert others[0] == others[1]
    with psycopg.connect(used.dsn) as c:
        receipts = [used.service.receipt(UnitOfWork(c), used.actor, each) for each in used.requests]
        for receipt in receipts:
            assert receipt["state"] == "COMPLETED" and receipt["response_sha256"] is None
            sources = {source["item_id"]: source for source in receipt["sources"]}
            assert sources[used.item_id]["purged"] is True and sources[used.item_id]["sha256"] is None
            assert sources[used.other.item_id]["sha256"] == used.other.sha256
            assert "purged" not in sources[used.other.item_id]
        for request_id in used.requests:
            for record in LearningRecorder().export(UnitOfWork(c), used.actor, request_id):
                if record["kind"] == "exposure":
                    assert record["body"]["payload_manifest_sha256"] == NO_DIGEST
                    kind, digest = record["body"]["evidence_ref"].split(":")
                    assert (kind == "policy") == (digest != NO_DIGEST)


def test_a_purged_memory_is_named_but_has_no_text(used):
    purge(used, used.item_id, 1)
    view = CanonicalMemoryView()
    with psycopg.connect(used.dsn) as c:
        uow = UnitOfWork(c)
        for include_text in (False, True):
            history = view.history(uow, used.actor, used.item_id, include_text=include_text)
            assert history["state"] == "PURGED" and history["revisions"] == []
            assert history["purged_by"] == used.actor.owner_id
        page = view.page(uow, used.actor, item_id=used.item_id[:8])
        assert page.memories == () and [memory.item_id for memory in page.purged] == [used.item_id]
        # An answer names its sources by another id.
        source = used.service.receipt(uow, used.actor, used.requests[0])["sources"]
        ids = [each["source_id"] for each in source if each["item_id"] == used.item_id]
        assert [memory.item_id for memory in view.page(uow, used.actor, item_id=ids[0]).purged] == [used.item_id]
        assert view.page(uow, used.actor).purged == ()
        assert [hit["ref"]["item_id"] for hit in view.search(uow, used.actor, "dentist tea")] == [used.other.item_id]
        with pytest.raises(KernelDenied, match="^not_found$"):
            MemoryService().correct(uow, used.actor, used.item_id, 1, MemorySubmission(body="x", label="PUBLIC"))
        with pytest.raises(KernelDenied, match="^not_found$"):
            MemoryService().unsuppress(uow, used.actor, used.item_id, 1)


def test_purging_twice_deletes_nothing_more_and_answers_the_same(task):
    lost, kept = add(task), add(task, OTHER)
    first = purge(task, lost.item_id)
    before = MigrationDatabase(task.dsn).data_snapshot()
    assert purge(task, lost.item_id) == first and purge(task, lost.item_id, 17) == first
    assert MigrationDatabase(task.dsn).data_snapshot() == before
    with pytest.raises(KernelDenied, match="^version_conflict$"):
        purge(task, kept.item_id, 1)
    with pytest.raises(KernelDenied, match="^not_found$"):
        purge(task, str(uuid4()))


def test_two_purges_at_once_are_one(task):
    lost = add(task)
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: purge(task, lost.item_id), range(4)))
    assert all(result == results[0] for result in results)


def test_a_purge_that_is_repeated_while_the_first_one_still_runs_answers_the_same(task):
    lost = add(task)
    with psycopg.connect(task.dsn) as first, psycopg.connect(task.dsn) as again, ThreadPoolExecutor(1) as pool:
        first.execute("SELECT 1")  # So that nothing is saved yet.
        result = MemoryPurge().purge(first, task.actor, lost.item_id, 0)
        repeated = pool.submit(MemoryPurge().begin, UnitOfWork(again), task.actor, lost.item_id, 0)
        with psycopg.connect(task.dsn, autocommit=True) as c:
            until = time.monotonic() + 10
            while not c.execute("SELECT cardinality(pg_blocking_pids(%s))>0", (again.info.backend_pid,)).fetchone()[0]:
                assert time.monotonic() < until and not repeated.done()
                time.sleep(0.01)
        first.commit()
        repeated.result(10)
        assert MemoryPurge().purge(again, task.actor, lost.item_id, 0) == result


def test_a_forgotten_memory_can_be_purged_and_gives_its_key_back(task):
    lost = add(task, conflict_key="dentist", pinned=True)
    with psycopg.connect(task.dsn) as c:
        assert MemoryService().suppress(UnitOfWork(c), task.actor, lost.item_id, 0) == 1
    assert purge(task, lost.item_id, 1)["state"] == "PURGED"
    assert add(task, conflict_key="dentist", pinned=True).revision == 1


# Rights


def test_only_the_owner_in_this_project_can_purge(task):
    lost = add(task)
    with psycopg.connect(task.dsn) as c:
        project, stranger = str(uuid4()), str(uuid4())
        c.execute("INSERT INTO panestria.project(id,owner_id) VALUES (%s,%s)", (project, task.actor.owner_id))
        c.execute("INSERT INTO panestria.principal(id,display_name) VALUES (%s,'another owner')", (stranger,))
        c.execute("INSERT INTO panestria.project(id,owner_id) VALUES (%s,%s)", (str(uuid4()), stranger))
    before = MigrationDatabase(task.dsn).data_snapshot()
    for actor in (
        Actor(task.actor.owner_id, project),
        Actor(stranger, task.actor.project_id),
        Actor(stranger, project),
    ):
        with pytest.raises(KernelDenied, match="^not_found$"):
            purge(task, lost.item_id, actor=actor)
        with psycopg.connect(task.dsn) as c, pytest.raises(KernelDenied, match="^not_found$"):
            MemoryPurge().preview(UnitOfWork(c), actor, lost.item_id)
    assert MigrationDatabase(task.dsn).data_snapshot() == before
    # Nor can they see that it was there.
    purge(task, lost.item_id)
    for actor in (Actor(task.actor.owner_id, project), Actor(stranger, project)):
        with pytest.raises(KernelDenied, match="^not_found$"):
            purge(task, lost.item_id, actor=actor)


def test_a_role_that_can_only_call_the_function_can_purge_and_nothing_else(task):
    lost, kept = add(task), add(task, OTHER)
    role = sql.Identifier("panestria_app_" + uuid4().hex[:12])
    call = "SELECT panestria.purge_memory(%s,%s,%s,0,1)"
    scope = (task.actor.owner_id, task.actor.project_id)
    signature = sql.SQL("FUNCTION panestria.purge_memory(uuid,uuid,uuid,bigint,integer)")
    with psycopg.connect(task.dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE ROLE {}").format(role))
        try:
            admin.execute(sql.SQL("GRANT USAGE ON SCHEMA panestria TO {}").format(role))
            admin.execute(sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA panestria TO {}").format(role))
            admin.execute(sql.SQL("SET ROLE {}").format(role))
            with pytest.raises(psycopg.errors.InsufficientPrivilege, match="purge_memory"):
                admin.execute(call, (lost.item_id, *scope))
            admin.execute("RESET ROLE")
            admin.execute(sql.SQL("GRANT EXECUTE ON {} TO {}").format(signature, role))
            admin.execute(sql.SQL("SET ROLE {}").format(role))
            # Tables and functions with the same names in front of the real ones change nothing.
            admin.execute("CREATE TEMP TABLE memory_item (id uuid, owner_id uuid, project_id uuid, row_version bigint)")
            admin.execute("SET search_path=pg_temp,panestria,public")
            for table in IMMUTABLE:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    admin.execute(sql.SQL("DELETE FROM panestria.{}").format(sql.Identifier(table)))
            with pytest.raises(psycopg.errors.NoDataFound):
                admin.execute(call, (lost.item_id, str(uuid4()), task.actor.project_id))
            admin.execute(call, (lost.item_id, *scope))
            admin.execute("DROP TABLE pg_temp.memory_item")
        finally:
            admin.execute("RESET ROLE")
            admin.execute(sql.SQL("DROP OWNED BY {}").format(role))
            admin.execute(sql.SQL("DROP ROLE {}").format(role))
        assert admin.execute("SELECT id::text FROM panestria.memory_item").fetchall() == [(kept.item_id,)]


def refuse(c, change: str, *params: object) -> None:
    with pytest.raises(psycopg.errors.RaiseException, match="immutable"), c.transaction():
        c.execute(change, params)


def test_records_stay_immutable_before_and_after_a_purge(used):
    def refuse_all(c) -> set[str]:
        """Returns the tables without any row, where nothing can be tried."""
        empty = set()
        for table, column in IMMUTABLE.items():
            if c.execute(f"SELECT 1 FROM panestria.{table}").fetchone() is None:
                empty.add(table)
                continue
            refuse(c, f"DELETE FROM panestria.{table}")
            # The guard of a review refuses only a real change.
            value = "'changed'" if table == "memory_review" else column
            refuse(c, f"UPDATE panestria.{table} SET {column}={value}")
        return empty

    with psycopg.connect(used.dsn) as c:
        assert refuse_all(c) == {"memory_tombstone"}
    purge(used, used.item_id, 1)
    with psycopg.connect(used.dsn) as c:
        assert refuse_all(c) == {
            "memory_review",
            "user_correction",
            "curated_example_review",
            "curated_example_withdrawal",
        }
        refuse(c, "UPDATE panestria.ask_request SET response_digest_mode='SHA256',response_sha256=%s", NO_DIGEST)


TOMBSTONE = "INSERT INTO panestria.memory_tombstone(item_id,owner_id,project_id,purged_by) VALUES (%s,%s,%s,%s)"


def test_while_one_memory_is_purged_the_others_stay_immutable(used):
    actor = used.actor
    with psycopg.connect(used.dsn) as c:
        MemoryService().suppress(UnitOfWork(c), actor, used.item_id, 1)
    unrelated, prepared = ask(used, answer="Tea", submission=question(used, "What do I drink?"))
    assert used.item_id not in {source.item_id for source in prepared.context.sources}
    elsewhere = correct_answer(used, unrelated, "Coffee.", "Tea")
    with psycopg.connect(used.dsn) as c:
        MemoryService().unsuppress(UnitOfWork(c), actor, used.item_id, 2)
        MemoryPurge().begin(UnitOfWork(c), actor, used.item_id, 3)
        for table, column, value in (
            ("memory_use_event", "item_id", used.other.item_id),
            ("memory_revision", "item_id", used.other.item_id),
            ("memory_classification", "source_id", used.other.source_id),
            ("memory_source", "id", used.other.source_id),
            ("user_correction", "id", elsewhere),
        ):
            assert c.execute(f"SELECT 1 FROM panestria.{table} WHERE {column}=%s", (value,)).fetchone()
            refuse(c, f"DELETE FROM panestria.{table} WHERE {column}=%s", value)
            refuse(c, f"UPDATE panestria.{table} SET {column}={column}")
        for change in (
            # Of a receipt only the digests may change, only to nothing, and only if it had the text.
            "UPDATE panestria.context_pack SET created_at=now(),sha256=repeat('0',64) WHERE request_id=%(used)s",
            "UPDATE panestria.context_pack SET metadata=metadata-'model_manifest' WHERE request_id=%(used)s",
            "UPDATE panestria.context_pack SET metadata='{\"sources\": []}' WHERE request_id=%(used)s",
            "UPDATE panestria.context_pack SET sha256=repeat('1',64) WHERE request_id=%(used)s",
            "UPDATE panestria.context_pack SET sha256=repeat('0',64) WHERE request_id=%(unrelated)s",
            "UPDATE panestria.learning_record SET trace_id=repeat('0',32) WHERE request_id=%(used)s",
            "UPDATE panestria.learning_record SET body='{}',sha256=repeat('0',64) WHERE request_id=%(used)s",
            "UPDATE panestria.learning_record SET sha256=repeat('0',64) WHERE request_id=%(unrelated)s",
            "UPDATE panestria.ask_profile_context SET policy_ref='changed'",
            "UPDATE panestria.ask_profile_context SET manifest_sha256=repeat('1',64)",
            "UPDATE panestria.user_correction SET output_sha256=repeat('0',64)",
            "UPDATE panestria.memory_review SET policy_ref='changed'",
            "UPDATE panestria.ask_request SET response_digest_mode='OMITTED_PURGED_MEMORY',response_sha256=NULL"
            " WHERE id=%(unrelated)s",
            "UPDATE panestria.ask_request SET response_digest_mode='OMITTED_PURGED_MEMORY',response_sha256=NULL,"
            "model_ref='changed' WHERE id=%(used)s",
            "UPDATE panestria.ask_request SET request_sha256=repeat('0',64) WHERE id=%(used)s",
        ):
            # So that each of these changes something, and the refusal says more than that nothing was found.
            with pytest.raises(psycopg.errors.RaiseException, match="immutable"), c.transaction():
                c.execute(change, {"used": used.requests[0], "unrelated": unrelated})
        c.rollback()


def test_an_example_without_the_text_stays_while_a_memory_is_purged(task, tmp_path):
    allow_editing(task)
    lost = add(task)
    kept = example(task, tmp_path, "How many sides has a triangle?", "Three.")
    ExampleCuration(task.actor, task.dsn).withdraw(kept, confirm=True)
    with psycopg.connect(task.dsn) as c:
        MemoryPurge().begin(UnitOfWork(c), task.actor, lost.item_id, 0)
        refuse(c, "DELETE FROM panestria.curated_example_withdrawal")
        refuse(c, "DELETE FROM panestria.curated_example_review")
        c.rollback()


def test_a_tombstone_belongs_to_its_forgotten_memory_and_says_only_what_is_true(task):
    lost = add(task)
    actor, stranger, project = task.actor, str(uuid4()), str(uuid4())
    with psycopg.connect(task.dsn) as c:
        c.execute("INSERT INTO panestria.project(id,owner_id) VALUES (%s,%s)", (project, actor.owner_id))
        c.execute("INSERT INTO panestria.principal(id,display_name) VALUES (%s,'another owner')", (stranger,))
        c.execute("INSERT INTO panestria.project(id,owner_id) VALUES (%s,%s)", (str(uuid4()), stranger))
    with psycopg.connect(task.dsn) as c:

        def refused(change: str, *params: object, match: str = "forgotten memory") -> None:
            with pytest.raises(psycopg.errors.RaiseException, match=match), c.transaction():
                c.execute(change, params)

        refused(TOMBSTONE, lost.item_id, actor.owner_id, actor.project_id, actor.owner_id)  # It is still in use.
        assert MemoryService().suppress(UnitOfWork(c), actor, lost.item_id, 0) == 1
        refused(TOMBSTONE, lost.item_id, actor.owner_id, project, actor.owner_id)
        refused(TOMBSTONE, lost.item_id, stranger, actor.project_id, stranger)
        refused(TOMBSTONE, str(uuid4()), actor.owner_id, actor.project_id, actor.owner_id)
        c.execute(TOMBSTONE, (lost.item_id, actor.owner_id, actor.project_id, actor.owner_id))
        c.commit()
        for change in ("purged_at=now()", "purged_at=now(),working_at=now()"):
            refused(f"UPDATE panestria.memory_tombstone SET {change}", match="immutable|not purged yet")
        for change in ("source_ids=ARRAY[gen_random_uuid()]", "texts=2", "answers=-1", "purged_by=project_id"):
            refused(f"UPDATE panestria.memory_tombstone SET working_at=now(),{change}", match="immutable")
        # It is no longer the transaction that wrote the tombstone, so it may not delete anything.
        refused("DELETE FROM panestria.memory_revision", match="immutable")
        c.rollback()
        # Nothing brings the memory back, not even before its text is gone.
        with pytest.raises(KernelDenied, match="^memory_purge_begun$"):
            MemoryService().unsuppress(UnitOfWork(c), actor, lost.item_id, 1)
        refused("UPDATE panestria.memory_item SET status='ACTIVE'", match="does not come back")
        c.rollback()
    assert purge(task, lost.item_id)["state"] == "PURGED"
    with psycopg.connect(task.dsn) as c, pytest.raises(psycopg.errors.RaiseException, match="does not come back"):
        c.execute(
            "INSERT INTO panestria.memory_item(id,owner_id,project_id,kind) VALUES (%s,%s,%s,'fact')",
            (lost.item_id, actor.owner_id, actor.project_id),
        )


# At the same time as Ask


def test_a_question_that_was_prepared_with_the_memory_is_not_sent(task):
    lost = add(task, pinned=True)
    submission = AskSubmission(request_id=str(uuid4()), project_id=task.actor.project_id, question="Who?")
    with psycopg.connect(task.dsn) as c:
        prepared = task.service.prepare(UnitOfWork(c), task.actor, submission)
    purge(task, lost.item_id)
    with psycopg.connect(task.dsn) as c, pytest.raises(KernelDenied, match="^memory_stale$"):
        task.service.claim(UnitOfWork(c), task.actor, prepared)


def test_an_answer_that_is_being_written_ends_normally_without_a_digest(task):
    lost = add(task, pinned=True)
    submission = AskSubmission(request_id=str(uuid4()), project_id=task.actor.project_id, question="Who?")
    with psycopg.connect(task.dsn) as c:
        prepared = task.service.prepare(UnitOfWork(c), task.actor, submission)
    with psycopg.connect(task.dsn) as c:
        sent = task.service.claim(UnitOfWork(c), task.actor, prepared)
    assert purge(task, lost.item_id)["answers"] == 1
    with psycopg.connect(task.dsn) as c:
        result = InferenceResult(sent.model_ref, "It is " + NEW, Usage(9, 1, 0), 0.2, 0.1)
        task.service.finish(UnitOfWork(c), task.actor, submission.request_id, result)
        receipt = task.service.receipt(UnitOfWork(c), task.actor, submission.request_id)
    assert receipt["state"] == "COMPLETED" and receipt["response_sha256"] is None
    after = dump(task)
    assert sha256("It is " + NEW) not in after and "zwiebelfisch" not in after
    with pytest.raises(KernelDenied, match="^output_version_mismatch$"):
        correct_answer(task, submission.request_id, "No", "It is " + NEW)


@pytest.mark.parametrize("step", ["prepare", "finish"])
def test_a_purge_waits_for_a_step_of_ask_and_then_covers_it(task, step):
    lost = add(task, pinned=True)
    submission = AskSubmission(request_id=str(uuid4()), project_id=task.actor.project_id, question="Who?")
    service, uow = task.service, UnitOfWork
    if step == "finish":
        with psycopg.connect(task.dsn) as c:
            prepared = service.prepare(uow(c), task.actor, submission)
        with psycopg.connect(task.dsn) as c:
            sent = service.claim(uow(c), task.actor, prepared)
    with (
        psycopg.connect(task.dsn) as c,
        psycopg.connect(task.dsn, autocommit=True) as watch,
        ThreadPoolExecutor(1) as pool,
    ):
        if step == "prepare":
            digest = service.prepare(uow(c), task.actor, submission).context.sha256
        else:  # Only the receipt is locked yet, as at the beginning of finish.
            c.execute("SELECT 1 FROM panestria.ask_request WHERE id=%s FOR UPDATE", (submission.request_id,))
        waiting = pool.submit(purge, task, lost.item_id)
        deadline = time.monotonic() + 10
        while not watch.execute(
            "SELECT 1 FROM pg_stat_activity WHERE datname=current_database() AND wait_event_type='Lock'"
            " AND query LIKE '%purge_memory%'"
        ).fetchone():
            assert time.monotonic() < deadline and not waiting.done()
            time.sleep(0.01)
        if step == "finish":
            digest = sha256(NEW)
            result = InferenceResult(sent.model_ref, NEW, Usage(9, 1, 0), 0.2, 0.1)
            service.finish(uow(c), task.actor, submission.request_id, result)
        c.commit()
        assert waiting.result(10)["answers"] == 1
    after = dump(task)
    assert digest not in after and "zwiebelfisch" not in after


API = "-c statement_timeout=2000 -c lock_timeout=2000"  # As every connection of the server.


def test_no_other_question_waits_for_a_purge(task):
    """A memory that was part of very many answers takes seconds. Here the purge has done all of it, and is not saved
    yet, so it holds every lock that it ever takes."""
    allow_editing(task)
    lost = add(task, pinned=True)
    ask(task)
    questions = [
        AskSubmission(request_id=str(uuid4()), project_id=task.actor.project_id, question="Do I drink tea?")
        for _ in range(2)
    ]
    kept = add(task, OTHER)
    with psycopg.connect(task.dsn) as c:
        MemoryService().suppress(UnitOfWork(c), task.actor, lost.item_id, 0)
    with psycopg.connect(task.dsn) as c:  # This one is being answered when the purge begins.
        prepared = task.service.prepare(UnitOfWork(c), task.actor, questions[0])
    with psycopg.connect(task.dsn) as c:
        sent = task.service.claim(UnitOfWork(c), task.actor, prepared)
    with psycopg.connect(task.dsn) as purging:
        purging.execute("SELECT 1")  # So that nothing is saved before the end.
        assert MemoryPurge().purge(purging, task.actor, lost.item_id, 1)["answers"] == 1
        with psycopg.connect(task.dsn, options=API) as c:
            result = InferenceResult(sent.model_ref, "Yes", Usage(9, 1, 0), 0.2, 0.1)
            task.service.finish(UnitOfWork(c), task.actor, questions[0].request_id, result)
        fast = SimpleNamespace(**vars(task) | {"dsn": make_conninfo(task.dsn, options=API)})
        _, asked = ask(fast, submission=questions[1])
        assert [source.item_id for source in asked.context.sources] == [kept.item_id]
        assert add(fast, "I also drink water.").revision == 1
        purging.commit()
    assert "zwiebelfisch" not in dump(task)


def test_a_long_purge_goes_on_where_it_stopped_and_is_not_called_done_before(task, monkeypatch):
    lost = add(task, pinned=True)
    requests = [ask(task, submission=question(task, f"Who is it, {n}?"))[0] for n in range(5)]
    correct_answer(task, requests[0], "No.")
    monkeypatch.setattr("panestria.memory.purge._ANSWERS_AT_ONCE", 2)
    for answers in (2, 4, 5):
        with psycopg.connect(task.dsn) as c:
            result = MemoryPurge().purge(c, task.actor, lost.item_id, 0, seconds=0)
            assert result == {
                "item_id": lost.item_id,
                "state": "PURGING",
                "texts": 1,
                "answers": answers,
                "corrections": result["corrections"],
            }
            uow = UnitOfWork(c)
            shown = MemoryPurge().preview(uow, task.actor, lost.item_id)
            assert (shown["state"], shown["texts"], shown["answers"], shown["corrections"]) == ("PURGING", 1, 5, 1)
            history = CanonicalMemoryView().history(uow, task.actor, lost.item_id)
            assert history["state"] == "SUPPRESSED" and history["revisions"]
            for page in (CanonicalMemoryView().page(uow, task.actor, item_id=each) for each in ("", lost.item_id)):
                assert (page.purged, page.purging) == ((), (lost.item_id,))
    assert "zwiebelfisch" in dump(task)  # That is why it is not called purged.
    with psycopg.connect(task.dsn) as c:
        done = MemoryPurge().purge(c, task.actor, lost.item_id, 0, seconds=0)
        assert CanonicalMemoryView().page(UnitOfWork(c), task.actor).purging == ()
    assert (done["state"], done["answers"], done["corrections"]) == ("PURGED", 5, 1)
    assert "zwiebelfisch" not in dump(task)


# Digests


def test_every_unfinished_purge_on_a_page_is_named_there(task):
    """There can be more of them than one answer names, so those of the page come first."""
    items = [add(task, f"Fact {number}.").item_id for number in range(25)]
    with psycopg.connect(task.dsn) as c:
        for item_id in reversed(items):  # So the purge of the oldest memory begins last.
            with c.transaction():
                MemoryPurge().begin(UnitOfWork(c), task.actor, item_id, 0)
        newest = CanonicalMemoryView().page(UnitOfWork(c), task.actor, limit=2)
        assert newest.purging[:2] in ((items[24], items[23]), (items[23], items[24]))
        assert len(newest.purging) == 22 and items[0] in newest.purging
        stranger = str(uuid4())
        c.execute("INSERT INTO panestria.project(id,owner_id) VALUES (%s,%s)", (stranger, task.actor.owner_id))
        other = Actor(task.actor.owner_id, stranger)
        assert CanonicalMemoryView().page(UnitOfWork(c), other).purging == ()


def test_a_portion_is_neither_so_large_that_questions_fail_nor_so_small_that_it_never_ends(task, monkeypatch):
    """A question waits for up to 2 seconds. A portion of 500 takes half a second, and each one is saved on its own."""
    lost, portions = add(task), []
    step = MemoryPurge._step
    monkeypatch.setattr(MemoryPurge, "_step", lambda *args: (portions.append(args[-1]), step(*args))[1])
    ask(task)
    assert purge(task, lost.item_id)["answers"] == 1
    assert len(portions) == 2 and all(200 <= portion <= 1000 for portion in portions)


def test_a_question_or_an_answer_that_is_exactly_the_text_keeps_no_digest(task):
    """Nobody has to use the memory for that. Here it is forgotten before anybody asks."""
    lost, kept = add(task), add(task, OTHER, pinned=True)
    with psycopg.connect(task.dsn) as c:
        MemoryService().suppress(UnitOfWork(c), task.actor, lost.item_id, 0)
    asked, prepared = ask(task, submission=question(task, NEW), answer="I see.")
    answered, _ = ask(task, submission=question(task, "What is new?"), answer=NEW)
    unrelated, _ = ask(task, submission=question(task, "What do I drink?"), answer="Tea.")
    said = correct_answer(task, answered, "Say it in German.", NEW)
    with psycopg.connect(task.dsn) as c:
        (submitted, stays) = (
            c.execute("SELECT request_sha256 FROM panestria.ask_request WHERE id=%s", (each,)).fetchone()[0]
            for each in (asked, unrelated)
        )
    digests = {"text": sha256(NEW), "submission": submitted, "prompt": prepared.context.sha256}
    assert traces_in(dump(task), digests) == set(digests)
    assert purge(task, lost.item_id, 1)["answers"] == 0  # None of them had the memory.
    after = dump(task)
    assert traces_in(after, digests) == set()
    assert {sha256("I see."), sha256("Tea."), sha256("What is new?"), sha256("What do I drink?"), stays} <= {
        word for word in after.replace('"', " ").replace(",", " ").split()
    }
    with psycopg.connect(task.dsn) as c:
        uow = UnitOfWork(c)
        receipts = [task.service.receipt(uow, task.actor, each) for each in (asked, answered, unrelated)]
        assert [receipt["response_sha256"] for receipt in receipts] == [sha256("I see."), None, sha256("Tea.")]
        assert [receipt.get("response_digest_mode") for receipt in receipts] == [None, "OMITTED_PURGED_MEMORY", None]
        assert {receipt["sources"][0]["item_id"] for receipt in receipts} == {kept.item_id}
        # The correction says nothing of the text, so it stays.
        (output,) = c.execute("SELECT output_sha256 FROM panestria.user_correction WHERE id=%s", (said,)).fetchone()
        assert output == NO_DIGEST


def test_the_same_question_or_answer_in_another_project_stays(task):
    """Its records are not for this purge to change. If it tried, the triggers would refuse, and it could never end."""
    lost = add(task)
    asked, _ = ask(task, submission=question(task, NEW), answer=NEW)
    stranger = str(uuid4())
    copies = []
    with psycopg.connect(task.dsn) as c:
        c.execute("INSERT INTO panestria.principal(id,display_name) VALUES (%s,'another owner')", (stranger,))
        for owner in (task.actor.owner_id, stranger):
            project, request, pack = (str(uuid4()) for _ in range(3))
            c.execute("INSERT INTO panestria.project(id,owner_id) VALUES (%s,%s)", (project, owner))
            for table, key, new in (
                ("context_pack", "request_id", {"id": pack, "request_id": request}),
                ("ask_request", "id", {"id": request, "context_pack_id": pack, "trace_id": uuid4().hex}),
            ):
                c.execute(
                    f"INSERT INTO panestria.{table} SELECT n.* FROM panestria.{table} o,"
                    f" jsonb_populate_record(o,%s::jsonb) n WHERE o.{key}=%s",
                    (json.dumps({**new, "owner_id": owner, "project_id": project}), asked),
                )
            copies.append((pack, request))

    def rows(c):
        return [
            c.execute(
                "SELECT to_jsonb(c),to_jsonb(a) FROM panestria.context_pack c JOIN panestria.ask_request a"
                " ON a.context_pack_id=c.id WHERE (c.id,a.id)=(%s,%s)",
                each,
            ).fetchone()
            for each in copies
        ]

    with psycopg.connect(task.dsn) as c:
        before = rows(c)
        assert all(pack["metadata"]["question_sha256"] == sha256(NEW) for pack, _ in before)
        assert all(request["response_sha256"] == sha256(NEW) for _, request in before)
    assert purge(task, lost.item_id)["state"] == "PURGED"
    with psycopg.connect(task.dsn) as c:
        assert rows(c) == before


def test_a_version_has_to_be_named(task):
    lost = add(task)
    call = "SELECT panestria.purge_memory(%s,%s,%s,NULL,1)"
    with psycopg.connect(task.dsn) as c, pytest.raises(psycopg.Error, match="version_conflict"):
        c.execute(call, (lost.item_id, task.actor.owner_id, task.actor.project_id))


def test_the_history_of_a_forgotten_memory_has_no_digest_of_a_text(used):
    with psycopg.connect(used.dsn) as c:
        uow = UnitOfWork(c)
        MemoryService().suppress(uow, used.actor, used.item_id, 1)
        history = json.dumps(CanonicalMemoryView().history(uow, used.actor, used.item_id), default=str)
    digests = {name: trace for name, trace in used.traces.items() if name != "text"}
    assert used.item_id in history and traces_in(history, digests) == set()


# The routes


@pytest.fixture
def api(r1_task, task):
    client = _client(r1_task)
    mount_ask_api(
        client.app,
        AskApi(
            LocalProvider(Path("/synthetic"), transport=transport(valid_frames())[0], threads=MIN_MODEL_THREADS),
            lambda: HardwareProbe(ARCHIVE).collect(preset="omen-8gb"),
        ),
    )
    client.headers.update(CLI)
    return client


def test_the_routes_show_first_what_a_purge_deletes_and_then_delete_it(api, task):
    lost = add(task, pinned=True)
    ask(task)
    route = f"/v2/memory/{lost.item_id}/purge"
    shown = api.get(route)
    counts = {"texts": 1, "answers": 1, "corrections": 0, "examples": 0}
    assert (shown.status_code, shown.json()) == (
        200,
        {"schema_version": 2, "item_id": lost.item_id, "state": "ACTIVE", "row_version": 0, "other_memories": []}
        | {"similar": [], "similar_count": 0, "single_word": False}
        | counts,
    )
    assert "zwiebelfisch" in dump(task)  # Looking deletes nothing.
    done = api.post(route, json={"expected_version": 0})
    result = done.json()
    assert done.status_code == 200 and result.pop("old_copies_removed") is True
    assert result.pop("old_copies_reason") is None
    assert result | counts == result and result["state"] == "PURGED"
    assert "zwiebelfisch" not in dump(task)
    # Whoever got no answer asks again, with what they knew.
    again = api.post(route, json={"expected_version": 0})
    assert (again.status_code, again.json()) == (200, {**result, "old_copies_removed": True, "old_copies_reason": None})
    assert api.get(route).json() == result
    page = api.get("/v2/memory", params={"item_id": lost.item_id}).json()
    assert page["memories"] == [] and [each["item_id"] for each in page["purged"]] == [lost.item_id]
    assert api.get(f"/v2/memory/{lost.item_id}", params={"include_text": True}).json()["state"] == "PURGED"


def test_the_routes_refuse_what_they_must_and_then_change_nothing(api, task):
    lost = add(task)
    route = f"/v2/memory/{lost.item_id}/purge"
    before = MigrationDatabase(task.dsn).data_snapshot()
    for path, body, status, code in (
        (route, {"expected_version": 1}, 422, "version_conflict"),
        (route, {"expected_version": 2**63}, 422, "version_conflict"),
        (route, {}, 422, "invalid_memory_v2"),
        (route, {"expected_version": 0, "force": True}, 422, "invalid_memory_v2"),
        (f"/v2/memory/{uuid4()}/purge", {"expected_version": 0}, 404, "not_found"),
    ):
        response = api.post(path, json=body)
        assert (response.status_code, response.json()["code"]) == (status, code), response.text
    assert api.get(f"/v2/memory/{uuid4()}/purge").status_code == 404
    api.headers.pop("Authorization")
    assert api.get(route).status_code == api.post(route, json={"expected_version": 0}).status_code == 401
    assert MigrationDatabase(task.dsn).data_snapshot() == before


@pytest.mark.parametrize(
    ("error", "told"),
    [(psycopg.errors.LockNotAvailable, DatabaseUnavailable), (psycopg.errors.CheckViolation, psycopg.Error)],
)
def test_only_a_database_that_cannot_work_now_is_called_unavailable(task, monkeypatch, error, told):
    def broken(*_: object, **__: object) -> None:
        raise error("no")

    monkeypatch.setattr(memory_v2._PURGE, "purge", broken)
    with pytest.raises(told):
        memory_v2._purge(task.dsn, task.actor, str(uuid4()))


def test_a_purge_that_fails_in_the_middle_leaves_the_memory_forgotten_and_can_be_repeated(api, task, monkeypatch):
    lost = add(task, pinned=True)
    route = f"/v2/memory/{lost.item_id}/purge"

    def broken(*_: object, **__: object) -> None:
        raise psycopg.errors.QueryCanceled("too long")

    with monkeypatch.context() as patch:
        patch.setattr(memory_v2._PURGE, "purge", broken)
        failed = api.post(route, json={"expected_version": 0})
        assert (failed.status_code, failed.json()["code"]) == (503, "database_unavailable")
    shown = api.get(route).json()
    assert (shown["state"], shown["row_version"], shown["texts"]) == ("PURGING", 1, 1)
    refused = api.post(f"/v2/memory/{lost.item_id}/unsuppress", json={"expected_version": 1})
    assert (refused.status_code, refused.json()["code"]) == (422, "memory_purge_begun")
    # The purge is saved, whatever happens to the old copies after it. The answer has to say both.
    monkeypatch.setattr(memory_v2, "remove_old_copies", broken)
    # Whoever got no answer sends the same request again.
    done = api.post(route, json={"expected_version": 0}).json()
    assert (done["state"], done["old_copies_removed"], done["old_copies_reason"]) == ("PURGED", False, "failed")
    monkeypatch.undo()
    assert api.post(route, json={"expected_version": 0}).json()["old_copies_removed"] is True


def test_a_purge_may_take_longer_than_any_other_request(api, task, monkeypatch):
    """The server uses its connections again, and gives each one only a few seconds to answer."""
    lost = add(task)
    with psycopg.connect(task.dsn) as c:
        c.execute(
            "CREATE FUNCTION slow() RETURNS trigger LANGUAGE plpgsql AS 'BEGIN PERFORM pg_sleep(1.5); RETURN NEW; END'"
        )
        c.execute(
            "CREATE TRIGGER slow AFTER UPDATE ON panestria.memory_tombstone FOR EACH STATEMENT EXECUTE FUNCTION slow()"
        )
    monkeypatch.setitem(ConnectionPool.__init__.__kwdefaults__, "patience", 1.0)
    with api:
        done = api.post(f"/v2/memory/{lost.item_id}/purge", json={"expected_version": 0})
    assert (done.status_code, done.json()["state"], done.json()["old_copies_removed"]) == (200, "PURGED", True)


def test_a_purge_that_is_not_done_says_so(api, task, monkeypatch):
    lost = add(task, pinned=True)
    ask(task)
    route = f"/v2/memory/{lost.item_id}/purge"
    purge = memory_v2._PURGE.purge
    monkeypatch.setattr(memory_v2._PURGE, "purge", lambda *args: purge(*args, seconds=0))
    monkeypatch.setattr("panestria.memory.purge._ANSWERS_AT_ONCE", 1)
    part = api.post(route, json={"expected_version": 0})
    assert (part.status_code, part.json()) == (
        200,
        {"schema_version": 2, "item_id": lost.item_id, "state": "PURGING", "texts": 1, "answers": 1, "corrections": 0}
        | {"old_copies_removed": False, "old_copies_reason": None},
    )
    done = api.post(route, json={"expected_version": 0}).json()
    assert (done["state"], done["old_copies_removed"]) == ("PURGED", True)


# Copies


@pytest.mark.parametrize(
    ("lost", "copy", "found"),
    [
        ("tea", "I drink TEA.", 2),
        ("tea", "steam", 1),
        ("чай", "Я пью чай.", 2),
        ("чай", "случай", 1),
        ("чай", "чайник", 1),
        ("γάλα", "Πίνω γάλα!", 2),
        ("γάλα", "γάλατα", 1),
        ("Νίκος Παπάς", "ΤΟΝ ΛΈΝΕ ΝΊΚΟΣ ΠΑΠΆΣ.", 2),  # A capital Σ does not tell that the word ends.
        ("ΝΊΚΟΣ", "Ο Νίκος;", 2),
        ("Öl", "Kein Öl?", 2),
        ("Öl", "Heizöl", 1),
        ("Öl", "Ölung", 1),
        ("été", "l’été dernier", 2),
        ("été", "répété", 1),
        ("été", "l'e\u0301te\u0301 dernier", 2),  # The same letters, stored in two parts.
        ("été", "re\u0301pe\u0301te\u0301", 1),
        ("cafe", "cafe\u0301", 0),
        ("x", "x\u0302", 1),  # Has no letter of its own, so the mark stays a part.
        ("x", "\u0302x", 1),
        ("ＴＥＡ", "my tea", 2),
        ("tea", "t\u00adea", 2),
        ("شاي", "أشرب شاي؟", 2),
        ("شاي", "الشاي", 1),
        ("चाय", "मुझे चाय।", 2),
        ("चाय", "चायवाला", 1),
        ("커피", "나는 커피 마셔", 2),
        ("커피", "커피를 마셔요", 1),
        # No spaces between words, so nobody can tell where one ends.
        ("茶", "我喝茶。", 2),
        ("コーヒー", "私はコーヒーが好き", 2),
        ("ชา", "ฉันดื่มชา", 2),
        ("มา", "ม้า", 0),  # Another vowel mark is another letter.
        ("tea", "茶tea茶", 2),
        ("🍵", "tea🍵time", 2),
        ("?!", "What?!", 0),
    ],
)
def test_words_of_all_scripts_end_where_they_end(task, lost, copy, found):
    with psycopg.connect(task.dsn) as c:
        words = [each for (each,) in c.execute("SELECT panestria.plain_words(%s)", (lost,)).fetchall() if each]
        assert c.execute("SELECT panestria.words_in(%s,%s::text[])", (copy, words)).fetchone() == (found,)


def test_words_of_all_scripts(task):
    """PostgreSQL has no list of all letters, so the migration has ranges of its own. Unicode's tables check them."""
    own_words = re.compile(
        "THAI|LAO|TIBETAN|MYANMAR|KHMER|TAI|CJK|KANGXI|HIRAGANA|KATAKANA|BOPOMOFO|IDEOGRAPH|HANGZHOU|VERTICAL KANA"
        "|MASU|KANBUN"
    )
    points = [n for n in range(1, 0x20000) if not 0xAC00 < n < 0xD7A3 and not 0xD800 <= n < 0xF900]
    points = [n for n in points if unicodedata.category(chr(n)) != "Cn" and not 0x16FE0 <= n < 0x1B300]
    # A sign that only stands for others is replaced by them first.
    points = [n for n in points if unicodedata.normalize("NFKC", f"a{chr(n)}a").lower() == f"a{chr(n)}a"]
    points.remove(ord("ς"))  # It counts as σ.
    with psycopg.connect(task.dsn) as c:
        rows = c.execute(
            "SELECT n,panestria.plain_words('a'||chr(n)||'a') FROM unnest(%s::int[]) n", (points,)
        ).fetchall()
    joined, split = set(), set()
    for number, words in rows:
        letter, kind = chr(number), unicodedata.category(chr(number))
        # Other numbers, such as a circled one, are signs of their own.
        if (
            (kind[0] == "L" or kind == "Nd")
            and not own_words.search(unicodedata.name(letter, ""))
            and words != f"a{letter}a"
        ):
            split.add(f"{number:04X}")
        if (
            number < 0x3000
            and kind in ("Po", "Pd", "Ps", "Pe", "Pi", "Pf", "Zs", "Zl", "Zp", "Cc")
            and words not in ("a a", f"a {letter} a")
        ):
            joined.add(f"{number:04X}")
    # A letter that split a word would make a purge delete a correction of something else.
    assert split == set()
    # Punctuation that does not end a word only makes a copy count as unsure, so a rare script may miss some.
    assert {n for n in joined if int(n, 16) < 0x700 or 0x2000 <= int(n, 16) < 0x2C00} == set()


def test_a_correction_with_a_longer_word_stays_and_is_named(task):
    request_id, _ = ask(task, answer="Yes")
    lost = add(task, "чай")
    sure, similar = (correct_answer(task, request_id, body, "Yes") for body in ("Люблю чай.", "Это был случай."))
    with psycopg.connect(task.dsn) as c:
        shown = MemoryPurge().preview(UnitOfWork(c), task.actor, lost.item_id)
    assert (shown["corrections"], shown["similar"]) == (1, [{"kind": "correction", "id": similar}])
    assert purge(task, lost.item_id)["corrections"] == 1
    with psycopg.connect(task.dsn) as c:
        left = [str(row[0]) for row in c.execute("SELECT id FROM panestria.user_correction")]
    assert left == [similar] and sure not in left


def test_copies_count_by_their_words(task, tmp_path):
    allow_editing(task)
    lost, tea = add(task, "I drink  Tea.\nEvery “Monday”", pinned=True), add(task, "tea")
    request_id, _ = ask(task, answer="Yes")
    plain = add(task, "My mother says: i drink tea, every Monday!")
    examples = {
        "copy": example(task, tmp_path, "What do you drink?", "I drink tea - every Monday."),
        "steam": example(task, tmp_path, "What drives an old locomotive?", "Steam."),
        "triangle": example(task, tmp_path, "How many sides has a triangle?", "Three."),
    }
    quote = correct_answer(task, request_id, "Wrong. It is late.", "Yes")
    with psycopg.connect(task.dsn) as c:
        uow = UnitOfWork(c)
        before = MemoryPurge().preview(uow, task.actor, lost.item_id)
        assert before == {
            "item_id": lost.item_id,
            "state": "ACTIVE",
            "row_version": 0,
            "texts": 1,
            "answers": 1,
            "corrections": 1,  # Of an answer that used the memory, whatever it says.
            "examples": 1,
            "single_word": False,
            "other_memories": [plain.item_id],
            "similar": [],
            "similar_count": 0,
        }
        single = MemoryPurge().preview(uow, task.actor, tea.item_id)
        assert (single["examples"], set(single["other_memories"])) == (1, {lost.item_id, plain.item_id})
        assert single["single_word"] is True
        assert single["similar"] == [{"kind": "example", "id": examples["steam"]}]
    result = purge(task, lost.item_id)
    assert {name: result[name] for name in ("texts", "answers", "corrections", "examples")} == {
        name: before[name] for name in ("texts", "answers", "corrections", "examples")
    }
    with psycopg.connect(task.dsn) as c:
        left = {row[0] for row in c.execute("SELECT review_sha256 FROM panestria.curated_example_review")}
        assert left == {examples["steam"], examples["triangle"]}
        assert c.execute("SELECT 1 FROM panestria.user_correction WHERE id=%s", (quote,)).fetchone() is None
        items = {str(row[0]) for row in c.execute("SELECT id FROM panestria.memory_item")}
        assert items == {tea.item_id, plain.item_id}
        assert MemoryPurge().preview(UnitOfWork(c), task.actor, lost.item_id) == result


# Copies that PostgreSQL keeps, and backups


def in_table_files(c, text: str) -> set[str]:
    """The tables and indexes with this text in their files, whether a query would find it or not."""
    c.execute("CHECKPOINT")
    found = c.execute(
        "SELECT oid::regclass::text,pg_relation_filepath(oid) FROM pg_class WHERE pg_relation_filepath(oid) IS NOT NULL"
    ).fetchall()
    return {
        name
        for name, path in found
        if c.execute("SELECT position(%s::bytea IN pg_read_binary_file(%s,true))>0", (text.encode(), path)).fetchone()[
            0
        ]
    }


def test_the_files_of_the_tables_keep_no_text_but_the_log_does(task):
    lost = add(task, pinned=True)
    add(task, OTHER)
    ask(task)
    with psycopg.connect(task.dsn, autocommit=True) as c:
        c.execute("ANALYZE")
        (written,) = c.execute("SELECT pg_walfile_name(pg_current_wal_lsn())").fetchone()
        purge(task, lost.item_id)
        # The guide says that this copy stays for a while. If it ever does not, the guide has to change.
        # A checkpoint can remove it, and other tests that use this server make many changes. So this comes first.
        (logged,) = c.execute(
            "SELECT bool_or(position('wiebelfisch'::bytea IN pg_read_binary_file('pg_wal/'||name))>0)"
            " FROM pg_ls_waldir() WHERE name ~ '^[0-9A-F]{24}$' AND name<=%s",
            (written,),
        ).fetchone()
        assert logged is True
        assert in_table_files(c, "Zwiebelfisch") >= {"panestria.memory_source", "panestria.memory_revision"}
        assert "panestria.ix_memory_fts" in in_table_files(c, "zwiebelfisch")
        with psycopg.connect(task.dsn) as other:
            assert remove_old_copies(other) is None
        assert in_table_files(c, "wiebelfisch") == set()
        assert in_table_files(c, "drink") >= {"panestria.memory_source", "panestria.memory_revision"}


def test_a_table_that_seems_empty_can_have_the_text_in_its_indexes(task):
    lost = add(task, pinned=True)
    with psycopg.connect(task.dsn, autocommit=True) as c:
        purge(task, lost.item_id)
        c.execute("VACUUM panestria.memory_source")  # As autovacuum does it.
        c.execute("VACUUM panestria.memory_revision")
        assert c.execute("SELECT pg_relation_size('panestria.memory_revision')").fetchone() == (0,)
        assert "panestria.ix_memory_fts" in in_table_files(c, "zwiebelfisch")
        with psycopg.connect(task.dsn) as other:
            assert remove_old_copies(other) is None
        assert in_table_files(c, "wiebelfisch") == set()


def test_a_table_that_takes_too_long_is_named_so_and_can_have_more_time(task, monkeypatch):
    lost = add(task)
    purge(task, lost.item_id)
    vacuum, full = memory_purge._vacuum, []

    def slow_disk(connection, table, options, seconds):
        if "FULL" in options and table.endswith("memory_source"):
            full.append(seconds)
            seconds = seconds if seconds > 10 else 0.001
        return vacuum(connection, table, options, seconds)

    monkeypatch.setattr(memory_purge, "_vacuum", slow_disk)
    monkeypatch.setattr(memory_purge, "_LARGE_BYTES", 0)
    with psycopg.connect(task.dsn) as other:
        assert remove_old_copies(other) == "too_slow" and full == [1.5]  # A second try would take as long.
    with psycopg.connect(task.dsn) as other:
        assert remove_old_copies(other, rewrite=True) is None and full[1] > 50


def test_a_large_table_with_digests_has_time_to_be_cleaned(task, monkeypatch):
    lost = add(task)
    purge(task, lost.item_id)
    vacuum, given = memory_purge._vacuum, {}

    def seen(connection, table, options, seconds):
        if not options:
            given[table] = seconds
        return vacuum(connection, table, options, seconds)

    monkeypatch.setattr(memory_purge, "_vacuum", seen)
    with psycopg.connect(task.dsn) as other:
        assert remove_old_copies(other) is None
    assert given["panestria.learning_record"] > 30


def test_old_copies_that_another_transaction_still_reads_are_reported(task, monkeypatch):
    lost = add(task)
    with psycopg.connect(task.dsn) as reader, psycopg.connect(task.dsn, autocommit=True) as c:
        reader.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        reader.execute("SELECT 1 FROM panestria.goal").fetchall()
        purge(task, lost.item_id)
        with psycopg.connect(task.dsn) as other:
            assert remove_old_copies(other, seconds=3) == "in_use"
        reader.rollback()
        with psycopg.connect(task.dsn) as other:
            assert remove_old_copies(other) is None
        assert in_table_files(c, "wiebelfisch") == set()
        # A table that is locked for long is no failure of the purge.
        reader.execute("LOCK TABLE panestria.memory_source")
        with psycopg.connect(task.dsn) as other:
            assert remove_old_copies(other, seconds=3) == "in_use"
        # Whoever asked for it waits. So it stops in time.
        tried: list[str] = []
        monkeypatch.setattr("panestria.memory.purge._written_anew", lambda _, table, seconds: tried.append(table))
        with psycopg.connect(task.dsn) as other:
            assert remove_old_copies(other, seconds=0) == "in_use" and tried == []


def test_old_copies_are_removed_although_a_table_was_busy_and_no_question_fails_meanwhile(task):
    lost = add(task)
    add(task, OTHER)
    purge(task, lost.item_id)
    fast = SimpleNamespace(**vars(task) | {"dsn": make_conninfo(task.dsn, options=API)})
    with psycopg.connect(task.dsn) as busy, psycopg.connect(task.dsn) as other, ThreadPoolExecutor(1) as pool:
        # Whoever reads a table hinders its rewriting. And whoever wants to read it now waits behind that.
        busy.execute("SELECT 1 FROM panestria.memory_source")
        cleaning = pool.submit(remove_old_copies, other)
        for _ in range(2):
            assert ask(fast, answer="Yes")[1].context.sources == ()
        assert not cleaning.done()
        busy.rollback()
        assert cleaning.result(20) is None


def test_a_purge_is_counted_before_its_answer(task):
    """The server keeps the connection of a purge open. Counts that it brings later would make clean tables look
    as if they still had old copies."""
    lost = add(task)
    with psycopg.connect(task.dsn) as purging, psycopg.connect(task.dsn, autocommit=True) as c:
        MemoryPurge().purge(purging, task.actor, lost.item_id, 0)
        purging.commit()
        (dead,) = c.execute("SELECT pg_stat_get_dead_tuples('panestria.memory_source'::regclass)").fetchone()
        assert dead == 1


def test_a_backup_from_before_brings_the_memory_back_and_it_can_be_purged_again(used):
    container = _fixture_container()

    def backup():
        name = str(conninfo_to_dict(used.dsn)["dbname"])
        command = ["docker", "exec", container, "pg_dump", "--username=panestria_synthetic", "--dbname=" + name]
        return subprocess.run([*command, "--format=custom"], capture_output=True, timeout=60, check=True).stdout

    before = backup()
    purge(used, used.item_id, 1)
    after = backup()
    with restore(used.dsn, container, before) as dsn:
        restored = SimpleNamespace(dsn=dsn, actor=used.actor)
        with psycopg.connect(dsn) as c:
            history = MemoryService().history(UnitOfWork(c), used.actor, used.item_id)
            assert [revision["body"] for revision in history["revisions"]] == [OLD, NEW]
        assert purge(restored, used.item_id, 1)["texts"] == 2
        assert traces_in(dump(restored), used.traces) == set()
    with restore(used.dsn, container, after) as dsn:
        restored = SimpleNamespace(dsn=dsn, actor=used.actor)
        assert traces_in(dump(restored), used.traces) == set()
        assert purge(restored, used.item_id, 1) == purge(used, used.item_id, 1)
        assert purge(restored, used.other.item_id)["answers"] == 2


def test_an_ask_without_memory_keeps_its_digest(task):
    """Only answers that had the text in their prompt lose what identifies them."""
    request_id, _ = ask(task, answer="I do not know.")
    lost = add(task)
    purge(task, lost.item_id)
    with psycopg.connect(task.dsn) as c:
        receipt = AskService().receipt(UnitOfWork(c), task.actor, request_id)
    assert receipt["response_sha256"] == sha256("I do not know.") and receipt["sources"] == []
