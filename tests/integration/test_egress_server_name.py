"""The network gate passes a connection on only when its TLS message names the server that was allowed.

The gate runs with its real socket. The provider is a server on this computer, so no test uses the network.
"""

from __future__ import annotations

import contextlib
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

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
FILLER = b"\x14\x03\x03\x00\x01\x01"
EARLY = b"\x17\3\3\0\1x"  # Data of the client, before the server has answered.
RETRY = bytes.fromhex("cf21ad74e59a6111be1d8c021e65b891c2a211167abb8c5e079e09e2c8a8339c")


def answered(random: bytes) -> bytes:
    """A ServerHello."""
    return b"\2" + block(3, b"\3\3" + random + b"\0\x13\1\0" + block(2, b"\0\x2b\0\2\3\4"))


def read(data: bytes, *, again: bool = False) -> tuple[bytes, bytes]:
    """What the check returns, and what it left unread."""
    ours, theirs = socket.socketpair()

    def send() -> None:
        with theirs, contextlib.suppress(OSError):  # The check may have closed its end before it has read everything.
            theirs.sendall(data)

    sender = threading.Thread(target=send)
    sender.start()
    try:
        with ours:
            found = read_client_hello(ours, HOST, again=again)
            ours.settimeout(1)
            return found, ours.recv(65536) if len(data) > len(found) else b""
    finally:
        sender.join(5)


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


REFUSED: dict[str, tuple[Callable[[], bytes], str]] = {
    "another name": (lambda: records(message((0, names("evil.example")))), "server_name_denied"),
    "a real client with another name": (lambda: hello("evil.example"), "server_name_denied"),
    "a longer name": (lambda: records(message((0, names(HOST + ".evil.example")))), "server_name_denied"),
    "a dot at the end": (lambda: records(message((0, names(HOST + ".")))), "server_name_denied"),
    "a zero in the name": (lambda: records(message((0, names(HOST + "\0.evil.example")))), "server_name_denied"),
    "no name": (lambda: records(message((10, b"\0\2\0\x1d"))), "server_name_required"),
    "a real client without a name": (lambda: hello(None), "server_name_required"),
    "an empty name": (lambda: records(message((0, names("")))), "server_name_denied"),
    "two names": (lambda: records(message((0, names(HOST, "evil.example")))), "invalid_client_hello"),
    "no name in the list": (lambda: records(message((0, names()))), "invalid_client_hello"),
    "another kind of name": (lambda: records(message((0, names(HOST, kind=1)))), "server_name_unclear"),
    "a name that is no ASCII": (lambda: records(message((0, names("\xe4pi.anthropic.com")))), "server_name_unclear"),
    "the name twice": (lambda: records(message(NAMED, NAMED)), "server_name_unclear"),
    "a hidden name": (lambda: records(message(NAMED, (0xFE0D, b"\0"))), "server_name_unclear"),
    "a hidden name of the old kind": (lambda: records(message((0xFFCE, b""), NAMED)), "server_name_unclear"),
    "something after the list of names": (lambda: records(message((0, names(HOST) + b"x"))), "invalid_client_hello"),
    "something after the extensions": (lambda: records(message(NAMED, after=b"x")), "invalid_client_hello"),
    "a second message in the record": (lambda: records(message(NAMED) + b"\1\0\0\0"), "invalid_client_hello"),
    "another message": (lambda: records(message(NAMED, kind=2)), "client_hello_required"),
    "another record": (lambda: records(message(NAMED), kind=23), "client_hello_required"),
    "no TLS": (lambda: b"GET / HTTP/1.1\r\nHost: evil.example\r\n\r\n", "client_hello_required"),
    "an empty record": (lambda: b"\x16\3\1\0\0" + records(message(NAMED)), "client_hello_required"),
    "a record that is too long": (lambda: b"\x16\3\1\xff\xff", "client_hello_required"),
    "half a message": (lambda: records(message(NAMED))[:-1], "client_hello_required"),
    "nothing": (lambda: b"", "client_hello_required"),
    "a very long message": (lambda: records(message((21, bytes(40_000)), NAMED)), "client_hello_too_long"),
    "a very long announcement": (lambda: records(b"\1\xff\xff\xff"), "client_hello_too_long"),
    "a longer name in front": (lambda: records(message((0, names("evil." + HOST)))), "server_name_denied"),
    "a longer word in front": (lambda: records(message((0, names("evil" + HOST)))), "server_name_denied"),
    "a filler before the first greeting": (lambda: FILLER + records(message(NAMED)), "client_hello_required"),
}


@pytest.mark.parametrize("case", REFUSED)
def test_everything_else_is_refused(case: str) -> None:
    sent, code = REFUSED[case]
    with pytest.raises(HelloDenied, match=f"^{code}$"):
        read(sent())


