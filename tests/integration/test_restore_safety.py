"""What a restore must never do: lose something, mix two installations, or leave half of one.

Each test breaks one step of a real restore in this process. ``test_backup_restore.py`` has the complete drill.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from test_backup_restore import Installation, new_installation, owners
from test_backup_restore import small as small
from test_research_brief import QUESTION, brief_context, inspect
from test_research_requests import research as research
from test_research_source_provenance import observations as observations

from migration_harness import disposable_database
from panestria.execution.dbos_runtime import QUEUE_NAME, WORKFLOW_NAME, open_client
from panestria.ops import backup, postgres_client
from panestria.ops import restore as restoring
from panestria.ops.backup_file import DUMP, BackupFile, BackupRejected, BackupWriter

brief_context = brief_context  # A fixture.
CONTRACT = Path(__file__).resolve().parents[2] / "docs/fixtures/synthetic-goal-contract.json"


class Build:
    """A Build folder with one report and a repository, and the options that name it."""

    def __init__(self, installed: Installation) -> None:
        body = json.loads(installed.settings.read_text())
        self.config, self.root = installed.home / "build.json", installed.home / "build"
        self.report = self.root / "reports/one"
        self.repository = self.root / "protected/owner/project/destination.git"
        self.report.parent.mkdir(parents=True, mode=0o700)
        self.report.write_text("evidence")
        self.repository.parent.mkdir(parents=True, mode=0o700)
        source = installed.home / "source"
        author = ("-c", "user.name=x", "-c", "user.email=x@panestria.invalid")
        for command in (
            ("init", "--quiet", source),
            ("-C", source, *author, "commit", "--quiet", "--allow-empty", "-m", "first"),
            ("clone", "--quiet", "--bare", source, self.repository),
        ):
            subprocess.run(["git", *map(str, command)], check=True)
        document = {
            "schema_version": 1,
            "owner_id": body["owner_id"],
            "project_id": body["project_id"],
            "certificate_sha256": "ab" * 32,
            "checks": [{"ref": "required", "script": "required_check.py", "sha256": "cd" * 32}],
            "root": str(self.root),
            **dict.fromkeys(("certificates", "native_binary", "native_config", "skills_archive"), str(source)),
        }
        self.config.write_text(json.dumps(document))
        self.config.chmod(0o600)
        self.places = ("--build-config", self.config, "--build-root", self.root)

    def files(self) -> set[str]:
        return {str(path.relative_to(self.root)) for path in self.root.rglob("*") if path.is_file()}


@pytest.fixture
def saved(small: Installation, tmp_path: Path) -> SimpleNamespace:
    """A backup with a Build. Its database is empty now, and its files are gone."""
    build, file = Build(small), tmp_path / "panestria.zip"
    small.backup(file, "--build-config", build.config)
    expected = build.files()
    small.drop_database()
    create(small, small.dsn.rsplit("/", 1)[1])
    lost = [small.settings, small.settings.parent / "local-token", build.config, build.root]
    for path in lost:
        path.rename(small.home / f"original-{path.name}")
    return SimpleNamespace(
        installed=small, build=build, file=file, expected=expected, lost=lost, databases=small.databases()
    )


def create(installed: Installation, name: str, more: str = "") -> None:
    with psycopg.connect(installed.dsn.rsplit("/", 1)[0] + "/postgres", autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {} " + more).format(sql.Identifier(name)))


def restore(saved: SimpleNamespace) -> dict[str, Any]:
    done = saved.installed.run("restore", saved.file, *saved.build.places)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def require_nothing_changed(saved: SimpleNamespace) -> None:
    assert not [path for path in saved.lost if path.exists()]
    assert not list(saved.installed.home.rglob(".*.restoring"))
    assert saved.installed.databases() == saved.databases


def require_complete(saved: SimpleNamespace) -> None:
    assert owners(saved.installed) == 1 and saved.build.files() >= saved.expected
    assert all(path.exists() for path in saved.lost)
    assert not list(saved.installed.home.rglob(".*.restoring"))
    assert saved.installed.databases() == saved.databases
    with psycopg.connect(saved.installed.dsn) as c:  # With this mark, the next restore would delete it.
        assert c.execute(
            "SELECT shobj_description(oid,'pg_database') FROM pg_database WHERE datname=current_database()"
        ).fetchone() == (None,)


def before(monkeypatch: pytest.MonkeyPatch, owner: Any, name: str, happens: Callable[..., object]) -> None:
    """``happens`` gets the arguments of the function, just before it."""
    real = getattr(owner, name)

    def changed(*arguments: Any, **options: Any) -> Any:
        happens(*arguments, **options)
        return real(*arguments, **options)

    monkeypatch.setattr(owner, name, changed)


def once(happens: Callable[[], object]) -> Callable[..., None]:
    """Not again in the restore that ``happens`` starts itself, and not when the restore is repeated."""
    left = [happens]

    def first(*_: Any, **__: Any) -> None:
        if left:
            left.pop()()

    return first


def test_a_second_restore_waits_for_its_turn(saved: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """Or it would delete the unfinished database of the first one."""
    installed, refused = saved.installed, list[dict[str, str]]()

    def second() -> None:
        refused.append(installed.refused("restore", saved.file, *saved.build.places, cwd=installed.home))

    before(monkeypatch, postgres_client, "load", once(second))
    restore(saved)
    assert refused == [{"code": "restore_already_running"}]
    require_complete(saved)


def test_two_restores_never_share_a_folder(saved: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two databases, so the lock of the database does not help."""
    first, refused = saved.installed, list[dict[str, str]]()
    second = Installation(first.dsn + "_2", first.home.parent / "second", first.settings)
    second.home.mkdir(mode=0o700)

    def meanwhile() -> None:
        places = ("--build-config", second.home / "build.json", "--build-root", saved.build.root)
        refused.append(second.refused("restore", saved.file, *places, cwd=first.home))

    before(monkeypatch, restoring, "protected_git", once(meanwhile))  # Everything is unpacked, but has no name yet.
    restore(saved)
    assert refused == [{"code": "restore_already_running"}]
    require_complete(saved)


