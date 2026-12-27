"""Starts the programs of agent threads, each in a container of its own (ADR 0010). Nothing else in Panestria does.

The table `AGENTS` has what differs between the vendors. What a container is stands in `sandbox/agent_container.py`.
"""

from __future__ import annotations

import hashlib
import os
import pwd
import shutil
import stat
import sys
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

import panestria
from panestria import failure_log, installation
from panestria.brokers.harness.codex_threads import CODEX_VERSION, AgentLaunch, CodexThread
from panestria.contracts.threads import AgentKind
from panestria.execution.agent_copies import Project, ProjectCopies
from panestria.execution.fleet import AgentProgram
from panestria.fsutil import LocalStateUnavailable, private_dir
from panestria.kernel.errors import KernelDenied
from panestria.kernel.threads import ThreadRun
from panestria.sandbox import agent_container
from panestria.sandbox.agent_container import LIMITS, PROGRAMS, STATE, AgentBox, AgentLimits, RunName
from panestria.sandbox.egress import HOSTS, THREAD, EgressGateway
from panestria.sandbox.profiles import SandboxRejected

# Where the owner's own programs of the vendors keep their sign-ins, and the settings that move them.
_OF_THE_OWNER = (".codex", ".claude", ".cursor")
_MOVED = ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "CURSOR_CONFIG_DIR")
_SIGN_IN_BYTES = 64 * 1024  # One of Codex has about one kilobyte.


@dataclass(frozen=True)
class AgentPin:
    """The one version of a vendor's program that was tested, and what it needs."""

    version: str
    files: Mapping[str, str]  # Their names, and the SHA-256 of each.
    adapter: Callable[[AgentLaunch], AgentProgram]
    argv: tuple[str, ...]
    hosts: frozenset[str]
    env: Mapping[str, str] = field(default_factory=dict)
    # Two names in the folder of its state. Nothing else there outlives a run, so whatever an allowed command writes,
    # the next run starts with the settings of this table and of the adapter.
    conversation: str = "sessions"  # The folder that a thread is continued from. Each thread has its own.
    sign_in: str = ""  # The file that all threads share, because its refresh token counts only once.


AGENTS: Mapping[AgentKind, AgentPin] = {
    "codex": AgentPin(
        version=CODEX_VERSION,
        files={"codex": "399ff69c431c066e40de318fba45c2b07f45a76b19939d247ee4828fc70c4215"},  # Linux on x86-64.
        adapter=CodexThread,
        # Without that setting, it loads plugins from its vendor by itself, before anybody opens a thread.
        argv=(f"{PROGRAMS}/codex", "-c", "features.plugins=false", "app-server"),
        hosts=HOSTS["codex"],
        env={"CODEX_HOME": STATE},
        sign_in="auth.json",
    ),
}


