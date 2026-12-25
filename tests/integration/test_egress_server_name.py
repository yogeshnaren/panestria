"""The network gate passes a connection on only when its TLS message names the server that was allowed.

The gate runs with its real socket. The provider is a server on this computer, so no test uses the network.
"""

from __future__ import annotations

import socket
import ssl
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from panestria.sandbox import client_hello, egress
from panestria.sandbox.client_hello import HelloDenied, read_client_hello, server_name
from panestria.sandbox.egress import EgressGateway

HOST = "api.anthropic.com"


def hello(name: str | None = HOST, *, newest: bool = True) -> bytes:
    """What Python's own TLS client sends first."""
    context = ssl.create_default_context()
    context.check_hostname = name is not None
    if not newest:
        context.maximum_version = ssl.TLSVersion.TLSv1_2
    sent = ssl.MemoryBIO()
    with pytest.raises(ssl.SSLWantReadError):
        context.wrap_bio(ssl.MemoryBIO(), sent, server_hostname=name).do_handshake()
    return sent.read()


def block(size: int, data: bytes) -> bytes:
    return len(data).to_bytes(size) + data


def names(*found: str, kind: int = 0) -> bytes:
    return block(2, b"".join(bytes([kind]) + block(2, name.encode("latin-1")) for name in found))


def message(*extensions: tuple[int, bytes], after: bytes = b"", kind: int = 1) -> bytes:
    listed = b"".join(number.to_bytes(2) + block(2, data) for number, data in extensions)
    body = b"\x03\x03" + bytes(32) + block(1, b"") + block(2, b"\x13\x01") + block(1, b"\0") + block(2, listed)
    return bytes([kind]) + block(3, body + after)


def records(data: bytes, size: int = 16 * 1024, kind: int = 22) -> bytes:
    parts = [data[i : i + size] for i in range(0, len(data), size)]
    return b"".join(bytes([kind, 3, 1]) + block(2, part) for part in parts)


NAMED = (0, names(HOST))


def read(data: bytes, *, close: bool = True) -> tuple[bytes, bytes]:
    """What the check returns, and what it left unread."""
    ours, theirs = socket.socketpair()
    with ours, theirs:
        threading.Thread(target=lambda: (theirs.sendall(data), close and theirs.shutdown(socket.SHUT_WR))).start()
        found = read_client_hello(ours, HOST)
        ours.settimeout(1)
        return found, ours.recv(65536) if len(data) > len(found) else b""


@pytest.mark.parametrize("newest", [True, False])
def test_a_real_client_that_names_the_server_gets_through(newest: bool) -> None:
    sent = hello(newest=newest)
    assert read(sent + b"what follows") == (sent, b"what follows")


@pytest.mark.parametrize("size", [1, 3, 4, 5, 200])
def test_a_message_in_several_records_is_read_whole(size: int) -> None:
    sent = records(message((10, b"\0\2\0\x1d"), NAMED), size)
    assert read(sent + b"more") == (sent, b"more")


def test_capital_letters_make_no_difference() -> None:
    assert server_name(message((0, names("API.Anthropic.COM")))) == HOST


