"""Bring the pinned model into the folder of the installation: from Ollama on this computer, or from its registry.

The registry needs two kinds of requests: the manifest of a name, and then every file by its SHA-256. The manifest of
the pinned model never changes, so it is a part of this module, and only the files are fetched. That is less than it
takes to run a second Ollama for ``ollama pull``. It is also safer: a name in the registry can later mean another model,
but a hash cannot.

A file gets its final name only after its size and its hash were right. Until then it is ``…-partial``, and an
interrupted download goes on there.
"""

from __future__ import annotations

import hashlib
import json
import os
import ssl
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO
from urllib.parse import urlsplit

import httpx2 as httpx

from panestria.fsutil import make_private_folders, move_away, sync_folder, write_private
from panestria.inference.file_hashes import FileHashes
from panestria.inference.runtime import MODEL, MODEL_MANIFEST
from panestria.ops.folder import AGAIN, Folder, SetupStopped
from panestria.resources.primary import state_directory

REGISTRY = "https://registry.ollama.ai"
# Its SHA-256 is MODEL_DIGEST.
MANIFEST = (
    b'{"schemaVersion":2,"mediaType":"application/vnd.docker.distribution.manifest.v2+json","config":{"mediaType":'
    b'"application/vnd.docker.container.image.v1+json","digest":"sha256:'
    b'377ac4d7aeefd5b870c9fccff9a6d4df36901d99fe3277c2f755bc401601ba1c","size":487},"layers":[{"mediaType":'
    b'"application/vnd.ollama.image.model","digest":"sha256:'
    b'183715c435899236895da3869489cc30ac241476b4971a20285b1a462818a5b4","size":986048512},{"mediaType":'
    b'"application/vnd.ollama.image.system","digest":"sha256:'
    b'66b9ea09bd5b7099cbb4fc820f31b575c0366fa439b08245566692c6784e281e","size":68},{"mediaType":'
    b'"application/vnd.ollama.image.template","digest":"sha256:'
    b'eb4402837c7829a690fa845de4d7f3fd842c2adee476d5341da8a46ea9255175","size":1482},{"mediaType":'
    b'"application/vnd.ollama.image.license","digest":"sha256:'
    b'832dd9e00a68dd83b3c3fb9f5588dad7dcf337a0db50f7d9483f310cd292e92e","size":11343}]}'
)
# The registry sends every download on to another host. The hash protects the content, and HTTPS what is asked for.
_SCHEMES, _REDIRECTS = ("https",), 5
_CHUNK = 1024 * 1024
_TIMEOUT = httpx.Timeout(30.0, connect=15.0)
# Seconds before the next try. After some progress they start again.
_WAITS = (1.0, 3.0, 10.0, 30.0)

_CERTIFICATE = (
    "The registry of Ollama, or a proxy on the way to it, shows a certificate that this computer does not accept",
    "Look with `timedatectl` whether the clock is right. If your company has a proxy, name the file with its"
    " certificate: `export SSL_CERT_FILE=/the/file.pem`.",
)

Progress = Callable[[int], None]  # How many more bytes are here.


@dataclass(frozen=True)
class Part:
    """A file of the model that the installation does not have yet."""

    sha256: str
    size: int
    source: Path | None  # The same file in a folder of Ollama. None: it has to be downloaded.


def _damaged(found: str) -> SetupStopped:
    return SetupStopped("model_download_failed", found, f"{AGAIN} Or run `ollama pull {MODEL}` and then this command.")


def blob(models: Path, sha256: str) -> Path:
    return models / "blobs" / f"sha256-{sha256}"


def _ollama_folders() -> list[Path]:
    """Where Ollama keeps its models: as told, as a program of this user, and as a service of the computer."""
    told = os.environ.get("OLLAMA_MODELS")
    usual = [Path.home() / ".ollama/models", Path("/usr/share/ollama/.ollama/models")]
    return [Path(told), *usual] if told else usual


