"""A launcher whose program is a stand-in, and a TLS server on this computer that stands in for the vendor's.

No Codex, no account, no model and no internet. Everything that a test starts is removed at its end by its exact name.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import socket
import ssl
import subprocess
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from panestria.brokers.harness.codex_threads import CodexThread
from panestria.execution.agent_launcher import AgentPin, ContainerLauncher
from panestria.execution.agent_programs import AgentPrograms
from panestria.execution.agent_sign_in import run_name
from panestria.fsutil import private_dir
from panestria.kernel.threads import ThreadRun
from panestria.sandbox import egress
from panestria.sandbox.agent_container import PROGRAMS, STATE, AgentLimits, RunName

FIXTURES = Path(__file__).parent / "fixtures"
HOST = "chatgpt.com"
SMALL = AgentLimits(memory_bytes=512 * 1024**2, pids=100, tmp_bytes=8 * 1024**2)


# The steps of a stand-in that offers a sign-in, and what follows when the owner has done it.
PAGE, CODE = "https://auth.openai.com/codex/device", "ABCD-EFGH"
OFFER = {"type": "chatgptDeviceCode", "loginId": "login-1", "verificationUrl": PAGE, "userCode": CODE}
OFFERED: list[list[Any]] = [
    ["expect", "initialize"],
    ["answer", {"userAgent": "panestria/0.163.0 (Linux) x"}],
    ["expect", "initialized"],
    ["expect", "account/login/start"],
    ["answer", OFFER],
]


def done(login: str = "login-1", **changed: Any) -> list[Any]:
    params = {"loginId": login, "success": True, "error": None} | changed
    return ["say", {"method": "account/login/completed", "params": params}]


ACCOUNT = {"type": "chatgpt", "email": "made-up@example.com", "planType": "plus"}
SIGNED_IN = [done(), ["expect", "account/read"], ["answer", {"account": ACCOUNT, "requiresOpenaiAuth": True}]]


def docker(*args: str) -> str:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=30, check=True).stdout.strip()


def soon(what: Callable[[], Any], seconds: float = 20) -> Any:
    deadline = time.monotonic() + seconds
    while not (found := what()):
        assert time.monotonic() < deadline, "did not happen"
        time.sleep(0.02)
    return found


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def stand_in(**changed: Any) -> AgentPin:
    values: dict[str, Any] = {
        "version": "0.163.0",
        "files": {"fake_codex.py": sha256(FIXTURES / "fake_codex.py")},
        "adapter": CodexThread,
        # The last two are in the project, where it starts.
        "argv": ("/usr/local/bin/python", "-I", f"{PROGRAMS}/fake_codex.py", "steps.json", "record"),
        "hosts": egress.HOSTS["codex"],
        "env": {"CODEX_HOME": STATE},
    }
    return AgentPin(**values | changed)


class Stand:
    def __init__(self, folder: Path, pin: AgentPin, installed: Path = FIXTURES, limits: AgentLimits = SMALL) -> None:
        self.root, self.project, self.project_id = folder / "agents", folder / "project", str(uuid4())
        self.project.mkdir()
        self.runs: list[ThreadRun] = []
        self.pin, self.limits, self.pids, self.groups = pin, limits, set[int](), set[Path]()
        self.launcher = self.another()
        AgentPrograms(self.root / "programs").keep(pin.files, installed)
        self.sign_in = private_dir(self.root / "sign-in" / "codex") / "auth.json"

    def another(self) -> ContainerLauncher:
        """As the next server has it: it knows nothing of what ran before."""
        copies: Any = SimpleNamespace(folder_of=self._folder, place=lambda _run: None, root=self.project)
        return ContainerLauncher(self.root, self.project_id, copies, agents={"codex": self.pin}, limits=self.limits)

    def _folder(self, run: ThreadRun) -> Path:
        self.runs.append(run)
        return self.project

    def steps(self, *steps: Any) -> None:
        (self.project / "steps.json").write_text(json.dumps(steps))

    def start(self, *steps: Any, run: ThreadRun | None = None) -> tuple[ThreadRun, Any]:
        self.steps(*steps)
        run = run or ThreadRun(str(uuid4()), 1, None, None)
        return run, self.launcher.launch(run, "codex")

    def kept(self, run: ThreadRun) -> Path:
        """What lasts of the state of this thread."""
        return self.root / "threads" / run.thread_id

    def record(self) -> str:
        """What the program has received so far."""
        path = self.project / "record"
        return path.read_text() if path.exists() else ""

    def name(self, run: ThreadRun) -> RunName:
        return RunName(self.project_id, run.thread_id, run.number)

    def containers(self) -> list[str]:
        return docker("ps", "--all", "--quiet", "--filter", f"label=panestria.project={self.project_id}").split()

    def processes(self, run: ThreadRun) -> list[int]:
        """The numbers that this computer gives to what runs in the container."""
        found = docker("top", self.name(run).container, "-eo", "pid").split()[1:]
        self.pids |= set(map(int, found))
        # Everything that ever runs in the container belongs to its control group, also what starts later.
        group = Path(f"/proc/{found[0]}/cgroup").read_text().strip().rpartition("::")[2]
        self.groups.add(Path("/sys/fs/cgroup" + group))
        return sorted(map(int, found))

    def gates(self) -> list[Path]:
        return list((self.root / "gates").iterdir())

    def nothing_is_left(self) -> bool:
        processes = [path for path in (*self.groups, *(Path(f"/proc/{pid}") for pid in self.pids)) if path.exists()]
        signs_in = f"label=panestria.run={run_name(self.sign_in.parent).run}"
        others = docker("ps", "--all", "--quiet", "--filter", signs_in)
        return not (self.containers() or others or self.gates() or processes)

    def clean(self) -> None:
        if left := self.containers():
            docker("rm", "--force", "--volumes", *left)
        shutil.rmtree(self.root / "programs")  # The real Codex has 300 MB, and pytest keeps the folders of three runs.


class Sockets:
    """The gate's `socket` module, only that every way out leads to the server of the test."""

    def __init__(self, address: tuple[str, int]) -> None:
        self._address = address

    def __getattr__(self, name: str) -> Any:
        return getattr(socket, name)

    def create_connection(self, _address: object, **kwargs: Any) -> socket.socket:
        return socket.create_connection(self._address, **kwargs)


