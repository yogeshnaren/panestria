"""The gate of one run of an agent: a container of its own, and a network that only the two of them are in.

The gate lets the agent reach the servers of its vendor (`egress.py`) and nothing else. It is also in the ordinary
network of Docker, because somebody has to reach those servers. The agent is not. In an ordinary internal network of
Docker, a container still reaches services of this computer at the address that the computer has there. In an isolated
one the computer has no address.
"""

from __future__ import annotations

import ipaddress
import json
import os
import selectors
import subprocess
import time
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from panestria.sandbox import agent_container, client_hello, egress, gate_start
from panestria.sandbox.agent_container import AgentLimits, RunName, docker
from panestria.sandbox.profiles import SandboxRejected

START = f"{agent_container.INSIDE}/gate.py"
OUTSIDE = "bridge"  # The network that Docker always has.
LIMITS = AgentLimits(memory_bytes=128 * 1024**2, cpu_nanos=10**9, pids=64, tmp_bytes=0, files=1024)
_ISOLATED = {"com.docker.network.bridge.gateway_mode_ipv4": "isolated"}
_SIZE = "com.docker.network.driver.mtu"  # An owner can set it for all networks of their Docker.
_OPEN_SECONDS = 20  # A Python on a busy computer.
_END_SECONDS = 5


def _code() -> dict[str, Path]:
    """Its files: where they are in the container, and here."""
    files = {START: str(gate_start.__file__)}
    files |= {
        f"{gate_start.CODE}/{each.__name__.replace('.', '/')}.py": str(each.__file__) for each in (egress, client_hello)
    }
    return {target: Path(source).resolve() for target, source in files.items()}


@dataclass(frozen=True)
class GateBox:
    name: RunName
    hosts: frozenset[str]
    network: str  # The addresses in the network that it shares with the agent.
    code: Mapping[str, Path]
    limits: AgentLimits = LIMITS

    @property
    def container(self) -> str:
        return self.name.gate

    @property
    def labels(self) -> dict[str, str]:
        return self.name.labels | {"panestria.purpose": "agent-gate"}

    @property
    def networks(self) -> tuple[str, ...]:
        return (self.name.gate, OUTSIDE)

    @property
    def mounts(self) -> tuple[tuple[Path, str, bool], ...]:
        return tuple((source, target, False) for target, source in self.code.items())

    @property
    def folders(self) -> dict[str, str]:
        return {}

    @property
    def system(self) -> dict[str, str]:
        return {"net.ipv4.ip_forward": "0"}  # It passes on what it has checked, and never a packet.

    def command(self) -> list[str]:
        return ["-I", START, json.dumps({"network": self.network, "hosts": sorted(self.hosts)})]


@dataclass(frozen=True)
class Gate:
    """An open one. It closes by itself when this process ends."""

    address: str
    _process: subprocess.Popen[bytes]

    def close(self) -> None:
        for pipe in (self._process.stdin, self._process.stdout):
            if pipe is not None:
                with suppress(OSError):
                    pipe.close()
        try:
            self._process.wait(_END_SECONDS)
        except subprocess.TimeoutExpired:
            self._process.kill()  # Only the program that was connected to the container.
            self._process.wait()


def open_gate(name: RunName, hosts: frozenset[str]) -> Gate:
    """What it has made when it fails is removed with the run (`agent_container.remove`)."""
    egress.check_hosts(hosts)
    network = _make_network(name)
    identity = agent_container.create(GateBox(name, hosts, str(network), _code()))
    argv, env = agent_container.client(identity)
    try:
        process = subprocess.Popen(
            argv,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,  # Ctrl+C in a terminal is for Panestria, which then closes it after the agent.
        )
    except OSError:
        raise SandboxRejected("agent_gate_did_not_start") from None
    gate = Gate("", process)
    try:
        return Gate(_address(_first_line(process), network), process)
    except BaseException:
        gate.close()
        raise


def _make_network(name: RunName) -> ipaddress.IPv4Network:
    """Make it, and compare it with what was asked for. Returns the addresses in it. A wrong one is removed."""
    labels = name.labels | {"panestria.purpose": "agent-gate"}
    options = [word for key, value in _ISOLATED.items() for word in ("--opt", f"{key}={value}")]
    options += [word for key, value in labels.items() for word in ("--label", f"{key}={value}")]
    identity = docker(
        "network", "create", "--internal", *options, name.gate, timeout=agent_container.CREATE_SECONDS
    ).strip()
    actual: dict[str, Any] = json.loads(docker("network", "inspect", identity))[0]
    ranges = actual["IPAM"]["Config"] or []
    right = {
        "Name": actual["Name"] == name.gate,
        "Driver": actual["Driver"] == "bridge" and actual["Scope"] == "local",
        "Internal": actual["Internal"] is True,
        "Options": {key: value for key, value in actual["Options"].items() if key != _SIZE} == _ISOLATED,
        "Attachable": not actual["Attachable"] and not actual["Ingress"],
        "IPv6": not actual["EnableIPv6"],
        "Labels": actual["Labels"] == labels,
        "Containers": not actual["Containers"],
        # An older Docker ignores the option, and gives this computer an address there.
        "Gateway": len(ranges) == 1 and not ranges[0].get("Gateway"),
    }
    if wrong := sorted(key for key, value in right.items() if not value):
        with suppress(SandboxRejected):  # By its id, because its name and labels can be wrong too.
            docker("network", "rm", "--force", identity)
        raise SandboxRejected("agent_network_differs: " + ", ".join(wrong))
    return ipaddress.IPv4Network(ranges[0]["Subnet"])


def _first_line(process: subprocess.Popen[bytes]) -> str:
    """Empty if it ends, or says nothing for too long."""
    assert process.stdout is not None
    said, until = b"", time.monotonic() + _OPEN_SECONDS
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while not said.endswith(b"\n") and len(said) < 100:
            if not selector.select(max(0.0, until - time.monotonic())) or not (
                part := os.read(process.stdout.fileno(), 1)
            ):
                return ""
            said += part
    return said.decode("ascii", "replace").strip()


def _address(said: str, network: ipaddress.IPv4Network) -> str:
    word, _, address = said.partition(" ")
    try:
        if word == gate_start.READY and ipaddress.IPv4Address(address) in network:
            return address
    except ValueError:
        pass
    raise SandboxRejected("agent_gate_did_not_open")
