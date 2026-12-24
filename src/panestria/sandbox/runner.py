"""Create, inspect, then run one secret-free container. Cleanup uses its exact ID."""

from __future__ import annotations

import hashlib
import json
import os
import re
import select
import selectors
import subprocess
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

from panestria.contracts.private_paths import folded_name
from panestria.sandbox.compiled import LIBRARY, compiled_library
from panestria.sandbox.native_tool_input import MAX_FRAME_BYTES
from panestria.sandbox.profiles import ReadOnlyMount, SandboxProfile, SandboxRejected

# A late daemon OOM report after a SIGKILL exit (code 137) is reread at most
# four times, backing off so the reads span 1.3 s instead of a quarter second.
OOM_SETTLE_DELAYS = (0.1, 0.2, 0.4, 0.6)
# Entries a writable workspace may hold; also bounds the cost of one usage scan.
MAX_WORKSPACE_ENTRIES = 500_000
# The host's cgroup v2 mount, where the kernel counts each worker's OOM kills.
CGROUP_ROOT = Path("/sys/fs/cgroup")
# After the deadline, how long the runner still reads a worker that the daemon
# reports exited within its budget; under host load the attach EOF trailed the
# exit by up to 2.4 s. Output still open after this ends as deadline_exceeded.
LATE_OUTPUT_SECONDS = 5.0


def workspace_usage(root: Path) -> int | None:
    """Apparent bytes of regular files under ``root``, without following links.

    Returns None when the tree cannot be fully measured (an unreadable
    directory or more than ``MAX_WORKSPACE_ENTRIES`` entries). Callers treat
    an unmeasured workspace as over quota.
    """
    total = entries = 0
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
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except FileNotFoundError:
                        continue  # Removed during the scan.
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            return None
    return total