def test_every_shortened_message_is_refused() -> None:
    whole = message(NAMED, (10, b"\0\2\0\x1d"))
    for end in range(len(whole)):
        with pytest.raises(HelloDenied):
            server_name(whole[:end])


@pytest.mark.parametrize("pause", [0.02, 5])
def test_a_client_that_waits_or_dawdles_is_refused(monkeypatch: pytest.MonkeyPatch, pause: float) -> None:
    """The time is for the whole greeting, not for each part of it."""
    monkeypatch.setattr(client_hello, "SECONDS", 0.3)
    ours, theirs = socket.socketpair()
    over = threading.Event()

    def dawdle() -> None:
        with contextlib.suppress(OSError):
            for byte in hello():
                theirs.sendall(bytes([byte]))
                if over.wait(pause):
                    return

    sender = threading.Thread(target=dawdle)
    with ours, theirs:
        sender.start()
        began = time.monotonic()
        with pytest.raises(HelloDenied, match="^client_hello_too_slow$"):
            read_client_hello(ours, HOST)
        assert time.monotonic() - began < 2
        over.set()
        sender.join(5)


class Provider:
    """Stands in for the allowed server, and notes what reaches it."""

    def __init__(self) -> None:
        self.server = socket.create_server(("127.0.0.1", 0))
        self.received = bytearray()
        self.closed = threading.Event()
        self.ends = False
        self.reply: Callable[[bytes], bytes] = lambda _data: b"reply"
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        connection, _ = self.server.accept()
        with connection, contextlib.suppress(OSError):
            while data := connection.recv(65536):
                self.received += data
                connection.sendall(self.reply(data))
                if self.ends:
                    break
        self.closed.set()


def take(client: socket.socket, count: int) -> bytes:
    found = b""
    while len(found) < count and (data := client.recv(count - len(found))):
        found += data
    return found


class Gate:
    def __init__(self, path: Path, provider: Provider, gateway: EgressGateway) -> None:
        self.path, self.provider, self.gateway = path, provider, gateway

    @contextlib.contextmanager
    def client(self) -> Iterator[socket.socket]:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(5)
            client.connect(str(self.path))
            client.sendall(f"CONNECT {HOST}:443 HTTP/1.1\r\n\r\n".encode())
            established = b"HTTP/1.1 200 Connection Established\r\n\r\n"
            assert take(client, len(established)) == established
            yield client
        assert self.provider.closed.wait(5)

    @property
    def audit(self) -> list[tuple[str, str]]:
        return list(self.gateway.server.audit)


@pytest.fixture
def gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Gate]:
    provider, connect = Provider(), socket.create_connection
    monkeypatch.setattr(egress, "resolve_destination", lambda _authority, _allowed: ("203.0.113.1", 443))
    monkeypatch.setattr(egress, "_verify_peer", lambda *_args: None)
    monkeypatch.setattr(
        egress.socket, "create_connection", lambda _address, **kw: connect(provider.server.getsockname(), **kw)
    )
    with provider.server, EgressGateway(tmp_path / "gate", frozenset({HOST})) as gateway:
        yield Gate(gateway.path, provider, gateway)


def receive(client: socket.socket) -> bytes:
    """Until the gate closes the connection."""
    found = bytearray()
    with contextlib.suppress(ConnectionResetError):
        while data := client.recv(65536):
            found += data
    return bytes(found)


def test_the_gate_passes_the_message_on_unchanged(gate: Gate) -> None:
    sent = hello()
    with gate.client() as client:
        client.sendall(sent)
        assert take(client, 5) == b"reply"
    assert bytes(gate.provider.received) == sent and gate.audit == [(f"{HOST}:443", "ALLOWED")]


@pytest.mark.parametrize("case", ["a real client with another name", "no TLS"])
def test_nothing_of_a_refused_connection_reaches_the_server(gate: Gate, case: str) -> None:
    with gate.client() as client:
        client.sendall(REFUSED[case][0]())
        assert receive(client) == b""
    assert bytes(gate.provider.received) == b"" and gate.audit == [("redacted", "DENIED")]


# The server asks for a second greeting. A client can bring it to do so, and could name another server then.


@pytest.mark.parametrize("before", [b"", FILLER])
@pytest.mark.parametrize("size", [16, 38, 16 * 1024])
@pytest.mark.parametrize("warning", [b"", b"\x15\3\3\0\2\1\x70"])
@pytest.mark.parametrize("name", [HOST, "evil.example"])
def test_the_name_in_a_second_greeting_is_checked_too(
    gate: Gate, before: bytes, size: int, warning: bytes, name: str
) -> None:
    first, second = records(message(NAMED)), before + records(message((0, names(name))))
    retry = warning + records(answered(RETRY), size)
    gate.provider.reply = lambda _data: retry if len(gate.provider.received) <= len(first) else b"reply"
    with gate.client() as client:
        client.sendall(first)
        assert take(client, len(retry)) == retry
        client.sendall(second)
        rest = take(client, 5) if name == HOST else receive(client)
    good = name == HOST
    assert rest == (b"reply" if good else b"")
    assert bytes(gate.provider.received) == first + (second if good else b"")
    assert gate.audit == [(f"{HOST}:443", "ALLOWED"), *([] if good else [("redacted", "DENIED")])]