def missing_parts(models: Path) -> list[Part]:
    """What is not complete in ``models``, and where to get it. This only reads."""
    hashes = FileHashes(state_directory())

    def is_right(path: Path, sha256: str, size: int) -> bool:
        try:
            return path.is_file() and path.stat().st_size == size and hashes.of(path) == sha256
        except OSError:
            return False

    document, missing = json.loads(MANIFEST), []
    for part in [document["config"], *document["layers"]]:
        sha256, size = part["digest"].removeprefix("sha256:"), part["size"]
        if not is_right(blob(models, sha256), sha256, size):
            found = (blob(folder, sha256) for folder in _ollama_folders() if folder != models)
            source = next((path for path in found if is_right(path, sha256, size)), None)
            missing.append(Part(sha256, size, source))
    return missing


def require_own_folder(models: Path) -> None:
    """Ask accepts only a real folder with nothing else in it, because its container can read all of it."""
    advice = f"Move it away with `{move_away(models)}`, then run the same command again."
    if models.is_symlink() or (models.exists() and not models.is_dir()):
        raise SetupStopped("model_folder_invalid", f"{models} is not a folder, but a link or a file", advice)
    if models.is_dir() and not {entry.name for entry in models.iterdir()} <= {"blobs", "manifests"}:
        raise SetupStopped("model_folder_invalid", f"There is more than the model in {models}", advice)
    if any(node.is_symlink() for node in models.rglob("*")):
        raise SetupStopped("model_folder_invalid", f"There are links in {models}", advice)


def missing_bytes(models: Path, parts: list[Part]) -> int:
    """What still has to be written. A piece of an interrupted download is on the disk already."""
    pieces = [(part.size, _partial(models, part)) for part in parts]
    return sum(max(0, size - (piece.stat().st_size if piece.is_file() else 0)) for size, piece in pieces)


def has_manifest(models: Path) -> bool:
    try:
        return (models / MODEL_MANIFEST).read_bytes() == MANIFEST
    except OSError:
        return False


def complete(folder: Folder, models: Path, parts: list[Part], progress: Progress) -> None:
    """Copy or download ``parts``, and write the manifest last."""
    manifest = models / MODEL_MANIFEST
    folders = [parent for parent in manifest.parents if parent.is_relative_to(models)]
    names = [name for part in parts for name in (blob(models, part.sha256), _partial(models, part))]
    for path in (*names, manifest):
        if os.path.lexists(path) and not folder.has_made(path) and not (path == manifest and has_manifest(models)):
            advice = f"Move it away with `{move_away(path, folder.path)}`, then run the same command again."
            found = f"{path} is damaged, and setup has not made it"
            raise SetupStopped("model_file_damaged", found, advice)
    folder.will_make(*reversed(folders), models / "blobs", *names, manifest)
    try:
        make_private_folders(models / "blobs")
        for part in parts:
            _bring(models, part, progress)
        if not has_manifest(models):
            make_private_folders(manifest.parent)
            write_private(manifest, MANIFEST)
    except OSError as error:
        found = f"The files of the model cannot be written ({error.strerror})"
        advice = f"Look at the disk with `df -h '{folder.path}'`, then run the same command again."
        raise SetupStopped("model_files_not_written", found, advice) from None


def leave_out(folder: Folder, models: Path) -> None:
    """Only the empty folders, without which the settings are refused. A larger computer can complete them."""
    parts = [models / "blobs", models / "manifests"]
    if all(part.is_dir() for part in parts):
        return
    folder.will_make(models, *parts)
    for part in parts:
        make_private_folders(part)


def _partial(models: Path, part: Part) -> Path:
    path = blob(models, part.sha256)
    return path.with_name(path.name + "-partial")


def _bring(models: Path, part: Part, progress: Progress) -> None:
    path = _partial(models, part)
    for _ in range(2):
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "r+b") as file:
            whole, went_on = hashlib.sha256(), False
            if part.source is not None:
                file.truncate(0)
                with part.source.open("rb") as stream:
                    while chunk := stream.read(_CHUNK):
                        file.write(chunk)
                        whole.update(chunk)
                        progress(len(chunk))
            else:
                whole, went_on = _download(part, file, progress)
            file.flush()
            os.fsync(file.fileno())
            size = file.tell()
        if size == part.size and whole.hexdigest() == part.sha256:
            os.replace(path, blob(models, part.sha256))
            sync_folder(path.parent)
            return
        path.unlink()
        if not went_on:
            break
        # A power loss can leave a piece without its content. So it is tried once from the beginning.
        progress(-size)
    raise _damaged("A file of the model came with other content than expected, and was deleted")


