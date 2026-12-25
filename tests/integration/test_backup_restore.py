"""The drill: back up while a client writes, destroy everything, restore, compare, and go on working.

Commands that get killed or run out of something have a process of their own, as a user's do. The others run in the
one of the test, so that their coverage is measured. ``pg_dump`` and ``pg_restore`` are the ones of the
pinned image. The Build is a real Git repository with evidence, as in ``test_aos_027a.py``.
"""

from __future__ import annotations

import json
import os
import resource
import shutil
import signal
import subprocess
import sys
import threading
import time
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from build_support import BuildFixture, _git, _publish
from build_support import build as build
from psycopg import sql
from pydantic import SecretStr
from test_aos_027a import _approve, _target
from test_local_server import configuration
from test_profile_vault import TestKeys
from typer.testing import CliRunner

from migration_harness import (
    MigrationDatabase,
    current_head,
    disposable_database,
    migrated_copy,
    previous_head,
    seed_representative_rows,
)
from panestria.cli.main import app
from panestria.config_local import load_local_settings
from panestria.contracts.ask import AskSubmission, ProfileAskSubmission
from panestria.contracts.inference import InferenceResult, Usage
from panestria.contracts.memory import MemorySubmission
from panestria.contracts.profile import ProfileDocument
from panestria.contracts.profile_context import ProfileSelectionRequest
from panestria.execution.dbos_runtime import QUEUE_NAME, WORKFLOW_NAME, open_client
from panestria.execution.outbox import EffectExecutor
from panestria.kernel.ask import AskService
from panestria.kernel.build import BuildEvidenceService, BuildEvidenceStore
from panestria.kernel.local_setup import LocalSetupIntent, LocalSetupService
from panestria.kernel.repositories.tasks import append_event
from panestria.kernel.sessions import SessionService
from panestria.kernel.uow import UnitOfWork
from panestria.memory.keys import ProfileKeyHandle
from panestria.memory.profile import ProfileContext
from panestria.memory.service import MemoryService
from panestria.memory.vault import ProfileVault
from panestria.ops import backup
from panestria.ops.backup_file import BackupRejected, BackupWriter, Manifest
from panestria.verification.registry import CommandRegistry

PASSWORD = "placeholder-not-a-secret"
# What a restore ends, so that nothing happens twice. Every other value of every table comes back as it was.
SETTLED = {
    "panestria.approval_request": {"state"},
    "panestria.ask_request": {"state", "code"},
    "panestria.browser_session": {"revoked_at"},
    "panestria.pairing_challenge": {"used_at"},
    "panestria.task": {"row_version", "updated_at"},
    "dbos.workflow_status": {"status", "queue_name", "completed_at", "updated_at"},
}
ADDED = {"panestria.task_event", "panestria.learning_record"}


@pytest.fixture
def r1_task(r1_migration_task: dict[str, str]) -> dict[str, str]:
    """A database of its own, because the drill deletes it."""
    MigrationDatabase(r1_migration_task["dsn"]).migrate_dbos()
    return r1_migration_task


