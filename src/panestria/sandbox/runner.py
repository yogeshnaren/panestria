"""Create, inspect, then run one secret-free container. Cleanup uses its exact ID."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import select
import selectors
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import IO, Any, Literal
from uuid import UUID, uuid4

from panestria.contracts.private_paths import folded_name
from panestria.sandbox.compiled import LIBRARY, compiled_library
from panestria.sandbox.docker_socket import DockerSocket, SocketAttachment, discard, docker_socket
from panestria.sandbox.native_tool_input import MAX_FRAME_BYTES
from panestria.sandbox.profiles import ReadOnlyMount, SandboxProfile, SandboxRejected

# A late daemon OOM report after a SIGKILL exit (code 137) is reread at most
# four times, backing off so the reads span 1.3 s instead of a quarter second.
OOM_SETTLE_DELAYS = (0.1, 0.2, 0.4, 0.6)
# Entries a writable workspace may hold; also bounds the cost of one usage scan.
MAX_WORKSPACE_ENTRIES = 500_000
# Disks give space in blocks of this size. A file of one byte takes a whole one, and so does a folder.
BLOCK_BYTES = 4096
# No worker with a writable workspace goes on when the disk has less left than this, whoever took the space.
# A Build needs 2 GiB to begin (resources/admission.py), so it does not begin just to be stopped.
FREE_DISK_BYTES = 512 * 1024**2
# More than a worker can write, also with several processes at once. The less room, the sooner the next look.
FASTEST_WRITER = 16 * 1024**3
# The host's cgroup v2 mount, where the kernel counts each worker's OOM kills.
CGROUP_ROOT = Path("/sys/fs/cgroup")
# After the deadline, how long the runner still reads a worker that the daemon
# reports exited within its budget; under host load the attach EOF trailed the
# exit by up to 2.4 s. Output still open after this ends as deadline_exceeded.
LATE_OUTPUT_SECONDS = 5.0
# Linux system calls for a process that is held open, so that its number cannot come to mean another one.
# Some builds of Python, Anaconda's for example, do not have os.pidfd_open and signal.pidfd_send_signal.
PIDFD_SEND_SIGNAL, PIDFD_OPEN = 424, 434


def _system_call(number: int, *arguments: int) -> int:
    result = int(ctypes.CDLL(None, use_errno=True).syscall(*map(ctypes.c_long, (number, *arguments))))
    if result < 0:
        raise OSError(ctypes.get_errno(), "system call failed")
    return result


def workspace_usage(root: Path) -> int | None:
    """What the files and folders under ``root`` take in whole disk blocks, without following links.

    A file counts as its size, rounded up to ``BLOCK_BYTES``, and a folder as
    one block. Returns None when the tree cannot be fully measured (an
    unreadable directory or more than ``MAX_WORKSPACE_ENTRIES`` entries).
    Callers treat an unmeasured workspace as over quota.
    """
    blocks = entries = 0
    pending = [root]
    while pending:
        try:
            with os.scandir(pending.pop()) as listing:
                for entry in listing:
                    entries += 1
                    if entries > MAX_WORKSPACE_ENTRIES:
                        return None
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(Path(entry.path))
                            blocks += 1
                        elif entry.is_file(follow_symlinks=False):
                            blocks += (entry.stat(follow_symlinks=False).st_size + BLOCK_BYTES - 1) // BLOCK_BYTES
                    except FileNotFoundError:
                        continue  # Removed during the scan.
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            return None
    return blocks * BLOCK_BYTES


class _WorkspaceWatch:
    """Follow the size of a writable workspace beside the output loop, and stop the worker once it is too large.

    The tree is measured four times a second, less often if that is slow, and
    at once when the disk has lost as much space as the workspace had left.
    Other programs use the disk too, so its free space only says when to
    measure. A worker also stops when less than ``FREE_DISK_BYTES`` are free.
    """

    def __init__(self, root: Path, limit: int, stop_worker: Callable[[], None]) -> None:
        self.root, self.limit, self._stop_worker = root, limit, stop_worker
        self.reason: str | None = None  # Set before the worker is stopped.
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="panestria-workspace-watch", daemon=True)
        self._thread.start()

    def room(self) -> int:
        """Bytes left until the limit. Negative if there are too many, or if the tree cannot be measured."""
        usage = workspace_usage(self.root)
        return -1 if usage is None else self.limit - usage

    def _free(self) -> int:
        return shutil.disk_usage(self.root).free

    def _look(self) -> str | None:
        """Why the worker has to stop, as soon as it has to. None if the run ends before."""
        while True:
            began, before = time.monotonic(), self._free()
            room = self.room()
            if room < 0:
                return "workspace_quota_exceeded"
            measured, free = time.monotonic(), before
            took = measured - began
            while (waited := time.monotonic() - measured) < max(0.25, 4 * took):
                if free < FREE_DISK_BYTES:
                    return "disk_space_low"
                left = min(room - (before - free), free - FREE_DISK_BYTES)
                if before - free > room and waited >= took:
                    break  # Measure again, but never spend more than half of the time on it.
                if self._stop.wait(min(0.05, max(0.002, left / FASTEST_WRITER))):
                    return None
                free = self._free()

    def _run(self) -> None:
        try:
            self.reason = self._look()
        except OSError:
            self.reason = "workspace_quota_exceeded"  # The same as for a tree that cannot be measured.
        if self.reason is not None:
            self._stop_worker()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=30)


class _CgroupOomWatch:
    """Read the kernel's OOM-kill count from this container's own cgroup v2.

    Docker sets ``State.OOMKilled`` from an asynchronous containerd event.
    containerd's cgroup v2 watcher reads ``memory.events`` only on rate-limited
    inotify notifications and can drop its last reading when the cgroup
    empties right after the kill, so a real memory-limit kill can stop with
    OOMKilled false, and Docker never corrects it. The kernel's ``oom_kill``
    counter is incremented before the victim is signalled and only by the OOM
    killer: never by docker kill, a deadline, a cancel or any other SIGKILL.
    The host reads it while the cgroup exists, quickly while the file changes;
    the cgroup is removed before Docker reports the exit.

    Docker names the cgroup by the full container ID, but the daemon chooses
    its parent, and no Docker command shows a parent set for the whole daemon.
    So a cgroup that is in neither default place is searched for by that name.
    Any local user can make a directory with that name in their own slice, so
    only a cgroup made by root or by this user (rootless Docker) is read.

    ``kills`` is the latest count read, or None when no reading was made: no
    host view of cgroup v2, a user namespace that does not map root (Docker's
    cgroups have an unknown owner there), or a cgroup that was removed before
    it was found.

    ``kill`` ends all processes in the same cgroup.
    """

    # Sample every millisecond this long after a change, the first read included.
    _PRESSURE_SECONDS = 0.25
    # Levels of parents to search. Rootless Docker needs all of them:
    # user.slice/user-N.slice/user@N.service/user.slice.
    _PARENT_LEVELS = 4
    # systemd units that hold only their own processes, so no Docker parent.
    _LEAF_UNITS = (".service", ".scope", ".mount", ".socket", ".swap")
    # Another container's own cgroup, with the cgroupfs driver.
    _CONTAINER = re.compile(r"[0-9a-f]{64}")
    # Docker's default parents with the systemd and the cgroupfs driver.
    _DEFAULT_PARENTS = ("system.slice", "docker")
    # Tried before any search; the parent that a search found last comes first.
    _parents: tuple[str, ...] = _DEFAULT_PARENTS

    def __init__(self, container_id: str) -> None:
        # A scope with the systemd driver, a plain directory with cgroupfs.
        self._names = (f"docker-{container_id}.scope", container_id)
        self.kills: int | None = None
        self._folder: str | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="panestria-oom-watch", daemon=True)
        self._thread.start()

    def _open_under(self, parents: Iterable[str]) -> int | None:
        for parent in parents:
            for name in self._names:
                folder = f"{CGROUP_ROOT}/{parent}/{name}"
                try:
                    descriptor = os.open(f"{folder}/memory.events", os.O_RDONLY | os.O_CLOEXEC)
                except OSError:
                    continue
                if os.fstat(descriptor).st_uid not in (0, os.geteuid()):
                    os.close(descriptor)  # Not made by Docker.
                    continue
                if parent not in self._parents:
                    _CgroupOomWatch._parents = (parent, *self._DEFAULT_PARENTS)
                self._folder = folder
                return descriptor
        return None

    def _can_be_parent(self, name: str) -> bool:
        if name.startswith("user@"):
            return True  # user@N.service is a user's own systemd, with slices of its own.
        return not name.endswith(self._LEAF_UNITS) and self._CONTAINER.fullmatch(name) is None

    def _search(self) -> int | None:
        """Look under every cgroup that can be a container's parent, level by level."""
        level = [""]
        for _ in range(self._PARENT_LEVELS):
            below = []
            for parent in level:
                try:
                    with os.scandir(f"{CGROUP_ROOT}/{parent}") as entries:
                        names = [entry.name for entry in entries if entry.is_dir(follow_symlinks=False)]
                except OSError:
                    continue  # Removed meanwhile.
                below += [os.path.join(parent, name) for name in names if self._can_be_parent(name)]
            descriptor = self._open_under(below)
            if descriptor is not None:
                return descriptor
            level = below
        return None

    def _open(self) -> int | None:
        started, delay = time.monotonic(), 0.001
        while not self._stop.is_set():
            descriptor = self._open_under(self._parents)
            if descriptor is None and delay >= 0.02:
                descriptor = self._search()
            if descriptor is not None:
                return descriptor
            self._stop.wait(delay)
            # Look less often the longer the start takes, or if there is nothing to find.
            delay = max(min(2 * delay, 0.02), (time.monotonic() - started) / 50)
        return None

    @staticmethod
    def _read(descriptor: int) -> bytes | None:
        try:
            return os.pread(descriptor, 4096, 0)
        except OSError:
            return None  # The cgroup was removed.

    def _run(self) -> None:
        descriptor = self._open()
        if descriptor is None:
            return
        try:
            # A cgroup file signals a change as POLLPRI; the kernel defers
            # repeat signals by 10 ms, so sample quickly while it is changing.
            poller = select.poll()
            poller.register(descriptor, select.POLLPRI | select.POLLERR)
            last, pressure_until = None, 0.0
            while not self._stop.is_set():
                content = self._read(descriptor)
                if content is None:
                    return
                if content != last:
                    last, pressure_until = content, time.monotonic() + self._PRESSURE_SECONDS
                    for line in content.decode("ascii", "replace").splitlines():
                        key, _, value = line.partition(" ")
                        if key == "oom_kill" and value.isdigit():
                            self.kills = max(int(value), self.kills or 0)
                poller.poll(1 if time.monotonic() < pressure_until else 20)
        finally:
            os.close(descriptor)

    def kill(self) -> None:
        """End the worker at once. Through Docker that takes far longer than writing some more megabytes.

        This works only if the cgroup was found and the worker runs as this
        user. In any case the runner still stops the container through Docker,
        and lets Docker say how it ended.
        """
        if self._folder is None:
            return
        processes = Path(self._folder, "cgroup.procs")
        with suppress(OSError):  # The cgroup is gone, so the worker is too.
            for line in processes.read_text().splitlines():
                if int(line) <= 1:
                    continue  # 0 stands for a process that this one cannot see.
                with suppress(ProcessLookupError, PermissionError):
                    process = _system_call(PIDFD_OPEN, int(line), 0)
                    try:
                        # The worker's process may have ended before this, and its number gone to another one.
                        if line in processes.read_text().splitlines():
                            _system_call(PIDFD_SEND_SIGNAL, process, signal.SIGKILL, 0, 0)
                    finally:
                        os.close(process)

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)


