"""The file of a backup, without Docker or a database: damage, attacks, full disks and half-written files."""

from __future__ import annotations

import ast
import errno
import hashlib
import os
import re
import stat
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from panestria.ops import backup, backup_file, postgres_client
from panestria.ops.backup_file import BackupFile, BackupRejected, BackupWriter, Manifest, Part

ROOT = Path(__file__).resolve().parents[2]


def manifest(parts: list[Part], **changes: Any) -> Manifest:
    values = {"panestria_version": "1", "schema_revision": "0001", "created_at": "now", "installation": "/", "rows": {}}
    return Manifest(**{**values, "folders": [], "parts": parts, **changes})


def write(path: Path, contents: dict[str, bytes]) -> Path:
    writer = BackupWriter(path)
    for name, body in contents.items():
        writer.add(name, [body])
    writer.close(manifest(writer.parts))
    writer.publish()
    return path


@pytest.fixture
def small(tmp_path: Path) -> Path:
    return write(tmp_path / "backup.zip", {"database.dump": b"rows", "local/token": b"secret"})


def refusal(path: Path) -> str:
    with pytest.raises(BackupRejected) as refused, BackupFile(path) as opened:
        opened.check_parts()
    return refused.value.code


def test_a_complete_file_is_private_and_reads_back(small: Path) -> None:
    assert small.stat().st_mode & 0o777 == 0o600 and [path.name for path in small.parent.iterdir()] == ["backup.zip"]
    with BackupFile(small) as opened:
        opened.check_parts()
        assert opened.content("local/token") == b"secret"
    with pytest.raises(BackupRejected, match="^backup_file_exists$"):
        BackupWriter(small)


def test_every_single_changed_byte_and_every_shorter_file_is_refused(small: Path, tmp_path: Path) -> None:
    body, damaged = small.read_bytes(), tmp_path / "damaged"
    for place in range(len(body)):
        damaged.write_bytes(body[:place] + bytes([body[place] ^ 0x20]) + body[place + 1 :])
        assert refusal(damaged) == "backup_damaged", place
        damaged.write_bytes(body[:place])
        assert refusal(damaged) == "backup_damaged", place
    damaged.write_bytes(body + b"more")
    assert refusal(damaged) == "backup_damaged"


def forged(path: Path, change: Callable[[zipfile.ZipFile, dict[str, bytes]], None], **options: Any) -> Path:
    """An archive with a correct seal, as somebody makes it who knows the format."""
    contents = {"database.dump": b"rows"}
    with zipfile.ZipFile(path, "w", **options) as archive:
        change(archive, contents)
        parts = [
            Part(name=name, size=len(body), sha256=hashlib.sha256(body).hexdigest(), mode=0o600)
            for name, body in contents.items()
        ]
        for name, body in contents.items():
            if name not in archive.namelist():
                entry(archive, name, body)
        entry(archive, "manifest.json", manifest(parts).model_dump_json().encode())
        archive.comment = b"sha256:" + b"0" * 64
    body = path.read_bytes()[:-64]
    path.write_bytes(body + hashlib.sha256(body).hexdigest().encode())
    return path


def entry(archive: zipfile.ZipFile, name: str, body: bytes, kind: int = stat.S_IFREG) -> None:
    info = zipfile.ZipInfo(name)
    info.external_attr = (kind | 0o600) << 16
    archive.writestr(info, body)


def test_the_forger_can_make_a_good_file(tmp_path: Path) -> None:
    with BackupFile(forged(tmp_path / "file", lambda archive, contents: None)) as opened:
        opened.check_parts()


@pytest.mark.parametrize(
    "name",
    [
        "/etc/passwd",
        "../outside",
        "build/root/../../outside",
        "build//root",
        "./local/token",
        "elsewhere/file",
        "local/",
    ],
)
def test_a_name_that_leads_outside_is_refused(tmp_path: Path, name: str) -> None:
    path = forged(tmp_path / "file", lambda archive, contents: contents.update({name: b"x"}))
    assert refusal(path) in {"backup_unsafe_name", "backup_unsafe_entry"}