def test_what_was_written_meanwhile_is_not_lost(saved: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    dsn = saved.installed.dsn

    def somebody_writes() -> None:
        with psycopg.connect(dsn) as c:
            c.execute("CREATE TABLE somebody_elses(id int)")

    before(monkeypatch, restoring, "_end_workflows", once(somebody_writes))
    refused = saved.installed.refused("restore", saved.file, *saved.build.places)
    assert refused == {"code": "restore_database_not_empty"}
    require_nothing_changed(saved)
    with psycopg.connect(dsn) as c:
        c.execute("DROP TABLE somebody_elses")

    # Even after the last look: then the database has another name, but it is still there.
    look, looks = restoring._require_empty, list[str]()

    def write_after_the_second(url: str) -> None:
        look(url)
        looks.append(url)
        if len(looks) == 2:
            somebody_writes()

    monkeypatch.setattr(restoring, "_require_empty", write_after_the_second)
    result = restore(saved)
    (kept,) = saved.installed.databases() - saved.databases
    assert any(kept in notice for notice in result["notices"]) and owners(saved.installed) == 1
    with psycopg.connect(dsn.rsplit("/", 1)[0] + "/" + kept) as c:
        assert c.execute("SELECT count(*) FROM somebody_elses").fetchone() == (0,)
    saved.installed.dsn = dsn.rsplit("/", 1)[0] + "/" + kept
    saved.installed.drop_database()


@pytest.mark.parametrize("which", ["the empty one", "the new one"])
def test_a_database_that_cannot_get_its_name_changes_nothing(
    saved: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    """The files are in their place by then, and one of the two databases may have its other name."""
    connections = list[psycopg.Connection[Any]]()

    def use(database: Any) -> None:
        url = saved.installed.dsn if which == "the empty one" else database.url
        connections.append(psycopg.connect(url))

    before(monkeypatch, restoring._Database, "take_the_name", use)
    refused = saved.installed.refused("restore", saved.file, *saved.build.places)
    assert refused == {"code": "restore_database_in_use"}
    connections[0].close()
    require_nothing_changed(saved)
    monkeypatch.undo()
    restore(saved)
    require_complete(saved)


def test_ctrl_c_before_the_last_step_changes_nothing(saved: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    before(monkeypatch, restoring, "protected_git", lambda *_: os.kill(os.getpid(), signal.SIGINT))
    done = saved.installed.run("restore", saved.file, *saved.build.places)
    assert done.returncode not in {0, 2} and done.stdout == ""
    require_nothing_changed(saved)
    monkeypatch.undo()
    restore(saved)
    require_complete(saved)


@pytest.mark.parametrize("step", ["in_place", "take_the_name", "drop_the_empty_one"])
def test_ctrl_c_does_not_stop_the_last_step(saved: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, step: str) -> None:
    pressed = list[int]()

    def press(*_: Any) -> None:
        pressed.append(1)
        os.kill(os.getpid(), signal.SIGINT)

    before(monkeypatch, restoring._Files if step == "in_place" else restoring._Database, step, press)
    assert restore(saved)["status"] == "RESTORED" and pressed
    require_complete(saved)
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


@pytest.mark.parametrize("error", [KeyboardInterrupt, psycopg.OperationalError])
def test_nothing_takes_the_files_away_once_the_database_has_its_name(
    saved: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, error: type[BaseException]
) -> None:
    real = restoring._Database.take_the_name

    def cut(database: Any) -> None:
        real(database)
        raise error  # The answer of the server is lost.

    monkeypatch.setattr(restoring._Database, "take_the_name", cut)
    done = saved.installed.run("restore", saved.file, *saved.build.places)
    assert done.returncode != 0 and owners(saved.installed) == 1 and saved.build.files() >= saved.expected
    assert all(path.exists() for path in saved.lost)
    (empty,) = saved.installed.databases() - saved.databases
    assert empty.endswith("_empty")
    create_server = saved.installed.dsn.rsplit("/", 1)[0]
    Installation(f"{create_server}/{empty}", saved.installed.home, saved.installed.settings).drop_database()


KILLED = """
import os, signal, sys
from panestria.cli.main import app
from panestria.ops import restore
name, after = sys.argv.pop(1), sys.argv.pop(1) == "after"
owner = restore._Files if name == "_unpack" else restore._Database
real = getattr(owner, name)
def killed(*arguments):
    if after:
        real(*arguments)
    os.kill(os.getpid(), signal.SIGKILL)
setattr(owner, name, killed)
sys.argv[0] = "panestria"
app()
"""


@pytest.mark.parametrize("step", ["_unpack before", "_unpack after", "take_the_name before", "take_the_name after"])
def test_a_restore_that_is_killed_is_repeated_or_complete(saved: SimpleNamespace, step: str) -> None:
    installed = saved.installed
    arguments = ["restore", saved.file, *saved.build.places]
    done = subprocess.run(
        [sys.executable, "-c", KILLED, *step.split(), *map(str, arguments)],
        env=installed.environment, capture_output=True, timeout=120, check=False,
    )  # fmt: skip
    assert done.returncode == -signal.SIGKILL, done.stderr
    left = installed.databases() - saved.databases
    assert len(left) == 1 and saved.databases <= installed.databases()  # The name is never missing.
    if step == "take_the_name after":
        assert owners(installed) == 1 and saved.build.files() >= saved.expected
        assert installed.refused(*arguments) == {"code": "restore_database_not_empty"}
        server = installed.dsn.rsplit("/", 1)[0]
        Installation(f"{server}/{left.pop()}", installed.home, installed.settings).drop_database()
    else:
        restore(saved)
    require_complete(saved)


def with_rows(file: Path, target: Path, **changes: int) -> Path:
    """The same backup, but its manifest promises other rows."""
    with BackupFile(file) as good:
        writer = BackupWriter(target)
        for part in good.manifest.parts:
            writer.add(part.name, good.read(part.name), part.mode)
        rows = good.manifest.rows | {f"panestria.{name}": number for name, number in changes.items()}
        writer.close(good.manifest.model_copy(update={"rows": rows}))
        writer.publish()
    return target


def test_a_database_with_other_rows_than_promised_is_refused(saved: SimpleNamespace, tmp_path: Path) -> None:
    wrong = with_rows(saved.file, tmp_path / "wrong.zip", principal=2)
    refused = saved.installed.refused("restore", wrong, *saved.build.places)
    assert refused == {"code": "restored_database_differs"}
    require_nothing_changed(saved)


def test_a_dump_is_loaded_completely_or_not_at_all(saved: SimpleNamespace) -> None:
    dsn = saved.installed.dsn
    with psycopg.connect(dsn) as c:
        c.execute("CREATE SCHEMA panestria")  # So one of its statements fails.
    with BackupFile(saved.file) as opened, psycopg.connect(dsn) as c:
        server = postgres_client.Server.of(c)
        with pytest.raises(BackupRejected, match="^database_load_failed$"):
            postgres_client.load(server, c.info.dbname, opened.read(DUMP))
        loaded = c.execute("SELECT count(*) FROM pg_class WHERE relnamespace='panestria'::regnamespace").fetchone()
        assert loaded == (0,)


def test_all_of_a_backup_is_from_one_moment(
    small: Installation, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Somebody writes while the rows are counted and the dump is made."""
    file, moments = tmp_path / "panestria.zip", list[datetime]()

    def write(*_: Any) -> None:
        with psycopg.connect(small.dsn) as c:
            c.execute("INSERT INTO panestria.principal(id,display_name) VALUES (gen_random_uuid(),'later')")
            row = c.execute("SELECT clock_timestamp()").fetchone()
            assert row is not None
            moments.append(row[0])

    before(monkeypatch, backup, "count_rows", write)
    before(monkeypatch, postgres_client, "dump", write)
    summary = small.backup(file)
    monkeypatch.undo()
    # "Everything is as it was at": not later than what is missing.
    assert datetime.fromisoformat(summary["created_at"]) <= moments[0] and owners(small) == 3
    small.drop_database()
    assert small.run("restore", file).returncode == 0
    assert owners(small) == 1


def test_a_server_without_an_encoding(saved: SimpleNamespace) -> None:
    saved.installed.drop_database()
    create(saved.installed, saved.installed.dsn.rsplit("/", 1)[1], "TEMPLATE template0 ENCODING 'SQL_ASCII' LOCALE 'C'")
    with psycopg.connect(saved.installed.dsn) as c:
        c.execute("CREATE SCHEMA panestria CREATE TABLE principal(id int)")
    restore(saved)
    require_complete(saved)
    with psycopg.connect(saved.installed.dsn) as c:
        assert c.execute("SHOW server_encoding").fetchone() == ("UTF8",)


@pytest.fixture
def role(small: Installation) -> Iterator[tuple[str, str]]:
    """One that may not do everything, and the address with it."""
    name = f"drill_{uuid4().hex}"
    with psycopg.connect(small.dsn, autocommit=True) as c:
        c.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD 'placeholder'").format(sql.Identifier(name)))
    superuser = small.dsn
    try:
        yield name, f"postgresql://{name}:placeholder@{small.dsn.split('@', 1)[1]}"
    finally:
        small.dsn = superuser
        small.drop_database()
        with psycopg.connect(superuser.rsplit("/", 1)[0] + "/postgres", autocommit=True) as admin:
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(name)))


def test_the_owner_is_told_which_right_is_missing(saved: SimpleNamespace, role: tuple[str, str]) -> None:
    installed, (name, dsn) = saved.installed, role
    superuser, installed.dsn = installed.dsn, dsn
    arguments = ("restore", saved.file, *saved.build.places)
    assert installed.refused(*arguments) == {"code": "restore_database_of_another_role"}
    with psycopg.connect(superuser, autocommit=True) as c:
        c.execute(
            sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
                sql.Identifier(superuser.rsplit("/", 1)[1]), sql.Identifier(name)
            )
        )
    assert installed.refused(*arguments) == {"code": "restore_needs_create_database"}
    with psycopg.connect(superuser, autocommit=True) as c:
        c.execute(sql.SQL("ALTER ROLE {} CREATEDB").format(sql.Identifier(name)))
    assert installed.run(*arguments).returncode == 0
    installed.dsn = superuser
    require_complete(saved)


def test_no_unfinished_workflow_goes_on(r1_database: str) -> None:
    """DBOS would start each of them again."""
    with disposable_database(r1_database, dbos=True, label="workflows") as database:
        engine, client = open_client(database.dsn)
        try:
            for status in ("PENDING", "ENQUEUED", "DELAYED", "SUCCESS"):
                client.enqueue({"queue_name": QUEUE_NAME, "workflow_name": WORKFLOW_NAME, "workflow_id": status}, "x")
        finally:
            client.destroy()
            engine.dispose()
        with database.connect() as c:
            c.execute("UPDATE dbos.workflow_status SET status=workflow_uuid")
        new = SimpleNamespace(url=database.dsn, connect=database.connect)
        assert restoring._end_workflows(new) == 3  # type: ignore[arg-type]
        assert restoring._end_workflows(new) == 0  # type: ignore[arg-type]
        with database.connect() as c:
            rows = c.execute("SELECT workflow_uuid,status FROM dbos.workflow_status").fetchall()
        assert dict(rows) == {**dict.fromkeys(("PENDING", "ENQUEUED", "DELAYED"), "CANCELLED"), "SUCCESS": "SUCCESS"}


def test_the_owner_hears_which_places_are_held() -> None:
    nothing = dict.fromkeys(
        ("effects_to_reconcile", "attempts_ended", "approvals_still_valid", "background_still_queued"), 0
    )

    def told(held: int, lost: int) -> str:
        notices = restoring._notices("then", {**nothing, "places_held": held, "places_lost": lost}, {})
        return " ".join(notices[2:])

    assert told(0, 0) == ""
    assert "do not run: 1." in told(1, 0) and "for good" not in told(1, 0)
    assert "were running: 1." in told(1, 1) and "No plan can start" not in told(1, 1)
    assert "were running: 2." in told(3, 2) and "No plan can start" in told(3, 2) and "do not run: 1." in told(3, 2)


def test_a_repository_that_was_broken_already_is_reported(small: Installation, tmp_path: Path) -> None:
    build, file = Build(small), tmp_path / "panestria.zip"
    for path in build.repository.glob("objects/??/*"):
        path.unlink()
    small.backup(file, "--build-config", build.config)
    small.drop_database()
    places = ("--build-config", small.home / "new.json", "--build-root", small.home / "new")
    result = json.loads(small.run("restore", file, *places).stdout)
    new = small.home / "new" / build.repository.relative_to(build.root)
    assert any(f"Git could not confirm that {new} is complete" in notice for notice in result["notices"])


def test_research_comes_back_and_nothing_is_left_out_silently(
    brief_context: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dsn, actor, _, root, *_ = brief_context
    monkeypatch.setenv("PANESTRIA_DATABASE_URL", dsn)
    installed = new_installation(dsn, tmp_path, actor.owner_id, actor.project_id)
    without, file = tmp_path / "without.zip", tmp_path / "panestria.zip"
    stored = sorted(path.name for path in root.rglob("*") if path.is_file())
    assert stored and inspect(brief_context).question.get_secret_value() == QUESTION
    (next(path for path in root.rglob("*") if path.is_file()).parent / f".pending-{'ab' * 32}").write_text("half")

    config = tmp_path / "research.json"
    ids = {"owner_id": actor.owner_id, "project_id": actor.project_id}
    synthesis = {"schema_version": 1, **ids, "model_cache": "/models", "runtime_directory": "/runtime"}
    config.write_text(json.dumps({**synthesis, "root": str(root)}))
    config.chmod(0o600)
    summary = installed.backup(without)
    assert summary["research"] is False
    (told,) = summary["notices"]
    assert "files of research are NOT in this backup" in told and "--research-config" in told
    summary = installed.backup(file, "--research-config", config)
    assert (summary["research"], summary["notices"]) == (True, [])

    # The restore says it too, because the file may be old and the folder gone.
    installed.drop_database()
    result = json.loads(installed.run("restore", without).stdout)
    assert result["notices"][0] == told

    installed.drop_database()
    was = {"research_config": str(config), "research_root": str(root)}
    assert installed.refused("restore", file) == {"code": "restore_places_required", **was}
    moved, new = tmp_path / "moved.json", tmp_path / "elsewhere/research"
    result = json.loads(installed.run("restore", file, "--research-config", moved, "--research-root", new).stdout)
    assert not any("research" in notice and "NOT" in notice for notice in result["notices"])
    assert any("/models" in notice for notice in result["notices"])
    assert json.loads(moved.read_text())["root"] == str(new)
    assert sorted(path.name for path in new.rglob("*") if path.is_file()) == stored
    dsn, actor, request, _, *rest = brief_context
    now = {"observed_at": None}
    there = inspect((dsn, actor, request, new, *rest)).model_copy(update=now)
    assert there == inspect(brief_context).model_copy(update=now)

    # One file less: the owner hears of it now, and not when a source cannot be opened.
    victim = next(path for path in root.rglob("*") if path.is_file())
    victim.unlink()
    summary = installed.backup(tmp_path / "less.zip", "--research-config", config)
    assert any("did not have 1 files" in notice for notice in summary["notices"])


def test_every_configuration_of_research_names_the_folder(tmp_path: Path) -> None:
    ids = {"owner_id": str(uuid4()), "project_id": str(uuid4())}
    common = {"schema_version": 1, "root": str(tmp_path)}
    collection = {
        **common, **ids, "certificates": "/certificates", "certificate_sha256": "ab" * 32,
        "search": {"provider": "searxng-local", "origin": "http://127.0.0.1:8888"},
    }  # fmt: skip
    synthesis = {**common, **ids, "model_cache": "/models", "runtime_directory": "/runtime"}
    example = json.loads(CONTRACT.read_text())
    intake = {**common, "contract_template": example, "limits": {}}
    for document in (collection, synthesis, intake):
        found = backup.research_settings(json.dumps(document).encode())
        assert found is not None and found.root == tmp_path
        owner = example if document is intake else ids
        assert tuple(map(str, backup._project_of(found))) == (owner["owner_id"], owner["project_id"])
    assert backup.research_settings(b'{"root": "/"}') is None


def test_wrong_places_are_refused_before_anything_happens(saved: SimpleNamespace, tmp_path: Path) -> None:
    installed, build, file = saved.installed, saved.build, saved.file

    def refused(*places: object) -> dict[str, str]:
        answer = installed.refused("restore", file, *places)
        require_nothing_changed(saved)
        return answer

    config, root = build.places[:2], build.places[2:]
    required = {"code": "restore_places_required", "build_config": str(build.config), "build_root": str(build.root)}
    assert refused() == refused(*config) == refused(*root) == required
    research = ("--research-config", tmp_path / "r.json", "--research-root", tmp_path / "r")
    assert refused(*build.places, *research) == {"code": "backup_has_no_research"}
    link = tmp_path / "link"
    link.symlink_to(tmp_path)
    for path in ("relative", link / "build"):
        assert refused(*config, "--build-root", path) == {"code": "restore_place_not_usable", "path": str(path)}
    assert refused("--build-config", "b.json", *root) == {"code": "restore_place_not_usable", "path": "b.json"}
    used = tmp_path / "used"
    used.mkdir()
    (used / "something").touch()
    assert refused(*config, "--build-root", used) == {"code": "restore_folder_not_empty", "path": str(used)}
    assert refused(*config, "--build-root", file) == {"code": "restore_file_exists", "path": str(file)}
    assert (used / "something").exists() and file.exists()


def test_build_and_research_come_back_together(small: Installation, tmp_path: Path) -> None:
    build, file, research = Build(small), tmp_path / "panestria.zip", small.home / "research"
    source = research / "owner/project" / ("cd" * 32)
    source.parent.mkdir(parents=True, mode=0o700)
    source.write_text("a source")
    source.chmod(0o400)
    body = json.loads(small.settings.read_text())
    ids = {name: body[name] for name in ("owner_id", "project_id")}
    config = small.home / "research.json"
    paths = {"root": str(research), "model_cache": str(tmp_path), "runtime_directory": str(tmp_path)}
    config.write_text(json.dumps({"schema_version": 1, **ids, **paths}))
    config.chmod(0o600)
    small.backup(file, "--build-config", build.config, "--research-config", config)
    small.drop_database()
    was = {
        "build_config": str(build.config),
        "build_root": str(build.root),
        "research_config": str(config),
        "research_root": str(research),
    }
    assert small.refused("restore", file, *build.places) == {"code": "restore_places_required", **was}
    new, inside = small.home / "new", small.home / "new/research"
    places = ("--build-config", new / "build.json", "--build-root", new, "--research-config", new / "research.json")
    refused = small.refused("restore", file, *places, "--research-root", inside)
    assert refused == {"code": "restore_place_not_usable", "path": str(inside)}
    # Both configurations may be in the folder of one of them.
    there = small.home / "sources"
    assert small.run("restore", file, *places, "--research-root", there).returncode == 0
    assert (there / source.relative_to(research)).stat().st_mode & 0o777 == 0o400
    assert (there / "owner").stat().st_mode & 0o777 == 0o700
    assert json.loads((new / "build.json").read_text())["root"] == str(new)
    assert json.loads((new / "research.json").read_text())["root"] == str(there)
    # The same again, when only the database is lost: every file is already there.
    small.drop_database()
    assert small.run("restore", file, *places, "--research-root", there).returncode == 0