@pytest.mark.parametrize(
    ("sent", "code"),
    {
        "another name": (records(message((0, names("evil.example")))), "server_name_denied"),
        "a real client with another name": (hello("evil.example"), "server_name_denied"),
        "a longer name": (records(message((0, names(HOST + ".evil.example")))), "server_name_denied"),
        "a dot at the end": (records(message((0, names(HOST + ".")))), "server_name_denied"),
        "a zero in the name": (records(message((0, names(HOST + "\0.evil.example")))), "server_name_denied"),
        "no name": (records(message((10, b"\0\2\0\x1d"))), "server_name_required"),
        "a real client without a name": (hello(None), "server_name_required"),
        "an empty name": (records(message((0, names("")))), "server_name_denied"),
        "two names": (records(message((0, names(HOST, "evil.example")))), "invalid_client_hello"),
        "no name in the list": (records(message((0, names()))), "invalid_client_hello"),
        "another kind of name": (records(message((0, names(HOST, kind=1)))), "server_name_unclear"),
        "a name that is no ASCII": (records(message((0, names("\xe4pi.anthropic.com")))), "server_name_unclear"),
        "the name twice": (records(message(NAMED, NAMED)), "server_name_unclear"),
        "a hidden name": (records(message(NAMED, (0xFE0D, b"\0"))), "server_name_unclear"),
        "a hidden name of the old kind": (records(message((0xFFCE, b""), NAMED)), "server_name_unclear"),
        "something after the list of names": (records(message((0, names(HOST) + b"x"))), "invalid_client_hello"),
        "something after the extensions": (records(message(NAMED, after=b"x")), "invalid_client_hello"),
        "a second message in the record": (records(message(NAMED) + b"\1\0\0\0"), "invalid_client_hello"),
        "another message": (records(message(NAMED, kind=2)), "client_hello_required"),
        "another record": (records(message(NAMED), kind=23), "client_hello_required"),
        "no TLS": (b"GET / HTTP/1.1\r\nHost: evil.example\r\n\r\n", "client_hello_required"),
        "an empty record": (b"\x16\3\1\0\0" + records(message(NAMED)), "client_hello_required"),
        "a record that is too long": (b"\x16\3\1\xff\xff", "client_hello_required"),
        "half a message": (records(message(NAMED))[:-1], "client_hello_required"),
        "nothing": (b"", "client_hello_required"),
        "a very long message": (records(message((21, bytes(40_000)), NAMED)), "client_hello_too_long"),
        "a very long announcement": (records(b"\1\xff\xff\xff"), "client_hello_too_long"),
    }.values(),
)
def test_everything_else_is_refused(sent: bytes, code: str) -> None:
    with pytest.raises(HelloDenied, match=f"^{code}$"):
        read(sent)


def test_every_shortened_message_is_refused() -> None:
    whole = message(NAMED, (10, b"\0\2\0\x1d"))
    for end in range(len(whole)):
        with pytest.raises(HelloDenied):
            server_name(whole[:end])


def test_a_client_that_waits_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_hello, "SECONDS", 0.2)
    with pytest.raises((HelloDenied, TimeoutError)):
        read(hello()[:-1], close=False)


class Provider:
    """Stands in for the allowed server, and notes what reaches it."""

    def __init__(self) -> None:
        self.server = socket.create_server(("127.0.0.1", 0))
        self.received = bytearray()
        self.closed = threading.Event()
        self.audit: list[tuple[str, str]] = []
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        connection, _ = self.server.accept()
        with connection:
            while data := connection.recv(65536):
                self.received += data
                connection.sendall(b"reply")
        self.closed.set()


@pytest.fixture
def gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[bytes], tuple[bytes, Provider]]]:
    provider, connect = Provider(), socket.create_connection
    monkeypatch.setattr(egress, "resolve_destination", lambda _authority, _allowed: ("203.0.113.1", 443))
    monkeypatch.setattr(egress, "_verify_peer", lambda *_args: None)
    monkeypatch.setattr(
        egress.socket, "create_connection", lambda _address, **kw: connect(provider.server.getsockname(), **kw)
    )
    with provider.server, EgressGateway(tmp_path / "gate", frozenset({HOST})) as gateway:

        def send(data: bytes) -> tuple[bytes, Provider]:
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(5)
                client.connect(str(gateway.path))
                client.sendall(f"CONNECT {HOST}:443 HTTP/1.1\r\n\r\n".encode())
                established = b"HTTP/1.1 200 Connection Established\r\n\r\n"
                assert client.recv(len(established), socket.MSG_WAITALL) == established
                client.sendall(data)
                try:
                    answer = client.recv(100)
                except ConnectionResetError:
                    answer = b""
            assert provider.closed.wait(5)
            provider.audit = list(gateway.server.audit)
            return answer, provider

        yield send


def test_the_gate_passes_the_message_on_unchanged(gate: Callable[[bytes], tuple[bytes, Provider]]) -> None:
    sent = hello()
    answer, provider = gate(sent)
    assert (answer, bytes(provider.received)) == (b"reply", sent)
    assert provider.audit[0] == (f"{HOST}:443", "ALLOWED")


@pytest.mark.parametrize("sent", [hello("evil.example"), b"GET / HTTP/1.1\r\n\r\n"])
def test_nothing_of_a_refused_connection_reaches_the_server(
    gate: Callable[[bytes], tuple[bytes, Provider]], sent: bytes
) -> None:
    answer, provider = gate(sent)
    assert (answer, bytes(provider.received)) == (b"", b"")
    assert provider.audit == [("redacted", "DENIED")]