@pytest.mark.parametrize("kind", [stat.S_IFLNK, stat.S_IFCHR, stat.S_IFBLK, stat.S_IFIFO, stat.S_IFSOCK, stat.S_IFDIR])
def test_a_link_or_a_device_is_refused(tmp_path: Path, kind: int) -> None:
    def add(archive: zipfile.ZipFile, contents: dict[str, bytes]) -> None:
        contents["local/token"] = b"/etc/passwd"
        entry(archive, "local/token", b"/etc/passwd", kind)

    assert refusal(forged(tmp_path / "file", add)) == "backup_unsafe_entry"


def test_an_archive_that_would_grow_is_refused(tmp_path: Path) -> None:
    def packed(archive: zipfile.ZipFile, contents: dict[str, bytes]) -> None:
        contents["build/root/zeros"] = bytes(50_000_000)
        info = zipfile.ZipInfo("build/root/zeros")
        info.external_attr, info.compress_type = (stat.S_IFREG | 0o600) << 16, zipfile.ZIP_DEFLATED
        archive.writestr(info, contents["build/root/zeros"])

    assert refusal(forged(tmp_path / "packed", packed)) == "backup_too_large"

    def shared(archive: zipfile.ZipFile, contents: dict[str, bytes]) -> None:
        """Many names for the same bytes."""
        entry(archive, "build/root/0", bytes(100_000))
        first = archive.getinfo("build/root/0")
        for number in range(1, 50):
            info = zipfile.ZipInfo(f"build/root/{number}")
            for field in ("external_attr", "header_offset", "CRC", "compress_size", "file_size"):
                setattr(info, field, getattr(first, field))
            archive.filelist.append(info)
            archive.NameToInfo[info.filename] = info
        contents.update({f"build/root/{number}": bytes(100_000) for number in range(50)})

    assert refusal(forged(tmp_path / "shared", shared)) == "backup_too_large"


def test_parts_and_manifest_have_to_agree(tmp_path: Path) -> None:
    def more(archive: zipfile.ZipFile, contents: dict[str, bytes]) -> None:
        entry(archive, "local/more", b"x")

    def other(archive: zipfile.ZipFile, contents: dict[str, bytes]) -> None:
        contents["local/token"] = b"promised"
        entry(archive, "local/token", b"another!")

    assert refusal(forged(tmp_path / "more", more)) == "backup_damaged"
    assert refusal(forged(tmp_path / "other", other)) == "backup_damaged"
    without_dump = forged(tmp_path / "none", lambda archive, contents: contents.clear())
    assert refusal(without_dump) == "backup_damaged"


@pytest.mark.parametrize("what", ["folder", "missing", "pipe", "text"])
def test_something_else_is_not_a_backup(tmp_path: Path, what: str) -> None:
    path = tmp_path / what
    if what == "folder":
        path.mkdir()
    elif what == "pipe":
        os.mkfifo(path)
    elif what == "text":
        path.write_text("not a backup" * 100)
    assert refusal(path) == ("backup_damaged" if what == "text" else "backup_file_unavailable")