@dataclass
class Installation:
    dsn: str
    home: Path
    settings: Path

    @property
    def environment(self) -> dict[str, str]:
        clean = {key: value for key, value in os.environ.items() if not key.startswith(("PANESTRIA_", "XDG_"))}
        home = str(self.home)
        address = {"PANESTRIA_DATABASE_URL": self.dsn} if self.dsn else {}
        return {**clean, "HOME": home, "PANESTRIA_HOME": home + "/data", **address}

    def command(self, *arguments: object) -> list[str]:
        return [sys.executable, "-m", "panestria.cli.main", *map(str, arguments)]

    def run(self, *arguments: object, **options: Any) -> subprocess.CompletedProcess[str]:
        if options:
            done = subprocess.run(
                self.command(*arguments), env=self.environment, capture_output=True, text=True, timeout=300, **options
            )
        else:
            environment = {**dict.fromkeys(os.environ), **self.environment}  # None takes a variable away.
            result = CliRunner().invoke(app, [str(word) for word in arguments], env=environment)
            if result.exception is not None and not isinstance(result.exception, SystemExit):
                raise result.exception
            done = subprocess.CompletedProcess(arguments, result.exit_code, result.stdout, result.stderr)
        assert PASSWORD not in done.stdout + done.stderr and "Traceback" not in done.stderr, done.stderr
        return done

    def backup(self, output: Path, *more: object) -> dict[str, Any]:
        done = self.run("backup", "--output", output, *more)
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)

    def refused(self, *arguments: object, **options: Any) -> dict[str, str]:
        done = self.run(*arguments, **options)
        assert done.returncode == 2 and done.stdout == ""
        return json.loads(done.stderr.splitlines()[-1])

    def drop_database(self) -> None:
        server, name = self.dsn.rsplit("/", 1)
        with psycopg.connect(server + "/postgres", autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))

    def databases(self) -> set[str]:
        with psycopg.connect(self.dsn.rsplit("/", 1)[0] + "/postgres") as admin:
            return {row[0] for row in admin.execute("SELECT datname FROM pg_database").fetchall()}


@dataclass
class WithBuild(Installation):
    build: BuildFixture
    build_file: Path
    root: Path
    keys: TestKeys
    handle: ProfileKeyHandle

    def files(self) -> dict[str, tuple[int, bytes]]:
        """Private folders come back private, so only the owner's permissions count."""
        found = {}
        for path in [self.settings, self.settings.parent / "local-token", self.build_file, *self.root.rglob("*")]:
            if not path.name.endswith(".lock") and path.relative_to(self.home).parts[1:2] != ("workspaces",):
                body = path.read_bytes() if path.is_file() else b""
                found[str(path.relative_to(self.home))] = (path.stat().st_mode & 0o170700, body)
        return found


def new_installation(dsn: str, folder: Path, owner_id: str, project_id: str) -> Installation:
    home = folder / "home"
    for path in (home, home / "data", home / "data/local"):
        path.mkdir(mode=0o700)
    settings, body = configuration(home / "data/local")
    settings.write_text(json.dumps({**body, "owner_id": owner_id, "project_id": project_id}))
    return Installation(dsn, home, settings)