def lead_to(address: tuple[str, int], monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Returns the list of what the gate is asked for from now on. What is not allowed is refused as always."""
    asked, real = [], egress.resolve_destination

    def resolve(authority: str, allowed: frozenset[str]) -> tuple[str, int]:
        asked.append(authority)
        return ("203.0.113.1", 443) if authority.removesuffix(":443") in allowed else real(authority, allowed)

    monkeypatch.setattr(egress, "resolve_destination", resolve)
    monkeypatch.setattr(egress, "_verify_peer", lambda *_args: None)
    monkeypatch.setattr(egress, "socket", Sockets(address))
    return asked


def certificates(folder: Path, *hosts: str) -> tuple[ssl.SSLContext, bytes]:
    """For a server with these names, and the certificate of the authority that vouches for it."""
    now = datetime.now(UTC)
    keys = [ec.generate_private_key(ec.SECP256R1()) for _ in range(2)]
    names = [x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, text)]) for text in ("made up", "made up server")]
    made = []
    for key, name in zip(keys, names, strict=True):
        builder = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(names[0])
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.BasicConstraints(ca=name is names[0], path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName(list(map(x509.DNSName, hosts))), critical=False)
        )
        made.append(builder.sign(keys[0], hashes.SHA256()).public_bytes(serialization.Encoding.PEM))
    private = keys[1].private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    (folder / "server.pem").write_bytes(private + made[1])
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(folder / "server.pem")
    return context, made[0]


class Shouts:
    """A TLS server that gives everything back in capital letters."""

    def __init__(self, folder: Path) -> None:
        self.socket, (self.context, _) = socket.create_server(("127.0.0.1", 0)), certificates(folder, HOST)
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        while True:
            try:
                raw, _ = self.socket.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(raw,), daemon=True).start()

    def _serve(self, raw: socket.socket) -> None:
        try:
            with self.context.wrap_socket(raw, server_side=True) as secure:
                while data := secure.recv(1000):
                    secure.sendall(data.upper())
        except OSError:
            pass
