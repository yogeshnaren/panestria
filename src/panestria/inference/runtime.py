"""One pinned local model service: nonroot, private Unix socket, no public network."""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import stat
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import Any
from uuid import uuid4

from panestria.contracts.inference import InferenceUnavailable
from panestria.contracts.model_manifest import MAX_MODEL_THREADS, MIN_MODEL_THREADS, ModelManifest, model_threads
from panestria.fsutil import make_private_folders
from panestria.inference import process_memory
from panestria.inference.artifacts import file_identity
from panestria.inference.file_hashes import FileHashes
from panestria.resources.primary import PrimaryLease, state_directory

IMAGE = "python@sha256:2f17fc044b579bab302c2e8054d3a686e2cb9a83de48e70534b94cd8ebbe06a9"
MODEL = "qwen2.5:1.5b-instruct"
MODEL_DIGEST = "65ec06548149b04c096a120e4a6da9d4017ea809c91734ea5631e89f96ddc57b"
MODEL_MANIFEST = Path("manifests/registry.ollama.ai/library/qwen2.5/1.5b-instruct")  # In a folder of Ollama's models.
# The same for every request, whatever its own limit is: for another size, Ollama loads the model again.
MODEL_CONTEXT_TOKENS = 4096

# NVML inventory (including nvidia-smi) can succeed while the compute driver is
# unusable after a host suspend/driver failure. A separate trusted process keeps
# driver initialization out of the controller and puts a deadline on this probe.
_CUDA_PROBE = """import ctypes,sys
try:
 driver=ctypes.CDLL('/usr/lib/x86_64-linux-gnu/libcuda.so.1')
 driver.cuInit.argtypes=[ctypes.c_uint];driver.cuInit.restype=ctypes.c_int
 driver.cuDeviceGetCount.argtypes=[ctypes.POINTER(ctypes.c_int)];driver.cuDeviceGetCount.restype=ctypes.c_int
 count=ctypes.c_int()
 if driver.cuInit(0)!=0 or driver.cuDeviceGetCount(ctypes.byref(count))!=0 or count.value<1:sys.exit(1)
 print('CUDA_READY')
except (OSError,AttributeError):sys.exit(1)
"""


OLLAMA_BINARY, OLLAMA_LIBRARIES = Path("/usr/local/bin/ollama"), Path("/usr/local/lib/ollama")
DRIVER_LIBRARIES = Path("/usr/lib/x86_64-linux-gnu")
BRIDGE = Path(__file__).with_name("runtime_bridge.py").resolve()


def _engine_files() -> list[tuple[str, tuple[int, ...]]]:
    files = [OLLAMA_BINARY, BRIDGE, *OLLAMA_LIBRARIES.rglob("*")]
    return sorted((str(path), file_identity(path)) for path in files if path.is_file())


def model_files(models: Path) -> list[tuple[Path, str]]:
    """The files of the pinned model, with the SHA-256 that each must have.

    Refuses if one is missing or has another size. The caller compares the hashes, for which it has to read 1 GB.
    """
    manifest = models / MODEL_MANIFEST
    if not manifest.is_file() or hashlib.sha256(manifest.read_bytes()).hexdigest() != MODEL_DIGEST:
        raise InferenceUnavailable("model_missing_or_digest_mismatch")
    document = json.loads(manifest.read_bytes())
    files = []
    for blob in [document["config"], *document["layers"]]:
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", blob["digest"]):
            raise InferenceUnavailable("model_blob_invalid")
        path = models / "blobs" / blob["digest"].replace(":", "-")
        if not path.is_file() or path.is_symlink() or path.stat().st_size != blob["size"]:
            raise InferenceUnavailable("model_blob_invalid")
        files.append((path, blob["digest"][7:]))
    if any(node.is_symlink() for node in models.rglob("*")):
        raise InferenceUnavailable("model_cache_link_denied")
    return files


def _boot_id() -> str:
    """Linux makes a new one at each start of the computer."""
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def _pid_namespace() -> str:
    """Process ids mean something only within one. A dev container has its own, and so has each WSL distribution."""
    return os.readlink("/proc/self/ns/pid")