@pytest.fixture
def installed(build: BuildFixture, tmp_path: Path) -> WithBuild:
    """Something in every kind of table that the other restore tests know, and work that is not finished."""
    plain = new_installation(build.task["dsn"], tmp_path, build.actor.owner_id, build.actor.project_id)
    home, root = plain.home, plain.home / "build"
    root.mkdir(mode=0o700)
    # The Build folder as the product has it.
    build.protected.rename(root / "protected")
    (tmp_path / "evidence").rename(root / "reports")
    build.protected, build.bare = root / "protected", root / "protected" / build.bare.relative_to(build.protected)
    build.registry = CommandRegistry.load(build.protected / "check-bundle", "/synthetic/reviewed-python")
    build.service = BuildEvidenceService(BuildEvidenceStore(root / "reports"))
    (root / "workspaces/attempt").mkdir(parents=True, mode=0o700)
    (root / "workspaces/attempt/copy").write_text("made again by the next Build")
    (root / "operation.lock").touch(mode=0o600)
    build_file = home / "build.json"
    unused = {
        "certificates": "certificates",
        "native_binary": "claude",
        "native_config": "login",
        "skills_archive": "s",
    }
    document = {
        "schema_version": 1,
        "owner_id": build.actor.owner_id,
        "project_id": build.actor.project_id,
        "root": str(root),
        "certificate_sha256": "ab" * 32,
        "checks": [{"ref": "required", "script": "required_check.py", "sha256": "cd" * 32}],
        **{key: str(home / name) for key, name in unused.items()},
    }
    build_file.write_text(json.dumps(document))
    build_file.chmod(0o600)

    actor, keys = build.actor, TestKeys()
    handle = ProfileKeyHandle(
        owner_id=actor.owner_id, project_id=actor.project_id, profile_id=str(uuid4()), key_id=str(uuid4())
    )
    keys.provision(handle)
    vault = ProfileVault(keys, enabled=True)
    asks = AskService(profile_context=ProfileContext(vault))
    digest = _publish(build)
    with psycopg.connect(build.task["dsn"]) as c:
        uow = UnitOfWork(c)
        other = LocalSetupIntent(owner_id=str(uuid4()), project_id=str(uuid4()), intent="OFFLINE_ASK")
        LocalSetupService().initialize(uow, other)
        approved = ProfileDocument(
            fields={"communication": SecretStr("SHORT")}, approved_for_local_context=("communication",)
        )
        vault.create(uow, actor, handle, approved, consent_ref=str(uuid4()))
        c.commit()
        selected = ProfileSelectionRequest(
            profile_id=handle.profile_id,
            expected_row_version=0,
            fields=("communication",),
            purpose="RESPONSE_STYLE",
            destination="OFFLINE_LOCAL_MODEL",
        )
        common = {"project_id": actor.project_id, "question": "What is a database?", "context_tokens": 4096}
        private = ProfileAskSubmission(schema_version=2, request_id=str(uuid4()), profile=selected, **common)
        for submission in (private, AskSubmission(request_id=str(uuid4()), **common)):
            answer(c, asks, build, submission)
        asks.prepare(uow, actor, AskSubmission(request_id=str(uuid4()), **common))  # Nobody answers this one.
        memory = MemoryService()
        item = memory.add(uow, actor, MemorySubmission(body="Use MySQL", label="PRIVATE", pinned=True))
        memory.correct(
            uow, actor, item.item_id, 0, MemorySubmission(body="Use PostgreSQL", label="PRIVATE", pinned=True)
        )
        c.commit()
        sessions = SessionService(b"synthetic-session-secret-of-32-bytes")
        sessions.pair(uow, actor, sessions.issue_pairing_code(uow, actor))
        sessions.issue_pairing_code(uow, actor)
        c.commit()
        build.service.request_merge(uow, actor, build.task["task"], digest, "refs/heads/main")
        c.commit()
    engine, client = open_client(build.task["dsn"])
    try:
        workflow = {"queue_name": QUEUE_NAME, "workflow_name": WORKFLOW_NAME, "workflow_id": f"drill-{uuid4()}"}
        client.enqueue(workflow, build.task["task"], "ab" * 32, 1)
    finally:
        client.destroy()
        engine.dispose()
    return WithBuild(plain.dsn, home, plain.settings, build, build_file, root, keys, handle)


def answer(c: psycopg.Connection[Any], asks: AskService, build: BuildFixture, submission: AskSubmission) -> None:
    uow = UnitOfWork(c)
    prepared = asks.prepare(uow, build.actor, submission)
    c.commit()
    inference = asks.claim(uow, build.actor, prepared)
    result = InferenceResult(inference.model_ref, "A place for data", Usage(12, 3, 0), 0.2, 0.1)
    asks.finish(uow, build.actor, submission.request_id, result)
    c.commit()


class Writer(threading.Thread):
    """A client that keeps writing rows, evidence and commits. It counts what is safely stored."""

    def __init__(self, installed: WithBuild) -> None:
        super().__init__()
        self.installed, self.stored, self.stop, self.failure = installed, 0, threading.Event(), list[BaseException]()

    def run(self) -> None:
        build = self.installed.build
        try:
            with psycopg.connect(self.installed.dsn) as c:
                while not self.stop.is_set():
                    report = f"report {self.stored}".encode()
                    digest = build.service.store.write_report(report)
                    tree = _git(build.bare, "rev-parse", f"{build.base}^{{tree}}")
                    commit = _git(
                        build.bare, "-c", "user.name=x", "-c", "user.email=x@panestria.invalid",
                        "commit-tree", tree, "-m", digest,
                    )  # fmt: skip
                    _git(build.bare, "update-ref", f"refs/panestria/candidates/{commit}", commit)
                    if self.stored % 5 == 4:
                        _git(build.bare, "pack-refs", "--all")
                    append_event(
                        UnitOfWork(c),
                        goal_id=build.task["goal"],
                        task_id=build.task["task"],
                        kind="drill.written",
                        actor=build.actor.owner_id,
                        payload={"n": self.stored, "report": digest, "commit": commit},
                    )
                    c.commit()
                    self.stored += 1
        except BaseException as error:
            self.failure.append(error)

    def __enter__(self) -> Writer:
        self.start()
        deadline = time.monotonic() + 30
        while self.stored < 5:
            assert not self.failure and time.monotonic() < deadline, self.failure
            time.sleep(0.01)
        return self

    def __exit__(self, *_: object) -> None:
        self.stop.set()
        self.join()
        assert not self.failure, self.failure