class ContainerLauncher:
    """The `Launcher` of the product.

    `root` is a private folder of Panestria: the programs, the sign-in of each vendor, the conversation of each thread,
    and the sockets of the gates.
    `copies` has the copy of the project that a run works on. `private` is what no agent may see besides the places that
    are known here: the folders of this installation's settings and data, if they are not at their usual place.
    """

    def __init__(
        self,
        root: Path,
        project_id: str,
        copies: ProjectCopies,
        *,
        private: Sequence[Path] = (),
        agents: Mapping[AgentKind, AgentPin] = AGENTS,
        limits: AgentLimits = LIMITS,
    ) -> None:
        self._root, self._project_id, self._copies = root, project_id, copies
        self._agents, self._limits = agents, limits
        self._private = (root, *private)
        self._lock = threading.Lock()
        self._gates: dict[str, EgressGateway] = {}
        self._known: dict[str, tuple[int, ...]] = {}  # The programs whose hash was right, and what they looked like.

    def version(self, agent: AgentKind) -> str:
        pin = self._pin(agent)
        self._programs(pin)
        try:
            present = agent_container.image_is_here()
        except SandboxRejected:
            raise KernelDenied("agent_docker_unavailable") from None
        if not present:
            raise KernelDenied("agent_image_missing")
        return pin.version

    def project(self, folder: str) -> Project:
        return self._copies.project(folder)

    def launch(self, run: ThreadRun, agent: AgentKind) -> AgentProgram:
        self.version(agent)
        pin, name = self._pin(agent), self._name(run)
        try:
            kept = {pin.conversation: private_dir(self._root / "threads" / str(UUID(run.thread_id)))}
            private_dir(self._root / "gates")
            if pin.sign_in:
                kept[pin.sign_in] = private_dir(self._root / "sign-in" / agent) / pin.sign_in
        except (LocalStateUnavailable, OSError):
            raise KernelDenied("agent_state_not_private") from None
        project = self._project(run)
        if pin.sign_in:
            _check_sign_in(kept[pin.sign_in])
        try:
            gate = self._open_gate(name, pin)
            box = AgentBox(
                name=name,
                argv=pin.argv,
                env=pin.env,
                programs=self._programs(pin),
                kept=kept,
                project=project,
                gate=gate.path.parent,
                hosts=gate.server.allowed_hosts,
                limits=self._limits,
            )
            argv, env = agent_container.client(agent_container.create(box))
            return pin.adapter(AgentLaunch(argv, project, env, ended=lambda: self.gone(run)))
        except BaseException as error:
            self.gone(run)
            if isinstance(error, SandboxRejected):
                # The cause names settings of Docker, never their values.
                failure_log.report("agent_container_refused", error, run=name.run, cause=str(error))
                if str(error) == "container_runtime_unavailable":  # Its program is missing, or it does not answer.
                    raise KernelDenied("agent_docker_unavailable") from None
                raise KernelDenied("agent_container_refused") from None
            raise

    def gone(self, run: ThreadRun) -> bool:
        """Ends what is left of this run: the container, and then its gate."""
        name = self._name(run)
        if not agent_container.remove(name):
            return False
        folder = self._root / "gates" / _short(name)
        with self._lock:  # Somebody else can ask at the same time, and must not hear yes before the gate is closed.
            try:
                if (gate := self._gates.pop(name.run, None)) is not None:
                    gate.__exit__()
                elif folder.exists():  # The server that opened it was killed.
                    (folder / "connect.sock").unlink(missing_ok=True)
                    folder.rmdir()
            except OSError:
                return False
        return True

    def keep_programs(self, agent: AgentKind, installed: Path) -> None:
        """Copy what the owner has installed in this folder. Only the copy is ever used, so the copy is checked."""
        folder = private_dir(self._root / "programs")
        for name, sha256 in self._pin(agent).files.items():
            with tempfile.TemporaryDirectory(dir=folder) as new:
                copy = Path(new, name)
                shutil.copyfile(installed / name, copy)
                copy.chmod(0o500)
                if _sha256(copy) != sha256:
                    raise KernelDenied("agent_program_not_tested")
                copy.rename(folder / sha256)

    def _pin(self, agent: AgentKind) -> AgentPin:
        pin = self._agents.get(agent)
        if pin is None:
            raise KernelDenied("agent_not_supported")
        return pin

    def _programs(self, pin: AgentPin) -> dict[str, Path]:
        """The copies with the pinned hashes. Each is read once, and again when anything about the file has changed."""
        paths = {name: self._root / "programs" / sha256 for name, sha256 in pin.files.items()}
        for path in paths.values():
            try:
                info = path.lstat()
                looks = (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                if self._known.get(path.name) != looks:
                    if not stat.S_ISREG(info.st_mode) or _sha256(path) != path.name:
                        raise KernelDenied("agent_program_missing")
                    self._known[path.name] = looks
            except OSError:
                raise KernelDenied("agent_program_missing") from None
        return paths

    def _open_gate(self, name: RunName, pin: AgentPin) -> EgressGateway:
        try:
            gate = EgressGateway(self._root / "gates" / _short(name), pin.hosts, THREAD).__enter__()
        except OSError as error:  # The path has no room for a socket, or the disk is full.
            cause = error.strerror or "the path of its socket is too long"
            failure_log.report("agent_gate_failed", error, run=name.run, cause=cause)
            raise KernelDenied("agent_gate_unavailable") from None
        with self._lock:
            self._gates[name.run] = gate
        return gate

    def _name(self, run: ThreadRun) -> RunName:
        return RunName(self._project_id, run.thread_id, run.number)

    def _project(self, run: ThreadRun) -> Path:
        """The folder that this run may write. Refused if it could show or change anything else of the owner."""
        folder = self._copies.folder_of(run)
        homes = {Path(pwd.getpwuid(os.getuid()).pw_dir).resolve(), Path.home().resolve()}
        private = [*self._private, installation.folder(), *agent_container.TAKEN]
        private += [Path(panestria.__file__).parent, Path(sys.prefix)]  # This program runs outside of any container.
        private += [home / name for home in homes for name in _OF_THE_OWNER]
        private += [Path(os.environ[name]) for name in _MOVED if os.environ.get(name)]
        private = [path.resolve() for path in private]
        try:
            info = folder.lstat()
            allowed = (
                os.path.realpath(folder) == str(folder)
                and "," not in str(folder)  # Docker would read an option after it.
                and stat.S_ISDIR(info.st_mode)
                and info.st_uid == os.getuid()
                and not any(home.is_relative_to(folder) for home in homes)
                # Hidden folders of a home hold keys and sign-ins: .ssh, .codex, .claude, .cursor, .config and more.
                and not any(_first_below(home, folder).startswith(".") for home in homes)
                and not any(path.is_relative_to(folder) or folder.is_relative_to(path) for path in private)
            )
        except OSError:
            allowed = False
        if not allowed:
            raise KernelDenied("agent_folder_refused")
        return folder


def _check_sign_in(path: Path) -> None:
    """Every thread can write in this file, but not put another one in its place. It is looked at, and never read."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise KernelDenied("agent_sign_in_missing") from None
    if (
        not stat.S_ISREG(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_uid != os.getuid()
        or info.st_nlink != 1  # A second name would be the sign-in of something else.
        or not 0 < info.st_size <= _SIGN_IN_BYTES
    ):
        raise KernelDenied("agent_sign_in_damaged")


def _first_below(home: Path, folder: Path) -> str:
    return folder.relative_to(home).parts[0] if folder.is_relative_to(home) and folder != home else ""


def _short(name: RunName) -> str:
    """The path of a socket has room for 107 bytes."""
    return hashlib.sha256(name.run.encode()).hexdigest()[:16]


def _sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()
