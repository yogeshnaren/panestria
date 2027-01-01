"""Starts the programs of agents, each in a container of its own (ADR 0010): for a thread here, for a sign-in in
`agent_sign_in.py`. Nothing else in Panestria does.

The table `AGENTS` has what differs between the vendors. What a container is stands in `sandbox/agent_container.py`.
"""

from __future__ import annotations

import hashlib
import os
import pwd
import stat
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from uuid import UUID

import panestria
from panestria import failure_log, installation
from panestria.brokers.harness.codex_sign_in import CodexSignIn
from panestria.brokers.harness.codex_threads import CODEX_VERSION, AgentLaunch, CodexThread
from panestria.contracts.threads import AgentKind, Changes, TakenChanges
from panestria.execution.agent_copies import Project, ProjectCopies, delete_whole
from panestria.execution.agent_programs import AgentPrograms
from panestria.execution.agent_results import AgentResults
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
ROOT_FOLDER = "agents"  # In the folder of an installation. The launcher gets it as `root`.
COPIES_FOLDER = "agent-copies"  # Beside it, and nothing else is in there.
PROGRAMS_FOLDER, SIGN_IN_FOLDER = "programs", "sign-in"  # Below it.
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
    signs_in: Callable[[AgentLaunch], CodexSignIn] | None = None  # It makes that file.


AGENTS: Mapping[AgentKind, AgentPin] = {
    "codex": AgentPin(
        version=CODEX_VERSION,
        files={  # Linux on x86-64.
            "codex": "399ff69c431c066e40de318fba45c2b07f45a76b19939d247ee4828fc70c4215",
            "codex-code-mode-host": "8724d73ec190536233ab4628d24a071bfbcf27e5124f08fe35129f26fe48b916",
        },
        adapter=CodexThread,
        # Without that setting, it loads plugins from its vendor by itself, before anybody opens a thread.
        argv=(f"{PROGRAMS}/codex", "-c", "features.plugins=false", "app-server"),
        hosts=HOSTS["codex"],
        env={"CODEX_HOME": STATE},
        sign_in="auth.json",
        signs_in=CodexSignIn,
    ),
}


class AgentContainers:
    """Starts and ends the programs of the vendors.

    `root` is a private folder of Panestria: the programs, the sign-in of each vendor, the conversation of each thread,
    and the sockets of the gates.
    """

    def __init__(
        self, root: Path, *, agents: Mapping[AgentKind, AgentPin] = AGENTS, limits: AgentLimits = LIMITS
    ) -> None:
        self._root, self._agents, self._limits = root, agents, limits
        self._programs = AgentPrograms(root / PROGRAMS_FOLDER)
        self._lock = threading.Lock()
        self._gates: dict[str, EgressGateway] = {}

    def version(self, agent: AgentKind) -> str:
        pin = self._pin(agent)
        self._programs.paths(pin.files)
        try:
            present = agent_container.image_is_here()
        except SandboxRejected:
            raise KernelDenied("agent_docker_unavailable") from None
        if not present:
            raise KernelDenied("agent_image_missing")
        return pin.version

    def _pin(self, agent: AgentKind) -> AgentPin:
        pin = self._agents.get(agent)
        if pin is None:
            raise KernelDenied("agent_not_supported")
        return pin

    def _start[Program](
        self,
        name: RunName,
        pin: AgentPin,
        kept: Mapping[str, Path],
        project: Path,
        adapter: Callable[[AgentLaunch], Program],
    ) -> Program:
        try:
            gate = self._open_gate(name, pin)
            box = AgentBox(
                name=name,
                argv=pin.argv,
                env=pin.env,
                programs=self._programs.paths(pin.files),
                kept=kept,
                project=project,
                gate=gate.path.parent,
                hosts=gate.server.allowed_hosts,
                limits=self._limits,
            )
            argv, env = agent_container.client(agent_container.create(box))
            return adapter(AgentLaunch(argv, project, env, ended=lambda: self._end(name)))
        except BaseException as error:
            self._end(name)
            if isinstance(error, SandboxRejected):
                # The cause names settings of Docker, never their values.
                failure_log.report("agent_container_refused", error, run=name.run, cause=str(error))
                if str(error) == "container_runtime_unavailable":  # Its program is missing, or it does not answer.
                    raise KernelDenied("agent_docker_unavailable") from None
                raise KernelDenied("agent_container_refused") from None
            raise

    def _end(self, name: RunName) -> bool:
        """Ends what is left of this run: the container, and then its gate."""
        if not agent_container.remove(name):
            return False
        folder = self._root / "gates" / _short(name)
        with self._lock:  # Somebody else can ask at the same time, and must not hear yes before the gate is closed.
            try:
                if (gate := self._gates.pop(name.run, None)) is not None:
                    gate.__exit__()
                elif folder.exists():  # The process that opened it was killed.
                    (folder / "connect.sock").unlink(missing_ok=True)
                    folder.rmdir()
            except OSError:
                return False
        return True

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