def _start_ticks(pid: str) -> str | None:
    """When a process began, in clock ticks since the start of the computer. None if no such process runs."""
    try:
        line = Path(f"/proc/{pid}/stat").read_bytes()  # The name of a program can have any bytes.
    except (FileNotFoundError, ProcessLookupError):
        return None
    fields = line[line.rindex(b")") + 2 :].split()
    # A process that was killed stays as a zombie until its parent asks how it ended.
    return None if fields[0] in (b"Z", b"X") else fields[19].decode()


def _socket_is_taken(path: Path) -> bool:
    """Whether something is at the place of a model's socket. A socket on which nobody listens is removed first."""
    if path.is_socket() and not path.is_symlink():
        # The full name can be too long for a socket: older versions of ``local init`` allowed that.
        folder = os.open(path.parent, os.O_PATH | os.O_DIRECTORY)
        try:
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(1)
                client.connect(f"/proc/self/fd/{folder}/{path.name}")
        except ConnectionRefusedError:
            path.unlink()
        except OSError:  # For example, the queue of the one who listens is full.
            pass
        finally:
            os.close(folder)
    return os.path.lexists(path)


def threads_for(manifest: ModelManifest | None = None) -> int:
    """Threads for a model that is about to start: this machine's number, or the smaller one that ``manifest`` pins."""
    most = model_threads(os.cpu_count())
    if manifest is not None and manifest.threads > most:
        raise InferenceUnavailable("model_manifest_not_supported")
    return most if manifest is None else manifest.threads


def card_files() -> tuple[list[Path], dict[str, Path]]:
    """What the model's container gets for a graphics card: devices, and the libraries of the driver by their names."""
    devices = [Path(f"/dev/{name}") for name in ("nvidia0", "nvidiactl", "nvidia-uvm", "nvidia-uvm-tools")]
    if not all(device.exists() for device in devices):
        raise InferenceUnavailable("gpu_runtime_unsupported")
    libraries = {name: DRIVER_LIBRARIES / name for name in ("libcuda.so.1", "libnvidia-ml.so.1")}
    if not all(library.is_file() for library in libraries.values()):
        raise InferenceUnavailable("gpu_driver_library_missing")
    # Without these, Ollama would use the processor and not say so. See docs/operations/OLLAMA-WITHOUT-GPU.md.
    if not any(OLLAMA_LIBRARIES.glob("cuda_v*/libggml-cuda.so")):
        raise InferenceUnavailable("gpu_ollama_files_missing")
    return devices, libraries


def require_gpu_driver() -> None:
    """Read-only compute readiness; never reload a module or fall back to CPU.

    This is a necessary host prerequisite, not proof of container GPU offload,
    model quality, measured performance or foreground resource isolation.
    """
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-c", _CUDA_PROBE],
            cwd="/",
            env={"PATH": "/usr/bin:/bin"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5,
            check=False,
        )
        if result.returncode != 0 or result.stdout != b"CUDA_READY\n" or result.stderr:
            raise InferenceUnavailable("gpu_initialization_unavailable")
    except (OSError, subprocess.TimeoutExpired):
        raise InferenceUnavailable("gpu_initialization_unavailable") from None