@pytest.mark.parametrize(
    "case",
    {
        "early data": b"\x17\3\3\0\1x",
        "two fillers": FILLER * 2 + records(message(NAMED)),
        "another filler": FILLER[:5] + b"\2" + records(message(NAMED)),
        "no name": records(message()),
    }.items(),
    ids=lambda case: case[0],
)
def test_anything_else_in_place_of_a_second_greeting_is_refused(gate: Gate, case: tuple[str, bytes]) -> None:
    first = records(message(NAMED))
    gate.provider.reply = lambda _data: records(answered(RETRY))
    with gate.client() as client:
        client.sendall(first + case[1])  # It does not even wait for the question.
        assert receive(client) in (records(answered(RETRY)), b"")
    assert bytes(gate.provider.received) == first and gate.audit[-1] == ("redacted", "DENIED")


def test_after_an_ordinary_answer_the_rest_is_passed_on(gate: Gate) -> None:
    first, rest = records(message(NAMED)), b"\x17\3\3\0\1x"
    gate.provider.reply = lambda data: records(answered(bytes(32))) if data == first else data
    with gate.client() as client:
        client.sendall(first)
        assert take(client, len(records(answered(bytes(32))))) == records(answered(bytes(32)))
        client.sendall(rest)
        assert take(client, len(rest)) == rest


@pytest.mark.parametrize("answer", [b"", b"\x16\3", b"\x16\3\3\0\x50\2"])
def test_a_server_that_ends_in_its_answer_ends_the_connection(gate: Gate, answer: bytes) -> None:
    gate.provider.ends, gate.provider.reply = True, lambda _data: answer
    with gate.client() as client:
        client.sendall(records(message(NAMED)))
        assert receive(client) == answer


@pytest.mark.parametrize("more", [b"", EARLY])
@pytest.mark.parametrize("begun", [b"", b"\x16\3\3\0\x50"])
def test_a_client_that_leaves_does_not_keep_its_place(gate: Gate, begun: bytes, more: bytes) -> None:
    gate.provider.reply = lambda _data: begun  # And then nothing.
    began = time.monotonic()
    with gate.client() as client:
        client.sendall(hello() + more)
        assert take(client, len(begun)) == begun
        until(lambda: gate.provider.received)
    # `client` also waits until the provider's side is closed.
    until(lambda: gate.gateway.server.admission._value == 8)
    assert time.monotonic() - began < 4


def test_a_client_that_will_send_nothing_more_does_not_keep_its_place(gate: Gate) -> None:
    gate.provider.reply = lambda _data: b""
    with gate.client() as client:
        client.sendall(hello())
        until(lambda: gate.provider.received)
        client.shutdown(socket.SHUT_WR)
        assert receive(client) == b""
        until(lambda: gate.gateway.server.admission._value == 8, seconds=2)


def test_a_client_that_sends_more_while_the_server_is_silent_stays(gate: Gate) -> None:
    answer, late = records(answered(bytes(32))), threading.Event()
    gate.provider.reply = lambda data: answer if late.wait(5) else data
    with gate.client() as client:
        client.sendall(records(message(NAMED)) + EARLY)
        until(lambda: gate.provider.received)
        time.sleep(0.2)
        late.set()
        assert take(client, len(answer)) == answer
        until(lambda: gate.provider.received == records(message(NAMED)) + EARLY)  # Every byte, and in order.


def test_an_answer_that_is_there_when_the_client_leaves_is_no_error() -> None:
    ours, server = socket.socketpair()
    gate_side, client = socket.socketpair()
    with ours, server, gate_side, client:
        assert client_hello._is_there(gate_side, ours, 0)
        server.sendall(b"answer")
        assert client_hello._is_there(gate_side, ours, 5)
        client.close()
        assert client_hello._is_there(gate_side, ours, 5)
        ours.recv(6)
        assert not client_hello._is_there(gate_side, ours, 5)


def test_closing_both_sides_ends_every_wait_at_once() -> None:
    """The gate closes its sockets while others wait for them."""
    pairs = [(*socket.socketpair(), *socket.socketpair()) for _ in range(20)]
    waits = [threading.Thread(target=client_hello._is_there, args=(one, two, 8)) for one, _, two, _ in pairs]
    for wait in waits:
        wait.start()
    time.sleep(0.2)
    for one, _, two, _ in pairs:
        for ours in (one, two):
            ours.shutdown(socket.SHUT_RDWR)
            ours.close()
    until(lambda: not any(wait.is_alive() for wait in waits), seconds=2)
    for _, theirs, _, others in pairs:
        theirs.close()
        others.close()