def schema(database: MigrationDatabase) -> list[str]:
    """PostgreSQL writes ``(a AND b) AND c`` without the parentheses once it has read its own dump."""
    lines = database.schema_fingerprint().splitlines()
    return sorted(line.replace("(", "").replace(")", "") for line in lines)


def written(dsn: str) -> list[dict[str, Any]]:
    with psycopg.connect(dsn) as c:
        query = "SELECT payload FROM panestria.task_event WHERE kind='drill.written' ORDER BY seq"
        return [row[0] for row in c.execute(query).fetchall()]


def test_backup_destroy_restore_and_go_on(installed: WithBuild, tmp_path: Path) -> None:
    build, file = installed.build, tmp_path / "panestria.zip"
    with Writer(installed) as writer:
        before = writer.stored
        summary = installed.backup(file, "--build-config", installed.build_file)
        after = writer.stored
    assert after > before, "the client did not write during the backup"
    assert file.stat().st_mode & 0o777 == 0o600 and [p.name for p in tmp_path.glob(".panestria*")] == []
    assert summary["status"] == "BACKED_UP" and summary["schema_revision"] == current_head()
    assert summary["notices"] == [backup._NO_KEY]  # Every file that the database names is there.
    (told, _) = installed.backup(tmp_path / "without.zip")["notices"]
    assert "files of Build are NOT in this backup" in told and "--build-config" in told
    assert json.loads(installed.run("backup", "verify", file).stdout)["status"] == "COMPLETE"
    assert PASSWORD.encode() not in file.read_bytes()

    source = MigrationDatabase(installed.dsn)
    rows, files, objects = source.data_snapshot(), installed.files(), schema(source)
    empty = {name for name, table in rows.items() if not table["rows"]}
    filled = {"profile_revision", "ask_profile_context", "learning_record", "memory_revision", "build_evidence"}
    filled |= {"local_project_setup", "browser_session", "approval_request", "check_run", "project_policy_revision"}
    assert not empty & {f"panestria.{name}" for name in filled} and rows["dbos.workflow_status"]["rows"]

    installed.drop_database()
    shutil.rmtree(installed.home / "data")
    shutil.rmtree(installed.root)
    installed.build_file.unlink()
    # Where the file unpacks on this computer is not decided by the file.
    assert installed.refused("restore", file) == {
        "code": "restore_places_required",
        "build_config": str(installed.build_file),
        "build_root": str(installed.root),
    }
    done = installed.run("restore", file, "--build-config", installed.build_file, "--build-root", installed.root)
    assert done.returncode == 0, done.stderr
    result = json.loads(done.stdout)
    assert result["status"] == "RESTORED" and result["upgraded_from"] is None
    assert result["settled"] == {
        "approvals_closed": 1,
        "approvals_still_valid": 0,
        "attempts_ended": 0,
        "background_still_queued": 0,
        "effects_to_reconcile": 0,
        "pairing_codes_ended": 1,
        "places_held": 0,
        "places_lost": 0,
        "questions_ended": 1,
        "reviews_denied": 0,
        "sessions_ended": 1,
        "workflows_ended": 1,
    }

    with psycopg.connect(installed.dsn) as c:  # Or DBOS would go on with it at its next start.
        assert c.execute("SELECT status FROM dbos.workflow_status").fetchall() == [("CANCELLED",)]

    # Every row is back as it was at one moment of the backup, and only what must not be repeated has ended.
    assert schema(source) == objects
    kept = [entry["n"] for entry in written(installed.dsn)]
    assert kept == list(range(len(kept))) and before <= len(kept) <= after
    restored = source.data_snapshot()
    assert restored.keys() == rows.keys()
    for name, table in rows.items():
        there = {row for row in table["rows"]}
        if name == "panestria.task_event":
            place = table["columns"].index("payload")
            there = {row for row in there if json.loads(str(row[place])).get("n", 0) < len(kept)}
        columns = [i for i, column in enumerate(table["columns"]) if column not in SETTLED.get(name, set())]
        now = [tuple(row[i] for i in columns) for row in restored[name]["rows"]]
        assert {tuple(row[i] for i in columns) for row in there} <= set(now), name
        assert len(now) == len(there) + (1 if name in ADDED else 0), name

    # Every file is back, and everything that a restored row names.
    found = installed.files()
    assert {name: files[name] for name in found if not name.startswith("build/protected")} == {
        name: body for name, body in found.items() if not name.startswith("build/protected")
    }
    assert {"data/local/local.json", "data/local/local-token", "build.json"} <= found.keys()
    assert not (installed.root / "workspaces").exists() and not (installed.root / "operation.lock").exists()
    _git(build.bare, "fsck", "--strict", "--no-dangling")
    for entry in written(installed.dsn):
        assert build.service.store.read_blob(entry["report"])
        assert _git(build.bare, "rev-parse", f"refs/panestria/candidates/{entry['commit']}") == entry["commit"]
    models = installed.settings.parent / "public-models"
    assert any(str(models) in notice for notice in result["notices"])  # They are downloaded again.
    for folder in ("blobs", "manifests"):
        (models / folder).mkdir(parents=True)
    assert load_local_settings(installed.settings)[0].token_file == installed.settings.parent / "local-token"

    go_on(installed)