class ModelRuntime:
    def __init__(
        self,
        models: Path,
        socket_directory: Path,
        *,
        gpu: bool = False,
        preserve_existing: bool = False,
        threads: int,
    ) -> None:
        if type(threads) is not int or not MIN_MODEL_THREADS <= threads <= MAX_MODEL_THREADS:
            raise ValueError("invalid_model_threads")
        self.threads = threads
        self.models, self.socket_directory, self.gpu = models.resolve(), socket_directory.resolve(), gpu
        self.primary = PrimaryLease(state_directory())
        self.hashes = FileHashes(self.primary.directory)
        self.id: str | None = None
        self.preserve_existing = preserve_existing
        self.identity = uuid4().hex
        self.effective: dict[str, Any] = {}
        self._started_with: list[tuple[str, tuple[int, ...]]] = []
        self.socket_path = self.socket_directory / "model.sock"
        self.uid, self.gid = os.getuid(), os.getgid()
        if self.uid == 0:
            raise InferenceUnavailable("nonroot_runtime_required")

    def _docker(self, args: list[str]) -> str:
        try:
            result = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=30, check=False)
        except (OSError, subprocess.TimeoutExpired):
            raise InferenceUnavailable("model_runtime_unavailable") from None
        if result.returncode:
            raise InferenceUnavailable("model_runtime_operation_failed")
        return result.stdout

    def start(self) -> None:
        self.primary.acquire()
        try:
            self._start()
        except BaseException:
            if self.id is None:
                self.primary.release()
            raise

    def _reap_orphans(self) -> None:
        """Remove the model containers whose controller is provably dead, with their sockets. All others stay."""
        listing = ["ps", "-a", "-q", "--filter", "label=panestria.purpose=local-model"]
        if not self.preserve_existing:
            listing += ["--filter", f"label=panestria.owner_uid={self.uid}"]
        for _ in range(40):
            containers = self._docker(listing).split()
            if not containers:
                return
            try:
                orphans = [json.loads(self._docker(["inspect", identity]))[0] for identity in containers]
                for orphan in orphans:
                    self.require_orphan(orphan)
                for orphan in orphans:
                    self._remove_orphan(orphan)
            except InferenceUnavailable as reason:
                if reason.code != "model_runtime_operation_failed":
                    raise
                # The ``docker rm`` of a killed server goes on without it, and Docker refuses a second one meanwhile.
                time.sleep(0.2)
        raise InferenceUnavailable("model_runtime_operation_failed")

    def dead_containers(self) -> list[dict[str, Any]]:
        """The model containers that serve this socket directory, and whose controller is provably dead. Only looks."""
        listing = ["ps", "-a", "-q", "--filter", "label=panestria.purpose=local-model"]
        dead = []
        for identity in self._docker(listing).split():
            with suppress(InferenceUnavailable):  # It is gone by now, or nothing proves whose it is.
                container = json.loads(self._docker(["inspect", identity]))[0]
                bridge = next((m["Source"] for m in container["Mounts"] if m["Destination"] == "/bridge"), None)
                if bridge == str(self.socket_directory):
                    self.require_orphan(container)
                    dead.append(container)
        return dead

    def remove_dead_containers(self) -> None:
        """Without a start. The lock keeps one from doing the same, or from making a new container, meanwhile."""
        self.primary.acquire()
        try:
            for container in self.dead_containers():
                self._remove_orphan(container)
        finally:
            self.primary.release()

    def require_orphan(self, container: dict[str, Any]) -> None:
        """Refuse a container unless its labels, and the lock that we hold, prove that its controller has died."""
        try:
            config = container["Config"]
            labels = config["Labels"]
            runtime = labels.get("panestria.runtime", "")
            if (
                not re.fullmatch(r"[0-9a-f]{32}", runtime)
                # An image made from a model container has the same labels, and gives them to its own containers.
                or container["Name"] != f"/panestria-model-{runtime}"
                or labels.get("panestria.owner_uid") != str(self.uid)
                or config["User"] != f"{self.uid}:{self.gid}"
            ):
                raise InferenceUnavailable("model_orphan_identity_invalid")
            pid = labels.get("panestria.controller_pid", "")
            ticks = labels.get("panestria.controller_ticks", "")
            # Older versions named neither of these.
            boot = labels.get("panestria.controller_boot")
            namespace = labels.get("panestria.controller_pid_namespace")
            if (
                not re.fullmatch(r"[1-9][0-9]*", pid)
                or not re.fullmatch(r"[1-9][0-9]*", ticks)
                or not (boot is None or re.fullmatch(r"[0-9a-f-]{36}", boot))
            ):
                raise InferenceUnavailable("model_orphan_owner_unknown")
            # After a restart of the computer, another program can have the same process id and even the same ticks.
            if boot in (None, _boot_id()) and _start_ticks(pid) == ticks:
                raise InferenceUnavailable("primary_controller_still_running")
            # But the controller may run where we cannot see it: in another container, or on another computer that uses
            # the same Docker (DOCKER_HOST, a context). No model runs after a restart, because Docker starts none again.
            # So one that runs, and does not name this start of the computer, may be in use.
            elsewhere = namespace != _pid_namespace() if boot == _boot_id() else container["State"]["Running"]
            if elsewhere:
                raise InferenceUnavailable("model_orphan_owner_unknown")
        except InferenceUnavailable:
            if self.preserve_existing:
                raise InferenceUnavailable("existing_model_service_preserved") from None
            raise

    def _remove_orphan(self, container: dict[str, Any]) -> None:
        self._docker(["rm", "--force", "--volumes", container["Id"]])
        bridge = next((m["Source"] for m in container["Mounts"] if m["Destination"] == "/bridge"), None)
        if bridge is not None and Path(bridge).exists():
            directory = Path(bridge)
            socket_path = directory / "model.sock"
            if directory.is_symlink() or directory.stat().st_uid != self.uid or directory.stat().st_mode & 0o077:
                raise InferenceUnavailable("model_orphan_socket_not_private")
            if _socket_is_taken(socket_path) and not stat.S_ISSOCK(socket_path.lstat().st_mode):
                raise InferenceUnavailable("model_orphan_socket_invalid")

    def _start(self) -> None:
        if self.id is not None:
            raise InferenceUnavailable("model_already_running")
        if self.gpu:
            require_gpu_driver()
        self._reap_orphans()
        for path, sha256 in model_files(self.models):
            if self.hashes.of(path) != sha256:
                raise InferenceUnavailable("model_blob_invalid")
        self.hashes.save()
        make_private_folders(self.socket_directory)
        # A socket is left without its container if somebody removed only that, or if a start was killed in between.
        if self.socket_directory.stat().st_mode & 0o077 or _socket_is_taken(self.socket_path):
            raise InferenceUnavailable("model_socket_directory_not_private_or_busy")
        binary, libraries = OLLAMA_BINARY, OLLAMA_LIBRARIES
        if not binary.is_file() or not libraries.is_dir():
            raise InferenceUnavailable("ollama_installation_missing")
        mounts = {
            "/usr/local/bin/ollama": (binary, False),
            "/usr/local/lib/ollama": (libraries, False),
            "/models": (self.models, False),
            "/bridge": (self.socket_directory, True),
            "/runtime/bridge.py": (BRIDGE, False),
        }
        self._started_with = _engine_files()
        devices = []
        if self.gpu:
            card, driver = card_files()
            for device in card:
                devices += ["--device", str(device)]
            for name, source in driver.items():
                mounts[f"/driver/{name}"] = (source.resolve(), False)
        args = [
            "create",
            "--name",
            f"panestria-model-{self.identity}",
            "--label",
            "panestria.purpose=local-model",
            "--label",
            f"panestria.runtime={self.identity}",
            "--label",
            f"panestria.owner_uid={self.uid}",
            "--label",
            f"panestria.controller_pid={os.getpid()}",
            "--label",
            f"panestria.controller_ticks={_start_ticks('self')}",
            "--label",
            f"panestria.controller_boot={_boot_id()}",
            "--label",
            f"panestria.controller_pid_namespace={_pid_namespace()}",
            "--pull",
            "never",
            "--network",
            "none",
            "--user",
            f"{self.uid}:{self.gid}",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges=true",
            "--memory",
            str(2560 * 1024 * 1024),
            "--memory-swap",
            str(2560 * 1024 * 1024),
            "--cpus",
            str(self.threads),
            "--pids-limit",
            "128",
            "--log-driver",
            "none",
            "--init",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,size=64m",
            "--ulimit",
            "core=0:0",
            "--ulimit",
            "nofile=128:128",
            "--entrypoint",
            "/usr/local/bin/python",
            *devices,
        ]
        for target, (source, writable) in mounts.items():
            if "," in str(source):
                raise InferenceUnavailable("runtime_path_invalid")
            args += ["--mount", f"type=bind,src={source},dst={target}" + ("" if writable else ",readonly")]
        command = ["-I", "/runtime/bridge.py", str(self.threads)]
        args += [IMAGE, *command]
        self.id = self._docker(args).strip()
        try:
            actual = json.loads(self._docker(["inspect", self.id]))[0]
            host, config = actual["HostConfig"], actual["Config"]
            observed = {(m["Destination"], m["Source"], m["RW"]) for m in actual["Mounts"] if m["Type"] == "bind"}
            expected = {(target, str(source), writable) for target, (source, writable) in mounts.items()}
            if (
                config["User"] != f"{self.uid}:{self.gid}"
                or host["NetworkMode"] != "none"
                or not host["ReadonlyRootfs"]
                or host["Privileged"]
                or host["PortBindings"]
                or host["CapAdd"]
                or set(host["CapDrop"] or []) != {"ALL"}
                or host["Memory"] != 2560 * 1024 * 1024
                or host["MemorySwap"] != host["Memory"]
                or host["NanoCpus"] != self.threads * 1_000_000_000
                or config["Cmd"] != command
                or host["PidsLimit"] != 128
                or "no-new-privileges=true" not in host["SecurityOpt"]
                or observed != expected
                or config["Labels"].get("panestria.runtime") != self.identity
            ):
                raise InferenceUnavailable("model_profile_not_enforced")
            self.effective = actual
            self._docker(["start", self.id])
            deadline = time.monotonic() + 25
            while not self.socket_path.exists():
                if time.monotonic() > deadline:
                    raise InferenceUnavailable("model_cold_start_unavailable")
                time.sleep(0.1)
        except BaseException:
            self.stop()
            raise

    def stop(self) -> None:
        if self.id is None:
            self.primary.release()
            return
        actual = json.loads(self._docker(["inspect", self.id]))[0]
        if actual["Id"] != self.id or actual["Config"]["Labels"].get("panestria.runtime") != self.identity:
            raise InferenceUnavailable("model_cleanup_identity_mismatch")
        self._docker(["rm", "--force", "--volumes", self.id])
        self.id = None
        self.socket_path.unlink(missing_ok=True)
        self.primary.release()

    def describe_manifest(self, *, json_output: bool = False) -> ModelManifest:
        from panestria.inference.manifest import describe_cpu_model

        # JSON is only for plans and research. They use the processor also in a container that has the card.
        if self.id is None or not self.effective or (self.gpu and not json_output):
            raise InferenceUnavailable("model_manifest_runtime_unavailable")
        descriptor = describe_cpu_model(self.models, self.threads, self.hashes)
        self.require_first_engine()
        self.hashes.save()
        return descriptor.for_json_output() if json_output else descriptor

    def require_first_engine(self) -> None:
        """Refuse if a file of Ollama or the bridge has changed since the start of the container.

        A manifest describes the files at the time when it was made. The container still runs the old program and
        bridge then, but takes the new libraries when it loads the model again.
        """
        try:
            unchanged = _engine_files() == self._started_with
        except OSError:  # One disappeared between two looks.
            unchanged = False
        if not unchanged:
            raise InferenceUnavailable("model_manifest_mismatch")

    def process_memory(self) -> dict[str, Any]:
        """Observe RSS/PSS only inside this running, private model PID namespace.

        The measurement process is excluded. Sums across processes are not an
        atomic/peak/cgroup measurement; RSS can double-count shared pages.
        """
        identity = self.id
        if identity is None:
            raise InferenceUnavailable("process_memory_unavailable")

        def current() -> None:
            actual = json.loads(self._docker(["inspect", identity]))[0]
            if (
                self.id != identity
                or actual["Id"] != identity
                or actual["State"]["Running"] is not True
                or actual["Config"]["Labels"].get("panestria.runtime") != self.identity
                or actual["Config"]["User"] != f"{self.uid}:{self.gid}"
                or actual["HostConfig"].get("PidMode", "") != ""
            ):
                raise ValueError

        try:
            current()
            script = Path(process_memory.__file__).read_text()
            raw = self._docker(["exec", identity, "/usr/local/bin/python", "-I", "-c", script])
            observation = process_memory.validate(raw)
            current()
            return observation
        except (
            InferenceUnavailable,
            process_memory.MemoryObservationUnavailable,
            OSError,
            ValueError,
            KeyError,
            IndexError,
            TypeError,
        ):
            raise InferenceUnavailable("process_memory_unavailable") from None