@dataclass(frozen=True)
class SandboxReceipt:
    container_id: str
    profile_sha256: str
    effective_config_sha256: str
    exit_code: int | None
    reason: str
    output: bytes
    elapsed_seconds: float
    oom_killed: bool  # Docker's State.OOMKilled, as Docker reported it.
    # The kernel's oom_kill count in this container's cgroup v2 memory.events,
    # read by the host while the cgroup existed; None when it was not read.
    cgroup_oom_kills: int | None = None


@dataclass(frozen=True)
class SandboxLaunchReference:
    """Trusted-controller reconciliation metadata, never worker-supplied authority."""

    attempt_id: str
    launch_id: str
    profile_sha256: str
    image_id: str

    @property
    def name(self) -> str:
        return "panestria-worker-" + UUID(self.attempt_id).hex

    def validate(self) -> None:
        try:
            identifiers = (UUID(self.attempt_id), UUID(self.launch_id))
            valid = (
                all(
                    str(value) == original
                    for value, original in zip(identifiers, (self.attempt_id, self.launch_id), strict=True)
                )
                and identifiers[1].version == 4
                and re.fullmatch(r"[0-9a-f]{64}", self.profile_sha256) is not None
                and re.fullmatch(r"sha256:[0-9a-f]{64}", self.image_id) is not None
            )
        except (ValueError, TypeError, AttributeError):
            valid = False
        if not valid:
            raise SandboxRejected("invalid_launch_reference")