def test_a_disk_without_permissions_gets_no_backup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A USB stick shows every file with the same mode, and everybody can read it."""
    real = os.open

    def without(path: Any, flags: int, mode: int = 0o777) -> int:
        descriptor = real(path, flags, mode)
        if flags & os.O_CREAT:
            os.fchmod(descriptor, 0o755)
        return descriptor

    monkeypatch.setattr(backup_file.os, "open", without)
    with pytest.raises(BackupRejected, match="^backup_folder_not_private$"):
        BackupWriter(tmp_path / "backup.zip")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("number,code", [(errno.ENOSPC, "backup_disk_full"), (errno.EIO, "backup_write_failed")])
@pytest.mark.parametrize("after", [0, 1000, 200_000, 299_999, 300_500])
def test_a_disk_that_takes_no_more_leaves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, number: int, code: str, after: int
) -> None:
    """At the start, inside a part, and at the end, where the list of the parts is written."""
    real = os.fdopen

    class Full:
        def __init__(self, stream: Any) -> None:
            self.stream = stream

        def write(self, body: bytes) -> int:
            if self.stream.tell() + len(body) > after:
                raise OSError(number, os.strerror(number))
            return int(self.stream.write(body))

        def __getattr__(self, name: str) -> Any:
            return getattr(self.stream, name)

    def limited(descriptor: int, mode: str) -> Any:
        return Full(real(descriptor, mode)) if mode == "w+b" else real(descriptor, mode)

    monkeypatch.setattr(backup_file.os, "fdopen", limited)
    writer = BackupWriter(tmp_path / "backup.zip")
    with pytest.raises(BackupRejected, match=f"^{code}$"):
        try:
            writer.add("database.dump", [bytes(100_000)] * 3)
            writer.close(manifest(writer.parts))
        finally:
            writer.discard()
    assert list(tmp_path.iterdir()) == []


def test_only_a_file_that_nobody_writes_any_more_is_taken_away(tmp_path: Path) -> None:
    dead = tmp_path / ".panestria-backup-0123456789abcdef"
    dead.write_bytes(b"left by a killed backup")
    link = tmp_path / ".panestria-backup-link"
    link.symlink_to(tmp_path / "somewhere")
    running = BackupWriter(tmp_path / "one.zip")
    second = BackupWriter(tmp_path / "two.zip")
    assert not dead.exists() and running.path.exists() and second.path.exists() and link.is_symlink()
    running.discard()
    second.discard()


def test_a_name_that_was_taken_meanwhile_is_not_replaced(tmp_path: Path) -> None:
    writer = BackupWriter(tmp_path / "backup.zip")
    writer.add("database.dump", [b"rows"])
    writer.close(manifest(writer.parts))
    (tmp_path / "backup.zip").write_text("somebody was faster")
    with pytest.raises(BackupRejected, match="^backup_file_exists$"):
        writer.publish()
    assert (tmp_path / "backup.zip").read_text() == "somebody was faster"
    writer.discard()


def copied(root: Path) -> tuple[list[str], list[str]]:
    """What a Build folder adds to a backup: the files in their order, and the folders."""
    names: list[str] = []
    folders: list[str] = []

    class Writer:
        def folder(self, name: str, mode: int) -> None:
            folders.append(name)

        def add(self, name: str, chunks: Iterator[bytes], mode: int) -> None:
            for _ in chunks:
                pass
            names.append(name.removeprefix("build/root/"))

    backup._add_folder(Writer(), "build/root", root)  # type: ignore[arg-type]
    return names, folders


def test_what_git_moves_is_copied_before_the_place_it_moves_to(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository = tmp_path / "protected/one/two/destination.git"
    files = ["objects/pack/pack-1.pack", "objects/ab/cdef", "packed-refs", "refs/heads/main", "HEAD", "refs/x.lock"]
    for name in files:
        (repository / name).parent.mkdir(parents=True, exist_ok=True)
        (repository / name).write_text(name)
    for name in ("workspaces/one/copy", "bases/two/copy", "plan-attempts/x", "reports/workspaces", "operation.lock"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(name)
    (tmp_path / "reports/.build-half").write_text("half")
    (tmp_path / "reports/.pending-half").write_text("half")
    names, folders = copied(tmp_path)
    inside = [Path(name).relative_to(repository.relative_to(tmp_path)).as_posix() for name in names if ".git" in name]
    assert inside[-3:] == ["packed-refs", "objects/ab/cdef", "objects/pack/pack-1.pack"]
    assert sorted(inside[:-3]) == ["HEAD", "refs/heads/main"]
    assert [name for name in names if ".git" not in name] == ["reports/workspaces"]
    assert "build/root/reports" in folders and not any("bases" in name for name in folders)

    # An object that Git moves while the files are read is found in its pack. A pack that goes away is not.
    real = os.open

    def moving(path: Any, *arguments: Any, **options: Any) -> int:
        if str(path).endswith("objects/ab/cdef"):
            Path(path).unlink(missing_ok=True)
            (repository / "objects/pack/pack-2.pack").write_text("with cdef")
        return real(path, *arguments, **options)

    monkeypatch.setattr(backup.os, "open", moving)
    names, _ = copied(tmp_path)
    assert names[-1].endswith("pack-2.pack") and not any(name.endswith("cdef") for name in names)

    def removed(path: Any, *arguments: Any, **options: Any) -> int:
        if str(path).endswith("pack-1.pack"):
            Path(path).unlink(missing_ok=True)
        return real(path, *arguments, **options)

    monkeypatch.setattr(backup.os, "open", removed)
    with pytest.raises(BackupRejected, match="^build_repository_changed$"):
        copied(tmp_path)


@pytest.mark.parametrize("what", ["link", "folder link", "pipe", "unreadable", "name"])
def test_a_build_folder_with_something_strange_is_refused(tmp_path: Path, what: str) -> None:
    """Silently leaving it out would make a backup that is not complete."""
    strange = tmp_path / "reports" / "strange"
    strange.parent.mkdir()
    if what == "link":
        strange.symlink_to("/etc/passwd")
    elif what == "folder link":
        strange.symlink_to("/etc")
    elif what == "pipe":
        os.mkfifo(strange)
    elif what == "unreadable":
        strange.mkdir(mode=0)
    else:
        (strange.parent / os.fsdecode(b"\xff")).touch()
    code = "folder_file_unreadable" if what == "unreadable" else "folder_has_unexpected_file"
    with pytest.raises(BackupRejected, match=f"^{code}$") as refused:
        copied(tmp_path)
    assert str(strange.parent) in refused.value.details["path"]  # The owner has to find it.
    if what == "unreadable":
        strange.chmod(0o700)  # Or pytest cannot delete it.


def test_the_guide_explains_every_code() -> None:
    codes = set[str]()
    modules = ("ops/backup.py", "ops/backup_file.py", "ops/postgres_client.py", "ops/restore.py", "cli/backup.py")
    for path in (ROOT / "src/panestria" / module for module in modules):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call):
                raised = getattr(node.func, "id", "") == "BackupRejected"
                given = [*node.args[:raised], *(word.value for word in node.keywords if word.arg == "refused")]
                codes |= {str(c.value) for value in given for c in ast.walk(value) if isinstance(c, ast.Constant)}
            elif isinstance(node, ast.Constant) and str(node.value).endswith("_of_another_installation"):
                codes.add(str(node.value))
    assert {"backup_disk_full", "database_load_failed", "research_of_another_installation"} <= codes
    guide = (ROOT / "docs/user/BACKUP-AND-RESTORE.md").read_text()
    assert [code for code in sorted(codes) if f"`{code}`" not in guide] == []


def test_the_client_is_the_database_of_compose() -> None:
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text())
    assert compose["services"]["postgres"]["image"] == postgres_client.POSTGRES_IMAGE
    assert re.fullmatch(r"postgres@sha256:[0-9a-f]{64}", postgres_client.POSTGRES_IMAGE)


@pytest.mark.parametrize("missing", ["docker", "image"])
def test_it_never_pulls_an_image(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    calls = tmp_path / "calls"
    docker = tmp_path / "docker"
    docker.write_text(f'#!/bin/sh\necho "$@" >> {calls}\n[ "$1" != {"version" if missing == "docker" else "image"} ]\n')
    docker.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + ":/usr/bin:/bin")
    code = "docker_unavailable" if missing == "docker" else "postgres_image_missing"
    with pytest.raises(BackupRejected, match=f"^{code}$"):
        postgres_client.require_image()
    assert "pull" not in calls.read_text() and "run" not in calls.read_text()