def _download(part: Part, file: BinaryIO, progress: Progress) -> tuple[hashlib._Hash, bool]:
    """Fill ``file`` up. The hash of all of it, and whether a part was there already."""
    whole, had = hashlib.sha256(), 0
    while chunk := file.read(_CHUNK):
        whole.update(chunk)
        had += len(chunk)
    if had > part.size:
        file.seek(0)
        file.truncate()
        whole, had = hashlib.sha256(), 0
    progress(had)
    waits = iter(_WAITS)
    with _client() as client:
        while file.tell() < part.size:
            before = file.tell()
            try:
                with _open(client, part, before) as response:
                    if response.status_code == 200 and before:  # The server cannot go on in the middle.
                        progress(-before)
                        file.seek(0)
                        file.truncate()
                        whole, had, before = hashlib.sha256(), 0, 0
                    # As it comes. With a size, what is there of the next chunk would be lost with the connection.
                    for chunk in response.iter_raw():
                        if file.tell() + len(chunk) > part.size:
                            raise _damaged("The registry of Ollama sends more than the model has")
                        file.write(chunk)
                        whole.update(chunk)
                        progress(len(chunk))
            except httpx.InvalidURL:
                raise _damaged("The registry of Ollama names a wrong address") from None
            except httpx.HTTPError as error:  # Lost, or too slow. What has come is kept.
                if _is_about_certificate(error):
                    raise SetupStopped("model_download_failed", *_CERTIFICATE) from None
            if file.tell() == part.size:
                break
            if file.tell() > before:
                waits = iter(_WAITS)
            if (pause := next(waits, None)) is None:
                raise _damaged("The registry of Ollama does not answer")
            time.sleep(pause)
    return whole, had > 0


def _is_about_certificate(error: BaseException | None) -> bool:
    while error is not None and not isinstance(error, ssl.SSLCertVerificationError):
        error = error.__cause__ or error.__context__
    return error is not None


def _client() -> httpx.Client:
    """It uses the proxy that the environment names, as other programs do."""
    try:
        return httpx.Client(follow_redirects=False, timeout=_TIMEOUT)
    except (ImportError, ValueError, httpx.InvalidURL):
        found = "The proxy in your environment cannot be used"
        advice = "Correct `HTTPS_PROXY` and `ALL_PROXY`, for example with `unset ALL_PROXY`, and run the command again."
        raise SetupStopped("model_download_failed", found, advice) from None


@contextmanager
def _open(client: httpx.Client, part: Part, start: int) -> Iterator[httpx.Response]:
    """The answer with the content from ``start`` on. HTTPError: it is worth to try again."""
    name, _ = MODEL.split(":")
    url = httpx.URL(f"{REGISTRY}/v2/library/{name}/blobs/sha256:{part.sha256}")
    headers = {"Accept-Encoding": "identity", **({"Range": f"bytes={start}-"} if start else {})}
    for _ in range(_REDIRECTS + 1):
        if urlsplit(str(url)).scheme not in _SCHEMES:
            raise _damaged("The registry of Ollama wants to send the model without encryption")
        with client.stream("GET", url, headers=headers) as response:
            if response.is_redirect and "location" in response.headers:
                url = response.url.join(response.headers["location"])
                continue
            if response.status_code >= 500 or response.status_code == 429:
                raise httpx.ReadError("busy")
            span = response.headers.get("content-range", "")
            if response.status_code == 200 or (response.status_code == 206 and span.startswith(f"bytes {start}-")):
                yield response
                return
            raise _damaged(f"The registry of Ollama refuses the model (HTTP {response.status_code})")
    raise _damaged("The registry of Ollama sends this computer in a circle")