class ContainerLauncher(AgentContainers):
    """The `Launcher` of the product. `root` is the one of `AgentContainers`.

    `copies` has the copy of the project that a run works on. `private` is what no agent may see besides the places that
    are known here: the files and folders of this installation's settings and data, wherever they are.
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
        super().__init__(root, agents=agents, limits=limits)
        self._project_id, self._copies, self._results = project_id, copies, AgentResults(copies)
        self._private = private

    @classmethod
    def of_this_installation(cls, project_id: str, *private: Path) -> ContainerLauncher:
        home = installation.folder().resolve()
        return cls(home / ROOT_FOLDER, project_id, ProjectCopies(home / COPIES_FOLDER), private=private)

    def version(self, agent: AgentKind) -> str:
        """The owner hears what is missing before they write, and not when the thread starts."""
        pin = self._pin(agent)
        if not self._may_be_seen(self._copies.root / "of-a-thread" / "project", copy=True):
            raise KernelDenied("agent_folder_refused")  # No thread could work where this installation lies.
        version = super().version(agent)
        if pin.sign_in:
            check_sign_in(self._root / SIGN_IN_FOLDER / agent / pin.sign_in)
        return version

    def project(self, folder: str) -> Project:
        return self._copies.project(folder)

    def launch(self, run: ThreadRun, agent: AgentKind) -> AgentProgram:
        self.version(agent)
        pin, name = self._pin(agent), self._name(run)
        try:
            kept = {pin.conversation: private_dir(self._conversation(run.thread_id))}
            private_dir(self._root / "gates")
            if pin.sign_in:
                kept[pin.sign_in] = private_dir(self._root / SIGN_IN_FOLDER / agent) / pin.sign_in
        except (LocalStateUnavailable, OSError):
            raise KernelDenied("agent_state_not_private") from None
        project = self._project(run)
        if pin.sign_in:
            check_sign_in(kept[pin.sign_in])
        return self._start(name, pin, kept, project, pin.adapter)

    def gone(self, run: ThreadRun) -> bool:
        return self._end(self._name(run))

    def files(self, thread_id: str) -> Literal["HERE", "PART"] | None:
        kept, whole = self._conversation(thread_id), str(UUID(thread_id))
        try:
            parts = self._copies.parts(thread_id)
            if any(path.name == whole for path in parts):
                return "HERE"
            # A start that failed leaves an empty folder, which counts as nothing.
            return "PART" if parts or (kept.is_dir() and any(kept.iterdir())) else None
        except OSError:
            return "HERE"  # Who cannot look does not say that it is gone.

    def delete_files(self, thread_id: str) -> None:
        try:
            self._copies.delete(thread_id)  # First. Without its conversation, a copy could not be told from a new one.
            with suppress(FileNotFoundError):
                delete_whole(self._conversation(thread_id))
        except OSError as error:
            failure_log.report("agent_files_not_deleted", error, thread=str(UUID(thread_id)))
            raise KernelDenied("agent_files_not_deleted") from None

    def changes(self, thread_id: str, folder: str) -> Changes:
        return self._results.changes(thread_id, folder)

    def take_changes(self, thread_id: str, folder: str, tree: str, message: str) -> TakenChanges:
        return self._results.take(thread_id, folder, tree, message)

    def _conversation(self, thread_id: str) -> Path:
        """What the vendor's program keeps, so that it can go on with this thread."""
        return self._root / "threads" / str(UUID(thread_id))

    def _name(self, run: ThreadRun) -> RunName:
        return RunName(self._project_id, run.thread_id, run.number)

    def _project(self, run: ThreadRun) -> Path:
        """The folder that this run may write. Refused if it could show or change anything else of the owner."""
        folder = self._copies.folder_of(run)
        try:
            info = folder.lstat()
            allowed = (
                stat.S_ISDIR(info.st_mode)
                and info.st_uid == os.getuid()
                and self._may_be_seen(folder, copy=folder == self._copies.place(run))
            )
        except OSError:
            allowed = False
        if not allowed:
            raise KernelDenied("agent_folder_refused")
        return folder

    def _may_be_seen(self, folder: Path, *, copy: bool) -> bool:
        """Whether an agent may see this path. It does not have to exist yet.

        The copies lie in the folder of the installation, which is a hidden one. Nothing else there is allowed.
        """
        homes = {Path(pwd.getpwuid(os.getuid()).pw_dir).resolve(), Path.home().resolve()}
        around = [path.resolve() for path in (*self._private, installation.folder())]
        private = [self._root, *agent_container.TAKEN]
        private += [Path(panestria.__file__).parent, Path(sys.prefix)]  # This program runs outside of any container.
        private += [home / name for home in homes for name in _OF_THE_OWNER]
        private += [Path(os.environ[name]) for name in _MOVED if os.environ.get(name)]
        private = [path.resolve() for path in private]
        return (
            os.path.realpath(folder) == str(folder)
            and "," not in str(folder)  # Docker would read an option after it.
            and not any(home.is_relative_to(folder) for home in homes)
            # Hidden folders of a home hold keys and sign-ins: .ssh, .codex, .claude, .cursor, .config and more.
            and (copy or not any(_first_below(home, folder).startswith(".") for home in homes))
            and not any(path.is_relative_to(folder) for path in (*private, *around))
            and not any(folder.is_relative_to(path) for path in (private if copy else (*private, *around)))
        )


def check_sign_in(path: Path) -> None:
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