def test_closing_the_gate_ends_a_wait_at_once(gate: Gate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    waits, is_there = threading.Event(), client_hello._is_there

    def noted(client: socket.socket, server: socket.socket, seconds: float) -> bool:
        waits.set()
        return is_there(client, server, seconds)

    monkeypatch.setattr(client_hello, "_is_there", noted)
    gate.provider.reply = lambda _data: b""
    with EgressGateway(tmp_path / "own", frozenset({HOST})) as gateway, contextlib.ExitStack() as rest:
        client = rest.enter_context(Gate(gateway.path, gate.provider, gateway).client())
        client.sendall(hello())
        assert waits.wait(5)
        time.sleep(0.1)
        stays = rest.pop_all()  # The client. Only the gate closes.
    until(lambda: gateway.server.admission._value == 8, seconds=2)
    stays.close()


def test_a_silent_server_has_a_time_limit(gate: Gate, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_hello, "ANSWER_SECONDS", 1.5)
    gate.provider.reply = lambda _data: b""
    began = time.monotonic()
    with gate.client() as client:
        client.sendall(hello())
        assert receive(client) == b""
    assert 1.4 < time.monotonic() - began < 2.9 and gate.audit[-1] == ("redacted", "DENIED")


def test_a_slow_answer_and_a_pause_after_it_are_no_fault(gate: Gate) -> None:
    """The limit for the greeting ends with it, and the limit for the answer is longer than the one for a greeting."""
    assert client_hello.ANSWER_SECONDS > client_hello.SECONDS + 5
    answer = records(answered(bytes(32)))

    def reply(data: bytes) -> bytes:
        time.sleep(1)
        return answer if data[:1] == b"\x16" else data

    gate.provider.reply = reply
    with gate.client() as client:
        client.sendall(hello())
        assert take(client, len(answer)) == answer
        client.sendall(b"\x17\3\3\0\1x")
        assert take(client, 6) == b"\x17\3\3\0\1x"


def test_what_was_left_of_the_time_for_the_answer_does_not_count_later(
    gate: Gate, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_hello, "ANSWER_SECONDS", 1.0)
    greeting, answer, pauses = hello(), records(answered(bytes(32))), iter([0.8, 1.0])

    def reply(data: bytes) -> bytes:
        time.sleep(next(pauses, 0))
        return answer if data[:1] == b"\x16" else b""

    gate.provider.reply = reply
    rest = bytes(8 * 1024 * 1024)  # More than fits on the way while the server does not read.
    with gate.client() as client:
        client.sendall(greeting)
        assert take(client, len(answer)) == answer
        client.sendall(rest)
        until(lambda: len(gate.provider.received) == len(greeting) + len(rest))


def until(done: Callable[[], object], seconds: float = 5) -> None:
    deadline = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < deadline
        time.sleep(0.02)


def server_context(folder: Path) -> ssl.SSLContext:
    key, now = ec.generate_private_key(ec.SECP256R1()), datetime.now(UTC)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "made up for a test")])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .sign(key, hashes.SHA256())
    )
    private = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    (folder / "both.pem").write_bytes(private + certificate.public_bytes(serialization.Encoding.PEM))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(folder / "both.pem")
    return context


@pytest.mark.parametrize(("version", "curve"), [("TLSv1.3", "secp384r1"), ("TLSv1.3", None), ("TLSv1.2", None)])
def test_a_real_connection_works_also_with_a_second_greeting(
    gate: Gate, tmp_path: Path, version: str, curve: str | None
) -> None:
    context, coming, going = server_context(tmp_path), ssl.MemoryBIO(), ssl.MemoryBIO()
    if curve is not None:  # The client begins with another curve, so the server asks again.
        context.set_ecdh_curve(curve)
    server = context.wrap_bio(coming, going, server_side=True)

    def reply(data: bytes) -> bytes:
        coming.write(data)
        with contextlib.suppress(ssl.SSLWantReadError):
            server.do_handshake()
            server.write(server.read(100).upper())
        return going.read()

    gate.provider.reply = reply
    trusting = ssl.create_default_context()
    trusting.check_hostname, trusting.verify_mode = False, ssl.CERT_NONE
    if version == "TLSv1.2":
        trusting.maximum_version = ssl.TLSVersion.TLSv1_2
    with gate.client() as raw, trusting.wrap_socket(raw, server_hostname=HOST) as client:
        assert client.version() == version
        client.sendall(b"works")
        assert client.recv(100) == b"WORKS"
    asked = gate.provider.received.count(HOST.encode())
    assert asked == (2 if curve else 1)
