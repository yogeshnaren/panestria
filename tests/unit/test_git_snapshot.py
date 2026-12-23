"""A snapshot holds exactly what Git stores, although one git process reads many files."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

from panestria.verification import git_snapshot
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
    entries = b""
    for name, content in files.items():
        oid = git(repository, "hash-object", "-w", "--no-filters", "--stdin", data=content).strip()
        entries += (b"100755 " if name in executable else b"100644 ") + oid + b"\t" + name.encode() + b"\0"
    git(repository, "update-index", "-z", "--index-info", data=entries)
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


def test_a_file_above_the_limit_is_refused_before_it_is_read(tmp_path: Path) -> None:
    candidate = commit(tmp_path / "protected.git", {"large.bin": b"x" * (MAX_FILE_BYTES + 1)})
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
