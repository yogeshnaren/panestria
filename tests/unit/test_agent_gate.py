"""The gate of an agent without Docker: what its program does, and what the first program of the agent looks at."""

from __future__ import annotations

import ipaddress
import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from panestria.sandbox import agent_gate, agent_start, gate_start
from panestria.sandbox.agent_container import RunName
from panestria.sandbox.egress import HOSTS, EgressDenied
from panestria.sandbox.profiles import SandboxRejected

LOOPBACK = ipaddress.IPv4Network("127.0.0.0/8")
NAME = RunName("p", "00000000-0000-0000-0000-00000000000a", 1, Path("/x"))


def started(folder: Path, hosts: list[str], port: int = 0) -> subprocess.Popen[bytes]:
    """The program as in its container: with its own files, and nothing of Panestria's installation."""
    for target, source in agent_gate._code().items():
        place = folder / target.removeprefix("/")
        place.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(source, place)
    program = folder / agent_gate.START.removeprefix("/")
    text = program.read_text()
    assert text.count(f'"{gate_start.CODE}"') == text.count(f"PORT = {gate_start.PORT}") == 1
    text = text.replace(f'"{gate_start.CODE}"', repr(str(folder / gate_start.CODE.removeprefix("/"))))
    program.write_text(text.replace(f"PORT = {gate_start.PORT}", f"PORT = {port}"))
    told = json.dumps({"network": str(LOOPBACK), "hosts": hosts})
    argv = ["/usr/bin/env", "-i", sys.executable, "-I", "-S", str(program), told]
    return subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def free_port() -> int:
    with socket.create_server(("127.0.0.1", 0)) as server:
        return int(server.getsockname()[1])


def test_the_program_needs_only_its_three_files_and_ends_with_its_input(tmp_path: Path) -> None:
    port = free_port()
    gate = started(tmp_path, sorted(HOSTS["codex"]), port)
    with gate:
        try:
            assert agent_gate._address(agent_gate._first_line(gate), LOOPBACK) == "127.0.0.1"
            for host in ("example.com", "api.anthropic.com"):
                with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
                    client.sendall(f"CONNECT {host}:443 HTTP/1.1\r\n\r\n".encode())
                    assert client.recv(12) == b"HTTP/1.1 403"
            said, errors = gate.communicate(timeout=10)  # This closes its input.
            assert (gate.returncode, said, errors) == (0, b"", b"")
        finally:
            gate.kill()


def test_the_program_opens_nothing_for_the_servers_of_two_vendors(tmp_path: Path) -> None:
    gate = started(tmp_path, ["chatgpt.com", "api.anthropic.com"])
    said, _ = gate.communicate(timeout=10)
    assert gate.returncode != 0 and said == b""
    with pytest.raises(EgressDenied, match="^unknown_provider_allowlist$"):  # Before anything is made, too.
        agent_gate.open_gate(NAME, frozenset({"chatgpt.com", "api.anthropic.com"}))


def test_it_listens_in_the_network_of_the_agent_alone() -> None:
    assert gate_start._address_in(LOOPBACK) == "127.0.0.1"
    with pytest.raises(ValueError):
        gate_start._address_in(ipaddress.IPv4Network("192.0.2.0/24"))


def test_more_than_one_address_in_its_network_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "if_nameindex", lambda: [(1, "lo"), (2, "lo")])
    with pytest.raises(ValueError):
        gate_start._address_in(LOOPBACK)


@pytest.mark.parametrize(
    "said", ["", "GATE_READY", "GATE_READY 192.0.2.1", "GATE_READY 127.0.0.1 x", "READY 127.0.0.1", "GATE_READY host"]
)
def test_only_an_address_in_its_network_is_taken(said: str) -> None:
    with pytest.raises(SandboxRejected, match="^agent_gate_did_not_open$"):
        agent_gate._address(said, LOOPBACK)


@pytest.mark.parametrize(
    ("program", "line"), [("echo one; echo two", "one"), ("printf x", ""), ("yes | tr -d '\\n'", "")]
)
def test_the_first_line_has_an_end(monkeypatch: pytest.MonkeyPatch, program: str, line: str) -> None:
    with subprocess.Popen(["sh", "-c", program], stdout=subprocess.PIPE) as process:
        said = agent_gate._first_line(process)
        assert said == line or not line and len(said) <= 100 and not said.startswith(gate_start.READY)
        process.kill()


def test_a_silent_program_is_not_waited_for_for_ever(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_gate, "_OPEN_SECONDS", 0.2)
    with subprocess.Popen(["sleep", "60"], stdout=subprocess.PIPE) as process:
        assert agent_gate._first_line(process) == ""
        process.kill()


def test_a_gate_closes_although_its_program_hears_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_gate, "_END_SECONDS", 0.2)
    process = subprocess.Popen(["sleep", "60"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    agent_gate.Gate("192.0.2.1", process).close()
    assert process.returncode == -9 and not Path(f"/proc/{process.pid}").exists()


# What the first program of the agent looks at.

HEAD = "Iface\tDestination\tGateway\tFlags\n"
OWN = "eth0\t000015AC\t00000000\t0001\n"
LOCAL = "00000000000000000000000000000001 01 80 10 80       lo\n"


@pytest.mark.parametrize(
    ("routes", "newer", "out"),
    [
        (OWN, LOCAL, False),
        (OWN, "", False),
        (OWN, None, False),
        ("", LOCAL, True),  # In no network, it would not reach its gate.
        (OWN + "eth0\t00000000\t010015AC\t0003\n", LOCAL, True),
        ("eth0\t00000000\t00000000\t0001\n", LOCAL, True),
        ("eth0\t000015AC\t010015AC\t0003\n", LOCAL, True),
        (OWN + "eth1\t000016AC\t00000000\t0001\n", LOCAL, True),
        (OWN, LOCAL + "fe80000000000000f818a3fffe9e0001 02 40 20 80     eth0\n", True),
    ],
)
def test_whether_the_network_leads_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, routes: str, newer: str | None, out: bool
) -> None:
    monkeypatch.setattr(agent_start, "_NET", tmp_path)
    (tmp_path / "route").write_text(HEAD + routes)
    if newer is not None:
        (tmp_path / "if_inet6").write_text(newer)
    assert agent_start._leads_out() is out


def first_program(monkeypatch: pytest.MonkeyPatch, **changed: Any) -> Any:
    """How it ends. "started" if it became the agent."""

    def become(program: str, _argv: list[str], _env: dict[str, str]) -> None:
        raise SystemExit(f"started {program}")

    with socket.create_server(("127.0.0.1", 0)) as gate:
        info = os.lstat("/")
        plan = {"mounted": [["/", info.st_dev, info.st_ino]], "gate": gate.getsockname(), "folder": os.getcwd()}
        plan |= {"argv": ["/agent"], "env": {}} | changed
        monkeypatch.setattr(sys, "argv", ["start", json.dumps(plan)])
        monkeypatch.setattr(agent_start.os, "execve", become)
        with pytest.raises(SystemExit) as ended:
            agent_start.main()
    return ended.value.code


def test_the_agent_starts_only_when_all_is_as_it_was_told(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_start, "_leads_out", lambda: False)
    assert first_program(monkeypatch) == "started /agent"
    assert first_program(monkeypatch, mounted=[["/", 0, 0]]) == agent_start.MOUNT_CHANGED
    assert first_program(monkeypatch, gate=["127.0.0.1", free_port()]) == agent_start.GATE_UNAVAILABLE
    monkeypatch.setattr(agent_start, "_leads_out", lambda: True)
    assert first_program(monkeypatch) == agent_start.NETWORK_OPEN