def go_on(installed: WithBuild) -> None:
    """A new question, the next event number, and the change that waited for its approval."""
    build = installed.build
    vault = ProfileVault(installed.keys, enabled=True)
    with psycopg.connect(installed.dsn) as c:
        newest = c.execute("SELECT max(seq) FROM panestria.task_event").fetchone()[0]
        question = AskSubmission(request_id=str(uuid4()), project_id=build.actor.project_id, question="And now?")
        answer(c, AskService(), build, question)
        assert vault.read(UnitOfWork(c), build.actor, installed.handle.profile_id)[1].fields["communication"]
        digest = c.execute("SELECT sha256 FROM panestria.build_evidence").fetchone()[0].strip()
    effect = _approve(build, digest)
    EffectExecutor(lambda: psycopg.connect(installed.dsn), _target(build)).dispatch(build.actor, effect)
    assert _git(build.bare, "rev-parse", "refs/heads/main") == build.candidate
    with psycopg.connect(installed.dsn) as c:
        build.service.complete_confirmed(UnitOfWork(c), build.actor, build.task["task"], digest, effect)
        numbers = [r[0] for r in c.execute("SELECT seq FROM panestria.task_event WHERE seq>%s", (newest,)).fetchall()]
        assert numbers and len(set(numbers)) == len(numbers)
    assert json.loads(installed.run("db", "status").stdout)["current_is_head"] is True


@pytest.fixture
def small(r1_database: str, tmp_path: Path) -> Iterator[Installation]:
    """An installation with one owner and no Build."""
    with migrated_copy(r1_database, "backup") as database:
        with database.connect() as c:
            request = LocalSetupIntent(owner_id=str(uuid4()), project_id=str(uuid4()), intent="OFFLINE_ASK")
            LocalSetupService().initialize(UnitOfWork(c), request)
        yield new_installation(database.dsn, tmp_path, str(request.owner_id), str(request.project_id))