@dataclass(frozen=True)
class LaunchReconciliation:
    status: Literal["REMOVED", "NOT_OBSERVED", "UNCONFIRMED"]
    container_id: str | None
    reason: str


class SandboxLaunchUncertain(SandboxRejected):
    def __init__(self, reference: SandboxLaunchReference, reconciliation: LaunchReconciliation) -> None:
        self.reference, self.reconciliation = reference, reconciliation
        super().__init__("sandbox_launch_reconciliation_required")


class _ProgramAttachment:
    """The Docker program that starts a container and passes on its output, and the input of the controller."""

    def __init__(self, container_id: str, *, with_input: bool) -> None:
        self._process = subprocess.Popen(
            ["docker", "start", "--attach", *(["--interactive"] if with_input else []), container_id],
            stdin=subprocess.PIPE if with_input else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        assert self._process.stdout is not None
        self.output: IO[bytes] = self._process.stdout
        self.input: IO[bytes] | None = self._process.stdin
        self._draining: threading.Thread | None = None

    def drain(self) -> None:
        """From now on nobody reads here. See ``discard``."""
        os.set_blocking(self.output.fileno(), True)
        self._draining = discard(lambda: os.read(self.output.fileno(), 65_536))

    def read(self) -> bytes | None:
        """The next output, or None at the end."""
        return os.read(self.output.fileno(), 16_384) or None

    def write(self, content: memoryview) -> int:
        assert self.input is not None
        return os.write(self.input.fileno(), content)

    def close_input(self) -> None:
        if self.input is not None:
            # os.write bypasses the buffered file object, so close cannot
            # flush blocked payload bytes or need a writer thread.
            self.input.close()
            self.input = None

    def ended(self) -> bool:
        return self._process.poll() is not None

    def stop(self) -> None:
        if not self.ended():
            self._process.kill()

    def exit_code(self) -> int | None:
        """Wait for the end. The program passes the worker's exit code on, unless it fails itself."""
        return self._process.wait(timeout=5)

    def close(self) -> None:
        self.close_input()
        try:
            if not self.ended():
                self._process.kill()
                self._process.wait(timeout=5)
            if self._draining is not None:
                self._draining.join(timeout=5)  # The program has ended, so its output has too.
        finally:
            self.output.close()


def ask_docker(docker: DockerSocket | None, args: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
    """What the `docker` program does with these arguments, over the socket if there is one."""
    try:
        if docker is not None:
            result = docker.run(args, timeout=timeout)
        else:
            result = subprocess.run(["docker", *args], text=True, capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise SandboxRejected("container_runtime_unavailable") from None
    if result.returncode != 0:
        # Docker diagnostics may contain host paths; do not echo them to clients.
        raise SandboxRejected("container_operation_failed")
    return result


# How the runner is connected to its worker.
_Attachment = _ProgramAttachment | SocketAttachment


class DockerSandbox:
    def __init__(
        self,
        workspace_root: Path,
        *,
        runtime_mounts: tuple[ReadOnlyMount, ...] = (),
        on_launch: Callable[[SandboxLaunchReference, SandboxProfile], None] | None = None,
        before_start: Callable[[], None] | None = None,
    ) -> None:
        self.root = workspace_root.resolve()
        self._on_launch, self._before_start = on_launch, before_start
        self.mounts = (
            *runtime_mounts,
            ReadOnlyMount(Path(__file__).with_name("no_network.py"), "/runtime/panestria-no-network.py"),
        )
        for mount in self.mounts:
            mount.validate()
        self._socket = docker_socket()

    def _docker(self, args: list[str], *, timeout: float = 30) -> subprocess.CompletedProcess[str]:
        return ask_docker(self._socket, args, timeout=timeout)

    def run(
        self,
        workspace: Path,
        argv: tuple[str, ...],
        profile: SandboxProfile,
        *,
        attempt_id: str | None = None,
        cancel: threading.Event | None = None,
        input_frame: bytes | None = None,
    ) -> SandboxReceipt:
        workspace = self._admit(workspace, argv, profile, cancel, input_frame)
        attempt = UUID(attempt_id) if attempt_id else uuid4()
        image_id = str(self._image(profile.image)["Id"])
        launch = SandboxLaunchReference(str(attempt), str(uuid4()), profile.sha256(), image_id)
        launch.validate()
        if cancel is not None and cancel.is_set():
            raise SandboxRejected("cancelled_before_start")
        library = compiled_library(profile.image)
        arguments = self._arguments(workspace, argv, profile, launch, library)
        if self._on_launch is not None:
            try:
                self._on_launch(launch, profile)  # Must commit before returning.
            except Exception:
                raise SandboxRejected("launch_intent_unconfirmed") from None
        if cancel is not None and cancel.is_set():
            raise SandboxRejected("cancelled_before_start")
        container_id, effective = self._launch(launch, arguments)
        try:
            self._validate_effective(effective, image_id, workspace, profile, launch.attempt_id, library)
            if self._before_start is not None:
                try:
                    self._before_start()
                except Exception:
                    raise SandboxRejected("launch_start_authority_unconfirmed") from None
            config_hash = hashlib.sha256(
                json.dumps(effective, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            return self._execute(
                container_id,
                profile,
                config_hash,
                cancel=cancel,
                input_frame=input_frame,
                workspace=None if profile.workspace_readonly else workspace,
            )
        finally:
            observed = self.reconcile_launch(launch, expected_container_id=container_id)
            if observed.status != "REMOVED":
                raise SandboxLaunchUncertain(launch, observed)

    def _admit(
        self,
        workspace: Path,
        argv: tuple[str, ...],
        profile: SandboxProfile,
        cancel: threading.Event | None,
        input_frame: bytes | None,
    ) -> Path:
        """Refuse what may not run at all. Returns the real path of the workspace."""
        profile.validate()
        if (profile.stdin_mode == "closed" and input_frame is not None) or (
            profile.stdin_mode == "native-frame-v1"
            and (type(input_frame) is not bytes or not 1 <= len(input_frame) <= MAX_FRAME_BYTES)
        ):
            raise SandboxRejected("sandbox_input_binding_mismatch")
        if cancel is not None and cancel.is_set():
            raise SandboxRejected("cancelled_before_start")
        if workspace.is_symlink() or not workspace.is_dir():
            raise SandboxRejected("invalid_workspace")
        workspace = workspace.resolve()
        if workspace == self.root or not workspace.is_relative_to(self.root) or "," in str(workspace):
            raise SandboxRejected("workspace_scope_denied")
        blocks = 0  # Counted as in workspace_usage.
        for entry in workspace.rglob("*"):
            if entry.is_symlink():
                if not entry.resolve().is_relative_to(workspace):
                    raise SandboxRejected("workspace_link_escape")
            elif entry.is_dir():
                blocks += 1
            elif entry.is_file():
                status = entry.stat()
                if status.st_nlink > 1:
                    raise SandboxRejected("workspace_hardlink_denied")
                blocks += (status.st_size + BLOCK_BYTES - 1) // BLOCK_BYTES
            name = folded_name(entry.name)
            if name in {".ssh", ".aws", ".credentials.json", "secrets"} or name.startswith(".env"):
                raise SandboxRejected("private_workspace_path")
        if blocks * BLOCK_BYTES > profile.workspace_bytes:
            raise SandboxRejected("workspace_quota_exceeded")
        if not argv or any("\x00" in arg for arg in argv) or sum(map(len, argv)) > 256_000:
            raise SandboxRejected("invalid_command")
        allowed_executables = {
            "/usr/local/bin/python",
            *(mount.destination for mount in self.mounts if mount.source.is_file()),
        }
        if argv[0] not in allowed_executables:
            raise SandboxRejected("unregistered_executable")
        return workspace

    def _image(self, reference: str) -> dict[str, Any]:
        return dict(json.loads(self._docker(["image", "inspect", reference]).stdout)[0])

    def _arguments(
        self,
        workspace: Path,
        argv: tuple[str, ...],
        profile: SandboxProfile,
        launch: SandboxLaunchReference,
        library: Path | None,
    ) -> list[str]:
        """How ``docker`` creates this container."""
        args = [
            "create",
            "--name",
            launch.name,
            "--label",
            "panestria.purpose=worker",
            "--label",
            f"panestria.attempt={launch.attempt_id}",
            "--label",
            f"panestria.launch={launch.launch_id}",
            "--label",
            f"panestria.profile={launch.profile_sha256}",
            "--pull",
            "never",
            "--network",
            "none",
            "--user",
            f"{profile.uid}:{profile.gid}",
            "--read-only",
            "--log-driver",
            "none",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges=true",
            "--memory",
            str(profile.memory_bytes),
            "--memory-swap",
            str(profile.memory_bytes),
            "--cpus",
            str(profile.cpu_nanos / 1_000_000_000),
            "--pids-limit",
            str(profile.pids),
            "--ulimit",
            "nofile=128:128",
            "--ulimit",
            "core=0:0",
            "--ulimit",
            f"fsize={profile.workspace_bytes}:{profile.workspace_bytes}",
            "--init",
            "--tmpfs",
            f"/tmp:rw,nosuid,nodev,size={profile.tmp_bytes},mode=1777",
            "--mount",
            f"type=bind,src={workspace},dst=/workspace" + (",readonly" if profile.workspace_readonly else ""),
            "--workdir",
            "/workspace",
            "--env",
            "HOME=/tmp/home",
            "--env",
            "PYTHONDONTWRITEBYTECODE=1",
            "--env",
            "PYTHONNOUSERSITE=1",
            "--entrypoint",
            "/usr/local/bin/python",
        ]
        for mount in self.mounts:
            args.extend(["--mount", f"type=bind,src={mount.source.resolve()},dst={mount.destination},readonly"])
        if library is not None:
            args.extend(["--mount", f"type=bind,src={library},dst={LIBRARY},readonly"])
        if profile.stdin_mode == "native-frame-v1":
            args.extend(["--interactive", "--attach", "stdin", "--attach", "stdout", "--attach", "stderr"])
        args.extend([profile.image, "-I", "/runtime/panestria-no-network.py", *argv])
        return args

    def _launch(self, launch: SandboxLaunchReference, arguments: list[str]) -> tuple[str, dict[str, Any]]:
        """Create the container, but do not start it. Returns its identity and what Docker says about it."""
        try:
            container_id = self._docker(arguments).stdout.strip()
            if re.fullmatch(r"[0-9a-f]{64}", container_id) is None:
                raise SandboxRejected("invalid_container_identity")
            effective = self._inspect(container_id)
            if not self._owned_launch(effective, container_id, launch):
                raise SandboxRejected("launch_identity_mismatch")
        except SandboxRejected:
            # Create can commit before its client loses the reply. The launch
            # nonce distinguishes this request even from the same attempt/name.
            observed = self.reconcile_launch(launch)
            raise SandboxLaunchUncertain(launch, observed) from None
        return container_id, effective

    @staticmethod
    def _owned_launch(actual: dict[str, Any], identifier: str, reference: SandboxLaunchReference) -> bool:
        try:
            labels = actual["Config"]["Labels"]
            return bool(
                actual["Id"] == identifier
                and actual["Name"] == "/" + reference.name
                and actual["Image"] == reference.image_id
                and labels["panestria.purpose"] == "worker"
                and labels["panestria.attempt"] == reference.attempt_id
                and labels["panestria.launch"] == reference.launch_id
                and labels["panestria.profile"] == reference.profile_sha256
            )
        except (KeyError, TypeError):
            return False

    def reconcile_launch(
        self, reference: SandboxLaunchReference, *, expected_container_id: str | None = None
    ) -> LaunchReconciliation:
        """Reinspect/remove only this nonce's exact owned resource; never start or retry.

        NOT_OBSERVED is an observation, not proof a delayed create cannot arrive.
        A durable caller must retain its launch intent before dispatch; this
        component alone cannot recover a killed controller's in-memory nonce.
        """
        if not isinstance(reference, SandboxLaunchReference):
            raise SandboxRejected("invalid_launch_reference")
        reference.validate()
        if expected_container_id is not None and (
            type(expected_container_id) is not str or re.fullmatch(r"[0-9a-f]{64}", expected_container_id) is None
        ):
            raise SandboxRejected("invalid_container_identity")
        try:
            matches = self._docker(
                ["ps", "--all", "--quiet", "--no-trunc", "--filter", "label=panestria.launch=" + reference.launch_id]
            ).stdout.splitlines()
            if not matches:
                return LaunchReconciliation("NOT_OBSERVED", None, "no_owned_container_observed")
            if len(matches) != 1 or re.fullmatch(r"[0-9a-f]{64}", matches[0]) is None:
                return LaunchReconciliation("UNCONFIRMED", None, "launch_candidates_unconfirmed")
            identifier = matches[0]
            if (expected_container_id is not None and identifier != expected_container_id) or not self._owned_launch(
                self._inspect(identifier), identifier, reference
            ):
                return LaunchReconciliation("UNCONFIRMED", None, "launch_identity_unconfirmed")
            self._docker(["rm", "--force", "--volumes", identifier])
            remains = self._docker(["ps", "--all", "--quiet", "--no-trunc", "--filter", "id=" + identifier]).stdout
            if remains.strip():
                return LaunchReconciliation("UNCONFIRMED", identifier, "launch_removal_unconfirmed")
            return LaunchReconciliation("REMOVED", identifier, "owned_container_removed")
        except (SandboxRejected, ValueError, TypeError, KeyError):
            return LaunchReconciliation("UNCONFIRMED", None, "launch_runtime_unconfirmed")

    def is_running(self, launch_id: str) -> bool:
        """Whether a container of this launch runs. Changes nothing."""
        label = "label=panestria.launch=" + launch_id
        found = self._docker(["ps", "--all", "--quiet", "--no-trunc", "--filter", label]).stdout.splitlines()
        return any(self._inspect(identifier)["State"]["Running"] for identifier in found)

    def _inspect(self, container_id: str) -> dict[str, Any]:
        try:
            inspected = json.loads(self._docker(["inspect", container_id]).stdout)
        except ValueError:
            raise SandboxRejected("invalid_runtime_inspection") from None
        if not isinstance(inspected, list) or len(inspected) != 1 or not isinstance(inspected[0], dict):
            raise SandboxRejected("invalid_runtime_inspection")
        return inspected[0]

    def _settle_killed_state(self, container_id: str, state: dict[str, Any]) -> dict[str, Any]:
        """Briefly reread stopped SIGKILL metadata; never infer OOM from exit137.

        A late explicit daemon OOM observation may refine a failed receipt. If
        it stays absent/unavailable, retain process_failed and the stopped state.
        This is read-only reconciliation, not another launch or cleanup attempt.
        """
        if int(state["ExitCode"]) != 137 or state["OOMKilled"]:
            return state
        # The daemon can record the OOM event after the exit event.
        deadline = time.monotonic() + sum(OOM_SETTLE_DELAYS) + 0.2
        for delay in OOM_SETTLE_DELAYS:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(delay, remaining))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                actual = json.loads(self._docker(["inspect", container_id], timeout=min(0.2, remaining)).stdout)
            except (SandboxRejected, ValueError):
                break
            if (
                not isinstance(actual, list)
                or len(actual) != 1
                or not isinstance(actual[0], dict)
                or actual[0].get("Id") != container_id
                or not isinstance(actual[0].get("State"), dict)
            ):
                raise SandboxRejected("exit_state_unconfirmed")
            observed = actual[0]["State"]
            if (
                observed.get("Running") is not False
                or observed.get("Status") != "exited"
                or type(observed.get("OOMKilled")) is not bool
                or observed.get("ExitCode") != 137
            ):
                raise SandboxRejected("exit_state_unconfirmed")
            state = observed
            if state["OOMKilled"]:
                break
        return state

    def _validate_effective(
        self,
        actual: dict[str, Any],
        image_id: str,
        workspace: Path,
        profile: SandboxProfile,
        attempt_id: str,
        library: Path | None = None,
    ) -> None:
        host, config = actual["HostConfig"], actual["Config"]
        expected_mounts = {
            ("/workspace", str(workspace), not profile.workspace_readonly),
            *((mount.destination, str(mount.source.resolve()), False) for mount in self.mounts),
            *([(LIBRARY, str(library), False)] if library is not None else []),
        }
        observed_mounts = {
            (entry["Destination"], entry["Source"], entry["RW"])
            for entry in actual["Mounts"]
            if entry["Type"] == "bind"
        }
        if (
            actual["Image"] != image_id
            or config.get("OpenStdin") is not (profile.stdin_mode == "native-frame-v1")
            or config.get("AttachStdin") is not (profile.stdin_mode == "native-frame-v1")
            or config.get("StdinOnce") is not (profile.stdin_mode == "native-frame-v1")
            or config.get("Tty") is not False
            or config.get("AttachStdout") is not True
            or config.get("AttachStderr") is not True
            or config["User"] != f"{profile.uid}:{profile.gid}"
            or host["Privileged"]
            or not host["ReadonlyRootfs"]
            or host["NetworkMode"] != "none"
            or host["Memory"] != profile.memory_bytes
            or host["MemorySwap"] != profile.memory_bytes
            or host["NanoCpus"] != profile.cpu_nanos
            or host["PidsLimit"] != profile.pids
            or host["CapAdd"]
            or set(host["CapDrop"] or []) != {"ALL"}
            or "no-new-privileges=true" not in host["SecurityOpt"]
            or not host["Init"]
            or config["Labels"].get("panestria.attempt") != attempt_id
            or observed_mounts != expected_mounts
            or host["LogConfig"]["Type"] != "none"
            or host.get("Devices")
            or host.get("DeviceRequests")
            or host.get("PidMode")
            or host.get("IpcMode") not in {"private", ""}
            or host.get("Binds")
        ):
            raise SandboxRejected("effective_profile_mismatch")
        inherited = [entry.split("=", 1)[0] for entry in config["Env"]]
        if any(
            name in inherited
            for name in (
                "OPENAI_API_KEY",
                "ANTHROPIC_API_KEY",
                "CLAUDE_CODE_OAUTH_TOKEN",
                "PANESTRIA_DATABASE_URL",
                "DOCKER_HOST",
            )
        ):
            raise SandboxRejected("credential_inheritance_denied")
        limits = {item.get("Name"): (item.get("Soft"), item.get("Hard")) for item in host.get("Ulimits") or []}
        if limits.get("fsize") != (profile.workspace_bytes, profile.workspace_bytes):
            raise SandboxRejected("effective_profile_mismatch")
        tmp = host["Tmpfs"].get("/tmp", "")
        if not all(option in tmp.split(",") for option in ("nosuid", "nodev", f"size={profile.tmp_bytes}")):
            raise SandboxRejected("effective_tmp_mismatch")
        if any(entry["Type"] == "volume" for entry in actual["Mounts"]):
            raise SandboxRejected("implicit_volume_denied")

    def _exited_within(self, container_id: str, start: float, end: float) -> bool:
        """Whether the daemon reports this worker exited by itself inside [start, end].

        Read once when the deadline passes, before any kill. FinishedAt is taken
        when the worker's process is reaped, so it can be late but never early;
        the local daemon and this runner share the host's wall clock. A running,
        unreadable or later exit keeps the deadline.
        """
        try:
            state = self._inspect(container_id)["State"]
            finished = datetime.fromisoformat(state["FinishedAt"])
        except (SandboxRejected, KeyError, TypeError, ValueError):
            return False
        return (
            state.get("Running") is False
            and state.get("Status") == "exited"
            and finished.tzinfo is not None
            and start <= finished.timestamp() <= end
        )

    def _execute(
        self,
        container_id: str,
        profile: SandboxProfile,
        config_hash: str,
        *,
        cancel: threading.Event | None = None,
        input_frame: bytes | None = None,
        workspace: Path | None = None,
    ) -> SandboxReceipt:
        started = time.monotonic()
        # The daemon timestamps exits in wall-clock time; keep the budget's span in it too.
        budget_start = time.time()
        # Not started at all: a container that has to stop while Docker starts it can end without a receipt.
        not_started = None
        if cancel is not None and cancel.is_set():
            not_started = "cancelled"
        elif workspace is not None and shutil.disk_usage(workspace).free < FREE_DISK_BYTES:
            not_started = "disk_space_low"
        if not_started is not None:
            return SandboxReceipt(container_id, profile.sha256(), config_hash, None, not_started, b"", 0, False)

        def over() -> bool:
            return (cancel is not None and cancel.is_set()) or time.monotonic() - started >= profile.wall_seconds

        attached = self._attach(container_id, with_input=input_frame is not None, over=over)
        watch: _WorkspaceWatch | None = None
        oom_watch: _CgroupOomWatch | None = None
        try:
            oom_watch = _CgroupOomWatch(container_id)
            if workspace is not None:
                watch = _WorkspaceWatch(workspace, profile.workspace_bytes, oom_watch.kill)
            reason, output = self._follow(
                container_id,
                profile,
                attached,
                started=started,
                budget_start=budget_start,
                cancel=cancel,
                input_frame=input_frame,
                watch=watch,
            )
            if watch is not None and watch.reason is not None and reason != "cancelled":
                reason = watch.reason  # What else was seen can be a result of stopping the worker.
            attached.close_input()
            state, delivered = self._settle(container_id, attached, reason)
            # The worker is stopped, so its cgroup and final count are settled.
            oom_watch.stop()
            if reason == "completed":
                state = self._settle_killed_state(container_id, state)
            exit_code = int(state["ExitCode"])
            if watch is not None and reason in {"completed", "deadline_exceeded", "output_limit"}:
                watch.stop()
                # A stopped worker's final tree decides; never report it completed.
                reason = watch.reason or ("workspace_quota_exceeded" if watch.room() < 0 else reason)
            # Either source is the kernel OOM killer acting in this container:
            # Docker relays the same counter, but can lose it on a fast exit.
            if state["OOMKilled"] or oom_watch.kills:
                reason = "memory_limit"
            elif reason == "completed" and exit_code != 0:
                reason = "process_failed"
            elif reason == "completed" and (not delivered or state.get("Status") != "exited"):
                reason = "attachment_failed"
            if reason == "attachment_failed":
                output = b""  # Failed attach diagnostics can contain host paths.
            return SandboxReceipt(
                container_id,
                profile.sha256(),
                config_hash,
                exit_code,
                reason,
                output,
                time.monotonic() - started,
                bool(state["OOMKilled"]),
                oom_watch.kills,
            )
        finally:
            if watch is not None:
                watch.stop()
            if oom_watch is not None:
                oom_watch.stop()
            attached.close()

    def _attach(self, container_id: str, *, with_input: bool, over: Callable[[], bool]) -> _Attachment:
        """Start the container, connected to its output and, if it gets any, its input. Not if the run is ``over``."""
        if self._socket is None:
            return _ProgramAttachment(container_id, with_input=with_input)
        try:
            return SocketAttachment(self._socket, container_id, with_input=with_input, over=over)
        except (OSError, RuntimeError):  # Also if the computer has no thread left for it.
            raise SandboxRejected("container_runtime_unavailable") from None

    def _follow(
        self,
        container_id: str,
        profile: SandboxProfile,
        attached: _Attachment,
        *,
        started: float,
        budget_start: float,
        cancel: threading.Event | None,
        input_frame: bytes | None,
        watch: _WorkspaceWatch | None,
    ) -> tuple[str, bytes]:
        """Pass input and output on until the worker has stopped, or has to. Returns why, and what it wrote."""
        output = bytearray()
        pending = memoryview(input_frame if input_frame is not None else b"")
        output_open = True
        late_output_until: float | None = None
        pause = 0.005
        selector = selectors.DefaultSelector()

        def close_input() -> None:
            if attached.input is not None:
                selector.unregister(attached.input)
                attached.close_input()

        try:
            os.set_blocking(attached.output.fileno(), False)
            selector.register(attached.output, selectors.EVENT_READ, "output")
            if attached.input is not None:
                os.set_blocking(attached.input.fileno(), False)
                selector.register(attached.input, selectors.EVENT_WRITE, "input")
            while True:
                if cancel is not None and cancel.is_set():
                    return "cancelled", bytes(output)
                if watch is not None and watch.reason is not None:
                    return watch.reason, bytes(output)
                remaining = profile.wall_seconds - (time.monotonic() - started)
                if remaining <= 0 and late_output_until is None:
                    if not self._exited_within(container_id, budget_start, budget_start + profile.wall_seconds):
                        return "deadline_exceeded", bytes(output)
                    # The worker exited on its own within its budget; only its
                    # attach EOF is late. Read the rest of its output, bounded,
                    # so its own exit decides the receipt, not an unenforced deadline.
                    late_output_until = time.monotonic() + LATE_OUTPUT_SECONDS
                if late_output_until is not None:
                    remaining = late_output_until - time.monotonic()
                    if remaining <= 0:
                        return "deadline_exceeded", bytes(output)
                for key, _ in selector.select(min(0.1, remaining)):
                    if key.data == "input":
                        try:
                            count = attached.write(pending[:16_384])
                        except BlockingIOError:
                            continue
                        except (BrokenPipeError, ConnectionResetError):
                            count = 0
                        if count <= 0:
                            return "input_incomplete", bytes(output)
                        pending = pending[count:]
                        if not pending:
                            close_input()  # EOF after the last queued byte.
                        continue
                    chunk = attached.read()
                    if chunk is not None:
                        capacity = profile.output_bytes - len(output)
                        output.extend(chunk[: max(0, capacity)])
                        if len(chunk) > capacity:
                            return "output_limit", bytes(output)
                    else:
                        selector.unregister(attached.output)
                        output_open = False
                if not output_open:
                    # An attachment EOF does not prove the worker has exited.
                    # Continue checking cancellation/deadline until its state is
                    # stopped; otherwise a worker can close output and linger.
                    stopped = not self._inspect(container_id)["State"]["Running"]
                    if not stopped and attached.ended():
                        # The worker may have exited after the running
                        # observation above and before the attach-client poll.
                        # Reinspect after observing client exit; never promote
                        # that exit alone into a successful worker result.
                        if self._inspect(container_id)["State"]["Running"]:
                            return "attachment_failed", bytes(output)
                        stopped = True
                    if stopped:
                        return "input_incomplete" if pending else "completed", bytes(output)
                    time.sleep(min(pause, max(0, remaining)))
                    pause = min(2 * pause, 0.05)  # Usually it stops within milliseconds.
        finally:
            selector.close()

    def _settle(self, container_id: str, attached: _Attachment, reason: str) -> tuple[dict[str, Any], bool]:
        """Stop the worker unless it is done. Returns its final state, and whether the attachment confirms it."""
        if reason != "completed":
            attached.drain()
            for _ in range(2):  # Docker may still be starting the worker at the first look, and then nothing is killed.
                self._kill(container_id)
                if not self._inspect(container_id)["State"]["Running"]:
                    break
            else:
                raise SandboxRejected("termination_unconfirmed")
            # Buffered attachment output can block docker after the container exits.
            # Stop only this attach client after proving the worker is stopped.
            attached.stop()
        code = attached.exit_code()
        state = self._inspect(container_id)["State"]
        if state["Running"] and reason != "completed":
            # Docker was still starting the worker at both looks above.
            self._kill(container_id)
            state = self._inspect(container_id)["State"]
        if state["Running"]:
            raise SandboxRejected("termination_unconfirmed")
        return state, code == state["ExitCode"]

    def _kill(self, container_id: str) -> None:
        if self._inspect(container_id)["State"]["Running"]:
            try:
                self._docker(["kill", container_id])
            except SandboxRejected:
                if self._inspect(container_id)["State"]["Running"]:
                    raise