class _WorkspaceWatch:
    """Poll a writable workspace's size off the output loop; flag once over quota.

    This is a watchdog, not a filesystem quota: a writer overshoots by its
    throughput over one scan interval plus kill latency (hundreds of MiB on a
    fast disk). The interval grows with scan cost; the per-file size limit
    bounds any single file, and the runner rescans once after the worker stops.
    A hard cap needs a quota-capable filesystem for the workspace root.
    """

    def __init__(self, root: Path, limit: int) -> None:
        self.root, self.limit = root, limit
        self.exceeded, self._stop = threading.Event(), threading.Event()
        self._thread = threading.Thread(target=self._run, name="panestria-workspace-watch", daemon=True)
        self._thread.start()

    def over(self) -> bool:
        usage = workspace_usage(self.root)
        return usage is None or usage > self.limit

    def _run(self) -> None:
        while not self._stop.is_set():
            began = time.monotonic()
            if self.over():
                self.exceeded.set()
                return
            self._stop.wait(max(0.25, 4 * (time.monotonic() - began)))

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
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="panestria-oom-watch", daemon=True)
        self._thread.start()

    def _open_under(self, parents: Iterable[str]) -> int | None:
        for parent in parents:
            for name in self._names:
                try:
                    descriptor = os.open(f"{CGROUP_ROOT}/{parent}/{name}/memory.events", os.O_RDONLY | os.O_CLOEXEC)
                except OSError:
                    continue
                if os.fstat(descriptor).st_uid not in (0, os.geteuid()):
                    os.close(descriptor)  # Not made by Docker.
                    continue
                if parent not in self._parents:
                    _CgroupOomWatch._parents = (parent, *self._DEFAULT_PARENTS)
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

    def _docker(self, args: list[str], *, timeout: float = 30) -> subprocess.CompletedProcess[str]:
        try:
            result = subprocess.run(["docker", *args], text=True, capture_output=True, timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired):
            raise SandboxRejected("container_runtime_unavailable") from None
        if result.returncode != 0:
            # Docker diagnostics may contain host paths; do not echo them to clients.
            raise SandboxRejected("container_operation_failed")
        return result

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
        usage = 0
        for entry in workspace.rglob("*"):
            if entry.is_symlink():
                if not entry.resolve().is_relative_to(workspace):
                    raise SandboxRejected("workspace_link_escape")
            elif entry.is_file():
                status = entry.stat()
                if status.st_nlink > 1:
                    raise SandboxRejected("workspace_hardlink_denied")
                usage += status.st_size
            name = folded_name(entry.name)
            if name in {".ssh", ".aws", ".credentials.json", "secrets"} or name.startswith(".env"):
                raise SandboxRejected("private_workspace_path")
        if usage > profile.workspace_bytes:
            raise SandboxRejected("workspace_quota_exceeded")
        if not argv or any("\x00" in arg for arg in argv) or sum(map(len, argv)) > 256_000:
            raise SandboxRejected("invalid_command")
        allowed_executables = {
            "/usr/local/bin/python",
            *(mount.destination for mount in self.mounts if mount.source.is_file()),
        }
        if argv[0] not in allowed_executables:
            raise SandboxRejected("unregistered_executable")
        identity = UUID(attempt_id) if attempt_id else uuid4()
        name = f"panestria-worker-{identity.hex}"
        image = json.loads(self._docker(["image", "inspect", profile.image]).stdout)[0]
        image_id = str(image["Id"])
        launch = SandboxLaunchReference(str(identity), str(uuid4()), profile.sha256(), image_id)
        launch.validate()
        if cancel is not None and cancel.is_set():
            raise SandboxRejected("cancelled_before_start")
        args = [
            "create",
            "--name",
            name,
            "--label",
            "panestria.purpose=worker",
            "--label",
            f"panestria.attempt={identity}",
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
        library = compiled_library(profile.image)
        if library is not None:
            args.extend(["--mount", f"type=bind,src={library},dst={LIBRARY},readonly"])
        if profile.stdin_mode == "native-frame-v1":
            args.extend(["--interactive", "--attach", "stdin", "--attach", "stdout", "--attach", "stderr"])
        args.extend([profile.image, "-I", "/runtime/panestria-no-network.py", *argv])
        if self._on_launch is not None:
            try:
                self._on_launch(launch, profile)  # Must commit before returning.
            except Exception:
                raise SandboxRejected("launch_intent_unconfirmed") from None
        if cancel is not None and cancel.is_set():
            raise SandboxRejected("cancelled_before_start")
        try:
            container_id = self._docker(args).stdout.strip()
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
        try:
            self._validate_effective(effective, image_id, workspace, profile, str(identity), library)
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
        budget_end = budget_start + profile.wall_seconds
        if cancel is not None and cancel.is_set():
            return SandboxReceipt(
                container_id,
                profile.sha256(),
                config_hash,
                None,
                "cancelled",
                b"",
                0,
                False,
            )
        args = ["docker", "start", "--attach"]
        if input_frame is not None:
            args.append("--interactive")
        process = subprocess.Popen(
            [*args, container_id],
            stdin=subprocess.PIPE if input_frame is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        assert process.stdout is not None
        output = bytearray()
        reason = "completed"
        selector = selectors.DefaultSelector()
        pending = memoryview(input_frame if input_frame is not None else b"")
        input_open = process.stdin is not None
        output_open = True
        late_output_until: float | None = None
        watch: _WorkspaceWatch | None = None
        oom_watch: _CgroupOomWatch | None = None

        def close_input() -> None:
            nonlocal input_open
            if input_open:
                assert process.stdin is not None
                try:
                    selector.unregister(process.stdin)
                except KeyError:
                    pass  # Setup failed before stdin registration.
                # os.write bypasses the buffered file object, so close cannot
                # flush blocked payload bytes or need a writer thread.
                process.stdin.close()
                input_open = False

        try:
            if workspace is not None:
                watch = _WorkspaceWatch(workspace, profile.workspace_bytes)
            oom_watch = _CgroupOomWatch(container_id)
            os.set_blocking(process.stdout.fileno(), False)
            selector.register(process.stdout, selectors.EVENT_READ, "output")
            if process.stdin is not None:
                os.set_blocking(process.stdin.fileno(), False)
                selector.register(process.stdin, selectors.EVENT_WRITE, "input")
            while True:
                if cancel is not None and cancel.is_set():
                    reason = "cancelled"
                    break
                if watch is not None and watch.exceeded.is_set():
                    reason = "workspace_quota_exceeded"
                    break
                remaining = profile.wall_seconds - (time.monotonic() - started)
                if remaining <= 0 and late_output_until is None:
                    if not self._exited_within(container_id, budget_start, budget_end):
                        reason = "deadline_exceeded"
                        break
                    # The worker exited on its own within its budget; only its
                    # attach EOF is late. Read the rest of its output, bounded,
                    # so its own exit decides the receipt, not an unenforced deadline.
                    late_output_until = time.monotonic() + LATE_OUTPUT_SECONDS
                if late_output_until is not None:
                    remaining = late_output_until - time.monotonic()
                    if remaining <= 0:
                        reason = "deadline_exceeded"
                        break
                events = selector.select(min(0.1, remaining))
                for key, _ in events:
                    if key.data == "input":
                        try:
                            count = os.write(key.fd, pending[:16_384])
                        except BlockingIOError:
                            continue
                        except BrokenPipeError:
                            reason = "input_incomplete"
                            close_input()
                            break
                        if count <= 0:
                            reason = "input_incomplete"
                            close_input()
                            break
                        pending = pending[count:]
                        if not pending:
                            close_input()  # EOF after the last queued byte.
                        continue
                    chunk = os.read(key.fd, 16_384)
                    if chunk:
                        capacity = profile.output_bytes - len(output)
                        output.extend(chunk[: max(0, capacity)])
                        if len(chunk) > capacity:
                            reason = "output_limit"
                            break
                    else:
                        selector.unregister(process.stdout)
                        output_open = False
                if reason != "completed":
                    break
                if not output_open:
                    # An attachment EOF does not prove the worker has exited.
                    # Continue checking cancellation/deadline until its state is
                    # stopped; otherwise a worker can close output and linger.
                    if not self._inspect(container_id)["State"]["Running"]:
                        if pending:
                            reason = "input_incomplete"
                        break
                    if process.poll() is not None:
                        # The worker may have exited after the running
                        # observation above and before the attach-client poll.
                        # Reinspect after observing client exit; never promote
                        # that exit alone into a successful worker result.
                        if self._inspect(container_id)["State"]["Running"]:
                            reason = "attachment_failed"
                        elif pending:
                            reason = "input_incomplete"
                        break
                    time.sleep(min(0.05, max(0, remaining)))
            close_input()
            if reason != "completed" and self._inspect(container_id)["State"]["Running"]:
                try:
                    self._docker(["kill", container_id])
                except SandboxRejected:
                    if self._inspect(container_id)["State"]["Running"]:
                        raise

            if reason != "completed":
                stopped = self._inspect(container_id)["State"]
                if stopped["Running"]:
                    raise SandboxRejected("termination_unconfirmed")
                # Buffered attachment output can block docker after the container exits.
                # Stop only this attach client after proving the worker is stopped.
                if process.poll() is None:
                    process.kill()
            process.wait(timeout=5)
            state = self._inspect(container_id)["State"]
            if state["Running"]:
                raise SandboxRejected("termination_unconfirmed")
            # The worker is stopped, so its cgroup and final count are settled.
            oom_watch.stop()
            if reason == "completed":
                state = self._settle_killed_state(container_id, state)
            exit_code = int(state["ExitCode"])
            if watch is not None and reason in {"completed", "deadline_exceeded", "output_limit"}:
                watch.stop()
                if watch.exceeded.is_set() or watch.over():
                    # A stopped worker's final tree decides; never report it completed.
                    reason = "workspace_quota_exceeded"
            # Either source is the kernel OOM killer acting in this container:
            # Docker relays the same counter, but can lose it on a fast exit.
            if state["OOMKilled"] or oom_watch.kills:
                reason = "memory_limit"
            elif reason == "completed" and exit_code != 0:
                reason = "process_failed"
            elif reason == "completed" and (process.returncode != 0 or state.get("Status") != "exited"):
                reason = "attachment_failed"
            if reason == "attachment_failed":
                output.clear()  # Failed attach diagnostics can contain host paths.
            return SandboxReceipt(
                container_id,
                profile.sha256(),
                config_hash,
                exit_code,
                reason,
                bytes(output),
                time.monotonic() - started,
                bool(state["OOMKilled"]),
                oom_watch.kills,
            )
        finally:
            if watch is not None:
                watch.stop()
            if oom_watch is not None:
                oom_watch.stop()
            close_input()
            selector.close()
            process.stdout.close()
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