def owners(installed: Installation) -> int:
    with psycopg.connect(installed.dsn) as c:
        return int(c.execute("SELECT count(*) FROM panestria.principal").fetchone()[0])


def copies() -> set[str]:
    """The containers of dumps and loads. Another test may have one too, so compare before and after."""
    command = ["docker", "ps", "--all", "--quiet", "--filter", "label=panestria.purpose=database-copy"]
    return set(subprocess.check_output(command, text=True).split())


def eventually(condition: Any, seconds: float = 30) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.01)


@contextmanager
def started(installed: Installation, *arguments: object) -> Iterator[subprocess.Popen[bytes]]:
    process = subprocess.Popen(
        installed.command(*arguments), env=installed.environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    try:
        yield process
    finally:
        process.kill()
        process.communicate()


@pytest.mark.parametrize("ended_by", [signal.SIGKILL, signal.SIGINT])
def test_a_backup_that_is_interrupted_leaves_no_backup(small: Installation, tmp_path: Path, ended_by: int) -> None:
    file, earlier = tmp_path / "panestria.zip", copies()
    with started(small, "backup", "--output", file) as process:
        eventually(lambda: any(path.stat().st_size for path in tmp_path.glob(".panestria-backup-*")) or process.poll())
        assert process.poll() is None
        process.send_signal(ended_by)
        process.wait(30)
    assert not file.exists()
    left = list(tmp_path.glob(".panestria-backup-*"))
    assert len(left) == (1 if ended_by == signal.SIGKILL else 0)
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in left)
    eventually(lambda: not copies() - earlier)
    # The next one works, and takes away what is left.
    assert small.backup(file)["status"] == "BACKED_UP"
    assert not list(tmp_path.glob(".panestria-backup-*"))


@pytest.fixture
def secret(small: Installation) -> Iterator[bytes]:
    """A password that no other test has in a command line at the same time."""
    role, password, dsn = f"drill_{uuid4().hex}", f"only-here-{uuid4().hex}", small.dsn
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute(sql.SQL("CREATE ROLE {} SUPERUSER LOGIN PASSWORD {}").format(sql.Identifier(role), password))
    small.dsn = f"postgresql://{role}:{password}@{dsn.split('@', 1)[1]}"
    try:
        yield password.encode()
    finally:
        small.dsn = dsn
        small.drop_database()  # It belongs to the role now.
        with psycopg.connect(dsn.rsplit("/", 1)[0] + "/postgres", autocommit=True) as admin:
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


def test_the_password_is_in_no_command_line_and_no_container(
    small: Installation, tmp_path: Path, secret: bytes
) -> None:
    seen, containers, earlier, logs = 0, set[str](), copies(), set[str]()
    for arguments in (("backup", "--output", tmp_path / "file.zip"), ("restore", tmp_path / "file.zip")):
        if arguments[0] == "restore":
            small.drop_database()
        with started(small, *arguments) as process:
            while process.poll() is None:
                for path in Path("/proc").glob("[0-9]*/cmdline"):
                    with suppress(OSError):
                        line = path.read_bytes()
                        assert secret not in line, line
                        seen += b"pg_dump" in line or b"pg_restore" in line
                for name in copies() - containers - earlier:
                    shown = subprocess.run(["docker", "inspect", name], capture_output=True, check=False).stdout
                    assert secret not in shown
                    containers.add(name)
                    logs |= {container["HostConfig"]["LogConfig"]["Type"] for container in json.loads(shown)}
            output, errors = process.communicate()
            assert process.returncode == 0 and secret not in output + errors, errors
    # Any other log would keep a second copy of the whole database.
    assert seen and containers and logs == {"none"}


def test_a_full_disk_leaves_no_backup(small: Installation, tmp_path: Path) -> None:
    """The kernel refuses to write more, as with a full disk. For other errors than that see tests/unit."""
    file, limit = tmp_path / "panestria.zip", 20_000
    refused = small.refused(
        "backup", "--output", file, preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
    )
    assert refused == {"code": "backup_disk_full"}
    assert not file.exists() and not list(tmp_path.glob(".panestria-backup-*"))


