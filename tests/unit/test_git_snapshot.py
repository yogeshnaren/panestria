"""Snapshots and captures hold exactly the same as with one git process per file and folder."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import subprocess
import tempfile
import zlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from panestria.verification import candidate as capture
from panestria.verification import git_snapshot
from panestria.verification.candidate import capture_candidate
from panestria.verification.git_snapshot import MAX_FILE_BYTES, SnapshotRejected, materialize, verify_snapshot

ENVIRONMENT = {
    "PATH": os.environ["PATH"],
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    **{f"GIT_{who}_NAME": "Synthetic" for who in ("AUTHOR", "COMMITTER")},
    **{f"GIT_{who}_EMAIL": "synthetic@panestria.invalid" for who in ("AUTHOR", "COMMITTER")},
}
# Contents that a wrong reader of Git's combined reply would split or join.
FILES = {
    "empty.txt": b"",
    "newline.txt": b"\n",
    "no newline at the end.txt": b"text",
    "looks like a header.txt": b"0123456789012345678901234567890123456789 blob 3\nabc\n",
    "looks missing.txt": b"0123456789012345678901234567890123456789 missing\n",
    "binary.bin": bytes(range(256)) * 300,
    "same content.bin": bytes(range(256)) * 300,
    "Ünïcode/Straße.txt": "Zürich\r\n".encode(),
    "-starts-with-a-dash/--option": b"dash",
    'quote"d/tab-free $(name) *.txt': b"quoted",
    "a/b/c/d/e/deep.txt": b"deep",
    "a.txt": b"sorts before the folder a/",
    "a0.txt": b"sorts after it",
}


def git(repository: Path, *args: str, data: bytes | None = None) -> bytes:
    command = ["git", f"--git-dir={repository}", *args]
    return subprocess.run(command, input=data, check=True, capture_output=True, env=ENVIRONMENT).stdout


def commit(repository: Path, files: dict[str, bytes], executable: tuple[str, ...] = ()) -> str:
    """Store ``files`` without a checkout, so that no name or filter of the machine changes them."""
    if not repository.exists():
        subprocess.run(["git", "init", "--quiet", "--bare", str(repository)], check=True, env=ENVIRONMENT)
    git(repository, "read-tree", "--empty")
    store = ("hash-object", "-w", "--no-filters", "--stdin")
    names = {content: git(repository, *store, data=content).decode().strip() for content in set(files.values())}
    entries = "".join(
        f"{'100755' if name in executable else '100644'} {names[content]}\t{name}\0" for name, content in files.items()
    )
    git(repository, "update-index", "-z", "--index-info", data=entries.encode())
    tree = git(repository, "write-tree").decode().strip()
    return git(repository, "commit-tree", tree, "-m", "synthetic").decode().strip()


def test_a_snapshot_equals_one_git_call_per_file(tmp_path: Path) -> None:
    repository = tmp_path / "protected.git"
    candidate = commit(repository, FILES, executable=("a.txt", "a/b/c/d/e/deep.txt"))
    snapshot = materialize(repository, candidate, candidate, tmp_path / "snapshot")

    # The way it was done before: one `git cat-file blob` for each file, in the order of their names.
    manifest, files = [], []
    listing = git(repository, "ls-tree", "-r", "-l", "-z", candidate).decode().split("\0")[:-1]
    for header, name in sorted((entry.split("\t", 1) for entry in listing), key=lambda entry: entry[1]):
        mode, _, oid, size = header.split()
        content = git(repository, "cat-file", "blob", oid)
        digest = hashlib.sha256(content).hexdigest()
        assert (snapshot.directory / name).read_bytes() == content == FILES[name], name
        assert (snapshot.directory / name).stat().st_mode & 0o777 == 0o444
        manifest.append({"path": name, "sha256": digest, "size": int(size), "git_mode": mode})
        files.append((name, digest, int(size), mode))
    assert snapshot.files == tuple(files) and len(files) == len(FILES)
    encoded = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    assert snapshot.manifest_sha256 == hashlib.sha256(encoded).hexdigest()
    assert snapshot.tree == git(repository, "rev-parse", candidate + "^{tree}").decode().strip()
    verify_snapshot(snapshot)


def test_an_empty_commit_gives_an_empty_snapshot(tmp_path: Path) -> None:
    repository = tmp_path / "protected.git"
    candidate = commit(repository, {})
    snapshot = materialize(repository, candidate, candidate, tmp_path / "snapshot")
    assert snapshot.files == () and list(snapshot.directory.iterdir()) == []


def test_large_files_are_read_in_several_parts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    replies = []
    real = git_snapshot.protected_git

    def watched(repository: Path, args: tuple[str, ...], **options: object) -> bytes:
        reply = real(repository, args, **options)  # type: ignore[arg-type]
        if args == ("cat-file", "--batch"):
            replies.append(len(reply))
        return reply

    monkeypatch.setattr(git_snapshot, "protected_git", watched)
    files = {f"{number}.bin": bytes([number]) * (3 * 1024 * 1024) for number in range(5)}
    files["9-largest.bin"] = b"x" * MAX_FILE_BYTES
    candidate = commit(tmp_path / "protected.git", files)
    snapshot = materialize(tmp_path / "protected.git", candidate, candidate, tmp_path / "snapshot")
    assert {name: (snapshot.directory / name).read_bytes() for name in files} == files
    assert len(replies) == 4 and max(replies) < MAX_FILE_BYTES + 1024


@pytest.mark.parametrize(
    "files",
    (
        {"large.bin": b"x" * (MAX_FILE_BYTES + 1)},
        {f"{number}.bin": b"x" * (7 * 1024 * 1024) for number in range(5)},
        {f"{number}.txt": b"x" for number in range(2001)},
    ),
    ids=("one large file", "35 MiB together", "2001 files"),
)
def test_too_much_content_is_refused_before_it_is_read(tmp_path: Path, files: dict[str, bytes]) -> None:
    candidate = commit(tmp_path / "protected.git", files)
    with pytest.raises(SnapshotRejected, match="snapshot_size_limit"):
        materialize(tmp_path / "protected.git", candidate, candidate, tmp_path / "snapshot")
    assert not (tmp_path / "snapshot").exists()


@pytest.mark.parametrize("name", (".env", "a/.ssh/key", "back\\slash", "line\nfeed", ".claude/settings.json"))
def test_an_unsafe_path_is_refused_before_any_file_is_read(tmp_path: Path, name: str) -> None:
    candidate = commit(tmp_path / "protected.git", {"answer.txt": b"fine", name: b"not fine"})
    with pytest.raises(SnapshotRejected, match="unsafe_candidate_path"):
        materialize(tmp_path / "protected.git", candidate, candidate, tmp_path / "snapshot")
    assert not (tmp_path / "snapshot").exists()


def loose(repository: Path, content: bytes) -> Path:
    oid = git(repository, "hash-object", "--stdin", data=content).decode().strip()
    return repository / "objects" / oid[:2] / oid[2:]


def test_a_missing_object_is_refused(tmp_path: Path) -> None:
    repository = tmp_path / "protected.git"
    candidate = commit(repository, {"a.txt": b"first", "b.txt": b"second"})
    loose(repository, b"second").unlink()
    with pytest.raises(SnapshotRejected, match="unsupported_git_entry"):
        materialize(repository, candidate, candidate, tmp_path / "snapshot")


def test_a_folder_that_is_listed_as_a_file_is_refused(tmp_path: Path) -> None:
    repository = tmp_path / "protected.git"
    folder = git(repository, "rev-parse", commit(repository, {"a.txt": b"a"}) + "^{tree}").decode().strip()
    git(repository, "read-tree", "--empty")
    git(repository, "update-index", "-z", "--index-info", data=f"100644 {folder}\tfile.txt\0".encode())
    candidate = git(repository, "commit-tree", git(repository, "write-tree").decode().strip(), "-m", "synthetic")
    commits = (candidate.decode().strip(),) * 2
    with pytest.raises(SnapshotRejected, match="blob_size_mismatch"):
        materialize(repository, *commits, tmp_path / "snapshot")


def damage(path: Path, stored: bytes) -> None:
    path.chmod(0o600)
    path.write_bytes(zlib.compress(stored))


@pytest.mark.parametrize("stored", (b"blob 6\0second and more", b"blob 6\0secon"), ids=("longer", "shorter"))
def test_a_last_object_of_another_length_than_it_says_is_refused(tmp_path: Path, stored: bytes) -> None:
    repository = tmp_path / "protected.git"
    candidate = commit(repository, {"a.txt": b"first", "b.txt": b"second"})
    damage(loose(repository, b"second"), stored)
    with pytest.raises(SnapshotRejected, match="blob_size_mismatch|protected_git_failed"):
        materialize(repository, candidate, candidate, tmp_path / "snapshot")


def test_content_that_does_not_belong_to_its_name_is_refused(tmp_path: Path) -> None:
    repository = tmp_path / "protected.git"
    candidate = commit(repository, {"a.txt": b"first", "b.txt": b"second"})
    damage(loose(repository, b"second"), b"blob 6\0SECOND")
    with pytest.raises(SnapshotRejected, match="protected_git_failed"):
        materialize(repository, candidate, candidate, tmp_path / "snapshot")


@pytest.mark.parametrize(
    ("change", "code"),
    (
        ("removed", "protected_git_failed"),
        ("shorter", "blob_size_mismatch"),
        ("longer", "blob_size_mismatch"),
        ("much longer", "git_output_limit"),
    ),
)
def test_an_object_that_changes_after_the_listing_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, code: str
) -> None:
    repository = tmp_path / "protected.git"
    candidate = commit(repository, {"a.txt": b"first", "b.txt": b"second", "c.txt": b"third"})
    target = loose(repository, b"second")
    other = {"shorter": b"sec", "longer": b"second and more", "much longer": b"x" * 5000}
    replacement = commit(repository, {"other": other[change]}) if change in other else None
    real = git_snapshot.protected_git

    def changed(repository: Path, args: tuple[str, ...], **options: object) -> bytes:
        if args[0] == "cat-file":
            target.unlink()
            if replacement is not None:
                target.write_bytes(loose(repository, other[change]).read_bytes())
        return real(repository, args, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(git_snapshot, "protected_git", changed)
    with pytest.raises(SnapshotRejected, match=code):
        materialize(repository, candidate, candidate, tmp_path / "snapshot")


def fill(workspace: Path, files: dict[str, bytes], executable: tuple[str, ...] = ()) -> Path:
    workspace.mkdir()
    for name, content in files.items():
        path = workspace / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        path.chmod(0o755 if name in executable else 0o644)
    return workspace.resolve()


def tree_of(repository: Path, workspace: Path) -> str:
    """The way it was done before: one `git hash-object` per file and one `git mktree` per folder."""
    entries = b""
    for path in sorted(workspace.iterdir()):
        if path.is_dir():
            if not any(child.is_file() for child in path.rglob("*")):
                continue  # Git does not store empty folders.
            entry = f"040000 tree {tree_of(repository, path)}"
        else:
            oid = git(repository, "hash-object", "-w", "--no-filters", "--stdin", data=path.read_bytes())
            entry = f"{'100755' if os.access(path, os.X_OK) else '100644'} blob {oid.decode().strip()}"
        entries += f"{entry}\t{path.name}".encode() + b"\0"
    return git(repository, "mktree", "-z", data=entries).decode().strip()


MANY_FOLDERS = {f"pkg{i % 9}/own{i}/{'deeper/' * (i % 4)}file{i}.txt": b"%d" % (i % 50) for i in range(400)}


@pytest.mark.parametrize("files", (FILES, MANY_FOLDERS, {}), ids=("unusual files", "400 folders", "no files"))
def test_a_capture_equals_one_git_call_per_file_and_folder(tmp_path: Path, files: dict[str, bytes]) -> None:
    executable = tuple(files)[::5]
    # The old way gets a repository of its own, so that it cannot store an object that the capture has to store.
    protected, reference = tmp_path.resolve() / "protected.git", tmp_path.resolve() / "reference.git"
    base = commit(protected, {"only in the base.txt": b"base"})
    commit(reference, {})
    workspace = fill(tmp_path / "workspace", files, executable)
    (workspace / "empty folder/another").mkdir(parents=True)

    candidate = capture_candidate(protected, base, workspace)

    assert git(protected, "rev-parse", candidate + "^{tree}").decode().strip() == tree_of(reference, workspace)
    assert git(protected, "rev-parse", candidate + "^").decode().strip() == base
    # `git fsck` reads every object that the commit needs and compares it with its name.
    git(protected, "fsck", "--full", "--strict", "--no-dangling", candidate)
    snapshot = materialize(protected, base, candidate, tmp_path / "snapshot")
    assert {name: (snapshot.directory / name).read_bytes() for name, _, _, _ in snapshot.files} == files
    assert {name for name, _, _, mode in snapshot.files if mode == "100755"} == set(executable)


def test_a_capture_stores_only_what_changed(tmp_path: Path) -> None:
    repository = tmp_path.resolve() / "protected.git"
    base = commit(repository, MANY_FOLDERS)
    workspace = fill(tmp_path / "workspace", MANY_FOLDERS)
    before = {path for path in (repository / "objects").rglob("*") if path.is_file()}
    changed = next(iter(MANY_FOLDERS))
    (workspace / changed).write_bytes(b"changed")
    capture_candidate(repository, base, workspace)
    new = {path for path in (repository / "objects").rglob("*") if path.is_file()} - before
    # The file, each of its folders, the root and the commit.
    assert len(new) == 1 + changed.count("/") + 1 + 1


@pytest.mark.parametrize(
    ("command", "code"), (("hash-object", "invalid_candidate_object"), ("mktree", "invalid_candidate_tree"))
)
def test_a_capture_refuses_a_reply_with_a_name_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, code: str
) -> None:
    base = commit(tmp_path / "protected.git", {"a.txt": b"a"})
    workspace = fill(tmp_path / "workspace", {"a/b.txt": b"b", "c/d.txt": b"d"})
    real = git_snapshot.protected_git

    def shortened(repository: Path, args: tuple[str, ...], **options: object) -> bytes:
        reply = real(repository, args, **options)  # type: ignore[arg-type]
        return reply[41:] if args[0] == command else reply

    monkeypatch.setattr(capture, "protected_git", shortened)
    with pytest.raises(SnapshotRejected, match=code):
        capture_candidate(tmp_path.resolve() / "protected.git", base, workspace)


def test_a_capture_without_room_for_copies_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = commit(tmp_path / "protected.git", {"a.txt": b"a"})
    workspace = fill(tmp_path / "workspace", {"a.txt": b"b"})

    def full(**_: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(capture.tempfile, "TemporaryDirectory", full)
    with pytest.raises(SnapshotRejected, match="candidate_capture_unavailable"):
        capture_candidate(tmp_path.resolve() / "protected.git", base, workspace)


def before_storing(monkeypatch: pytest.MonkeyPatch, action: Callable[[Path], None]) -> None:
    """Run ``action`` on the folder of private copies just before Git reads them."""
    real = capture.protected_git

    def watched(repository: Path, args: tuple[str, ...], **options: Any) -> bytes:
        if args[0] == "hash-object":
            action(Path(os.fsdecode(options["input_data"]).split("\n", 1)[0]).parent)
        return real(repository, args, **options)

    monkeypatch.setattr(capture, "protected_git", watched)


def test_a_capture_runs_no_filter_of_the_repository(tmp_path: Path) -> None:
    repository, ran = tmp_path / "protected.git", tmp_path / "filter-ran"
    base = commit(repository, {})
    git(repository, "config", "filter.synthetic.clean", f"touch '{ran}'; tr a-z A-Z")
    (repository / "info").mkdir(exist_ok=True)
    (repository / "info" / "attributes").write_text("* text eol=crlf filter=synthetic\n")
    content = b"stays as it is\r\n"
    # The filter does apply when nobody forbids it. Otherwise this test would prove nothing.
    filtered = git(repository, "hash-object", "--path=a.txt", "--stdin", data=content)
    assert ran.exists() and filtered != git(repository, "hash-object", "--no-filters", "--stdin", data=content)
    ran.unlink()

    candidate = capture_candidate(repository, base, fill(tmp_path / "work", {"a.txt": content}))
    assert git(repository, "cat-file", "blob", f"{candidate}:a.txt") == content
    assert not ran.exists()


def test_a_worker_file_that_changes_after_it_was_read_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = tmp_path / "protected.git"
    base = commit(repository, {})
    workspace = fill(tmp_path / "work", {"a.txt": b"as it was read"})
    seen = []

    def change(copies: Path) -> None:
        seen.append((copies, copies.stat().st_mode & 0o777))
        (workspace / "a.txt").write_bytes(b"changed afterwards")

    before_storing(monkeypatch, change)
    candidate = capture_candidate(repository, base, workspace)
    assert git(repository, "cat-file", "blob", f"{candidate}:a.txt") == b"as it was read"
    ((copies, mode),) = seen
    assert mode == 0o700  # No other user can read or change the copies,
    assert not copies.exists()  # and none stay behind.


def test_a_capture_works_with_any_name_of_the_temporary_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository = tmp_path / "protected.git"
    base = commit(repository, {})
    folder = Path(os.fsdecode(os.fsencode(tmp_path) + b'/not utf-8 \xff and "quoted"'))
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    candidate = capture_candidate(repository, base, fill(tmp_path / "work", FILES))
    assert {name: git(repository, "cat-file", "blob", f"{candidate}:{name}") for name in FILES} == FILES
    assert list(folder.iterdir()) == []
