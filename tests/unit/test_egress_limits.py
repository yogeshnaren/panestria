"""Which servers a gate can open, and how much goes through it. No network is used."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from panestria.sandbox import egress
from panestria.sandbox.egress import HOSTS, TASK, THREAD, EgressDenied, EgressGateway, GateLimits, _Allowance, tunnel


def test_the_servers_of_each_vendor() -> None:
    """A change of this list lets agents talk to somebody else. It needs a reason of its own."""
    assert HOSTS == {
        "claude-code": {"api.anthropic.com", "claude.ai", "platform.claude.com"},
        "codex": {"chatgpt.com", "auth.openai.com"},
    }


@pytest.mark.parametrize(
    "hosts",
    [set(), {"example.com"}, {"chatgpt.com", "example.com"}, {"chatgpt.com", "api.anthropic.com"}, {"api.openai.com"}],
)
def test_a_gate_is_for_known_servers_of_one_vendor(tmp_path: Path, hosts: set[str]) -> None:
    with pytest.raises(EgressDenied, match="^unknown_provider_allowlist$"):
        EgressGateway(tmp_path / "gate", frozenset(hosts))
    assert not (tmp_path / "gate").exists()


def test_a_task_keeps_its_limits_and_a_thread_has_no_end() -> None:
    assert replace(TASK, period_seconds=0) == GateLimits(8, 120, 16 * 1024**2, 120, 5, 0)
    assert TASK.idle_seconds >= TASK.connection_seconds and THREAD.connection_seconds == float("inf")
    assert THREAD.idle_seconds > 300  # So long does Codex 0.163.0 wait for a word of the model. Measured.
    assert THREAD.period_bytes < 1024**3 and THREAD.period_connections <= THREAD.period_seconds


@contextmanager
def tunnelled(limits: GateLimits) -> Iterator[tuple[socket.socket, socket.socket, threading.Event, threading.Thread]]:
    (client, left), (right, server) = socket.socketpair(), socket.socketpair()
    closing = threading.Event()
    gateway = SimpleNamespace(
        limits=limits, byte_allowance=_Allowance(limits.period_bytes, limits.period_seconds), closing=closing
    )

    def run() -> None:
        with left, right:
            tunnel(left, right, gateway)  # type: ignore[arg-type]

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    with client, server:
        client.settimeout(5)
        server.settimeout(5)
        yield client, server, closing, thread
    thread.join(5)
    assert not thread.is_alive()


def lasted(server: socket.socket) -> float:
    began = time.monotonic()
    assert server.recv(1) == b""
    return time.monotonic() - began


def test_a_silent_connection_ends_and_one_that_speaks_stays() -> None:
    limits = replace(THREAD, idle_seconds=0.6)
    with tunnelled(limits) as (client, server, _, _):
        for _ in range(4):
            time.sleep(0.3)
            client.sendall(b"x")
            assert server.recv(1) == b"x"
        assert 0.4 < lasted(server) < 2


def test_a_connection_of_a_task_ends_also_when_it_speaks() -> None:
    with tunnelled(replace(TASK, connection_seconds=0.6)) as (client, server, _, thread):
        until = time.monotonic() + 3
        while thread.is_alive() and time.monotonic() < until:
            try:
                client.sendall(b"x")
            except OSError:
                break
            time.sleep(0.05)
        thread.join(1)
        assert not thread.is_alive() and time.monotonic() < until


@pytest.mark.parametrize("limits", [replace(TASK, connection_bytes=1000), replace(THREAD, period_bytes=1000)])
def test_no_more_bytes_than_allowed_get_through(limits: GateLimits) -> None:
    with tunnelled(limits) as (client, server, _, _):
        client.sendall(b"x" * 900)
        got = server.recv(5000)
        client.sendall(b"y" * 900)
        while data := server.recv(5000):
            got += data
        assert 900 <= len(got) <= 1000


def test_a_gate_that_closes_ends_its_connections() -> None:
    with tunnelled(THREAD) as (_, server, closing, _):
        closing.set()
        assert lasted(server) < 2


def test_an_allowance_comes_back_with_the_next_period(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [100.0]
    monkeypatch.setattr(egress, "time", SimpleNamespace(monotonic=lambda: now[0]))
    allowance = _Allowance(10, 60)
    assert allowance.take(6) and allowance.take(4) and not allowance.take(1)
    now[0] += 59
    assert not allowance.take(1)
    now[0] += 1
    assert allowance.take(10) and not allowance.take(1)


def answer(gate: EgressGateway) -> bytes:
    """What the gate says to a question for a server that is not allowed. Nothing if it does not listen."""
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(5)
        client.connect(str(gate.path))
        try:
            client.sendall(b"CONNECT example.com:443 HTTP/1.1\r\n\r\n")
            return client.recv(100)
        except ConnectionError:
            return b""


def test_a_program_that_tries_without_a_pause_is_stopped(tmp_path: Path) -> None:
    with EgressGateway(tmp_path / "gate", HOSTS["codex"], replace(THREAD, period_connections=3)) as gate:
        assert [answer(gate)[:12] for _ in range(5)] == [b"HTTP/1.1 403"] * 3 + [b""] * 2


@pytest.mark.parametrize("limits", [TASK, THREAD])
def test_all_that_may_be_open_can_come_at_once(tmp_path: Path, limits: GateLimits) -> None:
    with EgressGateway(tmp_path / "gate", HOSTS["codex"], limits) as gate:
        clients = [socket.socket(socket.AF_UNIX) for _ in range(limits.live)]
        try:
            with gate.server.connection_allowance._lock:  # As on a busy computer: it gets no further than the first.
                for client in clients:
                    client.settimeout(5)
                    client.connect(str(gate.path))  # Refused at once if the queue is full.
            for client in clients:
                client.sendall(b"CONNECT example.com:443 HTTP/1.1\r\n\r\n")
                assert client.recv(12) == b"HTTP/1.1 403"
        finally:
            for client in clients:
                client.close()


@pytest.mark.parametrize("limits", [TASK, THREAD])
def test_only_so_many_connections_are_open_at_once(tmp_path: Path, limits: GateLimits) -> None:
    def soon(what: Callable[[], bool]) -> None:
        until = time.monotonic() + 5
        while not what():
            assert time.monotonic() < until
            time.sleep(0.01)

    with EgressGateway(tmp_path / "gate", HOSTS["codex"], limits) as gate:
        held = [socket.socket(socket.AF_UNIX) for _ in range(limits.live)]
        try:
            for client in held:
                client.connect(str(gate.path))
            soon(lambda: gate.server.admission._value == 0)
            assert answer(gate) == b""
        finally:
            for client in held:
                client.close()
        soon(lambda: gate.server.admission._value == limits.live)
        assert answer(gate).startswith(b"HTTP/1.1 403")