def test_a_changed_byte_is_refused_before_anything_happens(small: Installation, tmp_path: Path) -> None:
    file = tmp_path / "panestria.zip"
    small.backup(file)
    body = file.read_bytes()
    with zipfile.ZipFile(file) as archive:
        start = archive.getinfo("database.dump").header_offset
    small.drop_database()
    databases = small.databases()
    # The first header, the dump, the settings, the manifest, the list at the end, and the last byte.
    places = [0, start + 200, len(body) // 2, body.rindex(b"local-token"), body.rindex(b"created_at"), len(body) - 100]
    for place in (*places, len(body) - 1):
        damaged = tmp_path / "damaged.zip"
        damaged.write_bytes(body[:place] + bytes([body[place] ^ 1]) + body[place + 1 :])
        with pytest.raises(BackupRejected, match="^backup_damaged$"):
            backup.verify(damaged)
    assert small.refused("backup", "verify", damaged) == small.refused("restore", damaged) == {"code": "backup_damaged"}
    damaged.write_bytes(body[:-1000])
    assert small.refused("restore", damaged) == {"code": "backup_damaged"}
    assert small.databases() == databases


def test_a_dump_that_postgresql_cannot_read_is_refused(tmp_path: Path) -> None:
    """Every checksum fits, because the file was made with this dump."""
    file = tmp_path / "wrong.zip"
    writer = BackupWriter(file)
    writer.add("database.dump", [b"PGDMP and then something else"])
    writer.close(
        Manifest(
            panestria_version="1", schema_revision=current_head(), created_at="now", installation="/", rows={},
            folders=[], parts=writer.parts,
        )
    )  # fmt: skip
    writer.publish()
    with pytest.raises(BackupRejected, match="^backup_dump_unreadable$"):
        backup.verify(file)


def test_restore_never_replaces_anything(small: Installation, tmp_path: Path) -> None:
    file, server = tmp_path / "panestria.zip", small.dsn.rsplit("/", 1)[0]
    small.backup(file)
    assert small.refused("backup", "--output", file) == {"code": "backup_file_exists"}
    assert small.refused("restore", file) == {"code": "restore_database_not_empty"}
    assert owners(small) == 1

    # An empty database, and one that only has the tables, are both empty. Another program's table is not.
    small.drop_database()
    with psycopg.connect(server + "/postgres", autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(small.dsn.rsplit("/", 1)[1])))
    with psycopg.connect(small.dsn, autocommit=True) as c:
        c.execute("CREATE TABLE somebody_elses(id int)")
        assert small.refused("restore", file) == {"code": "restore_database_not_empty"}
        c.execute("DROP TABLE somebody_elses")
        # This connection still uses the database.
        assert small.refused("restore", file) == {"code": "restore_database_in_use"}
    token = small.settings.parent / "local-token"
    original = token.read_bytes()
    token.write_text("the token of a newer installation")
    assert small.refused("restore", file) == {"code": "restore_file_exists", "path": str(token)}
    assert token.read_text() == "the token of a newer installation"
    token.write_bytes(original)
    small.settings.unlink()
    assert small.run("db", "upgrade").returncode == 0
    databases = small.databases()

    # The files that are still there are the ones of the backup, so they stay.
    result = json.loads(small.run("restore", file).stdout)
    assert result["status"] == "RESTORED" and owners(small) == 1 and small.settings.exists()
    assert small.databases() == databases  # Nothing is left of the ones that were refused.


def test_two_installations_are_never_mixed(small: Installation, tmp_path: Path) -> None:
    file, elsewhere = tmp_path / "panestria.zip", tmp_path / "elsewhere"
    elsewhere.mkdir()
    other, body = configuration(elsewhere)
    # The address of the terminal comes first, but these are the settings of another database.
    assert small.refused("backup", "--output", file, "--config", other) == {"code": "database_of_another_installation"}
    build = elsewhere / "build.json"
    paths = ("root", "certificates", "native_binary", "native_config", "skills_archive")
    checks = [{"ref": "required", "script": "required_check.py", "sha256": "cd" * 32}]
    rest = {"schema_version": 1, "certificate_sha256": "ab" * 32, "checks": checks}
    ids = {name: body[name] for name in ("owner_id", "project_id")}
    build.write_text(json.dumps({**rest, **ids, **dict.fromkeys(paths, str(elsewhere))}))
    build.chmod(0o600)
    refused = small.refused("backup", "--output", file, "--build-config", build)
    assert refused == {"code": "build_of_another_installation"}

    stored = small.home / "data/database.url"
    stored.write_text(small.dsn)
    stored.chmod(0o600)
    exported, small.dsn = small.dsn, ""  # This terminal has no address, so the stored one is used.
    code = "database_address_required_for_these_settings"
    assert small.refused("backup", "--output", file, "--config", other) == {"code": code}
    assert not file.exists()
    small.backup(file)
    assert small.refused("restore", file) == {"code": "restore_database_not_empty"}
    small.dsn = exported + "_other"
    differs = {"code": "stored_database_address_differs", "file": str(stored)}
    assert small.refused("restore", file) == differs
    small.dsn = exported


def test_a_killed_restore_changes_nothing_and_can_be_repeated(small: Installation, tmp_path: Path) -> None:
    file = tmp_path / "panestria.zip"
    small.backup(file)
    small.drop_database()
    databases, small_name = small.databases(), small.dsn.rsplit("/", 1)[1]
    small.settings.unlink()
    with started(small, "restore", file) as process:
        eventually(lambda: any("_restore_" in name for name in small.databases()) or process.poll() is not None)
        assert process.poll() is None
        process.kill()
        process.wait()
    assert len(small.databases() - databases) == 1 and small_name not in small.databases()
    assert not small.settings.exists()
    assert small.run("restore", file).returncode == 0
    assert small.databases() == databases | {small_name} and owners(small) == 1 and small.settings.exists()


def test_an_older_backup_is_upgraded_and_a_newer_one_refused(r1_database: str, tmp_path: Path) -> None:
    file = tmp_path / "panestria.zip"
    with disposable_database(r1_database, previous_head(), dbos=True, label="backup") as database:
        created = seed_representative_rows(database)
        old = new_installation(database.dsn, tmp_path, created["owner"], created["project"])
        assert old.backup(file)["schema_revision"] == previous_head()
        # The owner can see it in time, and once more when it happens. The upgrade itself does what it did before.
        advice, status = {"notice": "make_a_backup_first", "command": "panestria backup"}, old.run("db", "status")
        assert json.loads(status.stderr) == advice and json.loads(status.stdout)["current_is_head"] is False
        upgraded = old.run("db", "upgrade")
        assert json.loads(upgraded.stderr) == advice
        assert json.loads(upgraded.stdout) == {"status": "UPGRADED", "from": previous_head(), "to": current_head()}
        assert old.run("db", "upgrade").stderr == old.run("db", "status").stderr == ""

        # Back to the time before the upgrade, with the files that are still there.
        old.drop_database()
        result = json.loads(old.run("restore", file).stdout)
        assert result["upgraded_from"] == previous_head() and result["schema_revision"] == current_head()
        # Their project has no policy, so its one approval is closed because nobody has answered it.
        assert result["settled"]["approvals_closed"] == result["settled"]["workflows_ended"] == 1
        with database.connect() as c:
            assert database.revision() == current_head()
            query = "SELECT count(*) FROM panestria.task_event WHERE kind='goal.created'"
            assert c.execute(query).fetchone() == (created["events"],)
            c.execute("UPDATE alembic_version SET version_num='9999_from_a_newer_release'")
        newer = tmp_path / "newer.zip"
        old.backup(newer)
        old.drop_database()
        assert old.refused("restore", newer) == {"code": "backup_schema_newer_than_package"}
