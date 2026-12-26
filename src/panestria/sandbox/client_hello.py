"""The greeting of a TLS connection, read before it is passed on: which server does the client name?

The network gate allows connections to a few servers. One address can serve many names, so the name in the greeting must
be the one that was allowed. Everything here comes from an untrusted program: what is unusual is refused.

A server can ask for a second greeting (HelloRetryRequest), and a client can bring it to do so. A server may go by the
name in the second one, so that is checked in the same way. What nobody can see here is a request inside the encryption
that names another host once more.

A client that sends data with its first greeting cannot be asked for a second one: what it sent stands in the way.
Then the connection ends. A server has 15 seconds for the beginning of its answer. A client that leaves in that time, or
says that it will send nothing more, ends the connection too.
"""

from __future__ import annotations

import hashlib
import math
import select
import socket
import time

MESSAGE_BYTES = 32 * 1024
SECONDS = 5.0
ANSWER_SECONDS = 15.0
_CHANGE_CIPHER, _ALERT, _HANDSHAKE = 20, 21, 22
_CLIENT_HELLO, _SERVER_HELLO, _SERVER_NAME = 1, 2, 0
_RETRY = hashlib.sha256(b"HelloRetryRequest").digest()  # RFC 8446, 4.1.3: a ServerHello with this in place of a random.
_FILLER = b"\x14\x03\x03\x00\x01\x01"  # A client may send this record before its second greeting.
_HIDDEN_NAMES = frozenset({0xFE0D, 0xFFCE})  # Encrypted ClientHello, also a pretended one, and its predecessor.


class HelloDenied(Exception):
    pass


class _Reader:
    def __init__(self, data: bytes) -> None:
        self.data, self.at = data, 0

    def take(self, count: int) -> bytes:
        found = self.data[self.at : self.at + count]
        if len(found) != count:
            raise HelloDenied("invalid_client_hello")
        self.at += count
        return found

    def number(self, size: int) -> int:
        return int.from_bytes(self.take(size))

    def block(self, size: int) -> _Reader:
        """What a length of ``size`` bytes announces."""
        return _Reader(self.take(self.number(size)))

    @property
    def done(self) -> bool:
        return self.at == len(self.data)

    def end(self) -> None:
        if not self.done:
            raise HelloDenied("invalid_client_hello")


def server_name(message: bytes) -> str:
    """The one server that this ClientHello names, in lower case."""
    outer = _Reader(message)
    if outer.number(1) != _CLIENT_HELLO:
        raise HelloDenied("client_hello_required")
    hello = outer.block(3)
    outer.end()
    hello.take(2 + 32)  # Version and random
    for size in (1, 2, 1):  # Session, cipher suites, compression
        hello.block(size)
    extensions, found = hello.block(2), dict[int, _Reader]()
    hello.end()
    while not extensions.done:
        kind = extensions.number(2)
        if kind in found or kind in _HIDDEN_NAMES:
            raise HelloDenied("server_name_unclear")
        found[kind] = extensions.block(2)
    if _SERVER_NAME not in found:
        raise HelloDenied("server_name_required")
    names = found[_SERVER_NAME].block(2)
    found[_SERVER_NAME].end()
    if names.number(1) != 0:
        raise HelloDenied("server_name_unclear")
    name = names.block(2)
    names.end()  # A second name would let the server choose.
    try:
        return name.data.decode("ascii").lower()
    except UnicodeDecodeError:
        raise HelloDenied("server_name_unclear") from None


def read_client_hello(client: socket.socket, expected: str, *, again: bool = False) -> bytes:
    """Read the whole ClientHello, and nothing after it. Return it as it came if it names the ``expected`` server."""
    deadline = time.monotonic() + SECONDS

    def exactly(count: int) -> bytes:
        try:
            found = _read(client, count, deadline)
        except TimeoutError:
            raise HelloDenied("client_hello_too_slow") from None
        if len(found) < count:
            raise HelloDenied("client_hello_required")
        return found

    raw, message, wanted = bytearray(), bytearray(), 4
    while len(message) < wanted:  # The message can be spread over several records.
        header = exactly(5)
        if again and not raw and header == _FILLER[:5]:
            raw += header + exactly(1)
            if raw != _FILLER:
                raise HelloDenied("client_hello_required")
            continue
        size = int.from_bytes(header[3:])
        if header[0] != _HANDSHAKE or header[1] != 3 or not 1 <= size <= 16 * 1024:
            raise HelloDenied("client_hello_required")
        body = exactly(size)
        raw += header + body
        message += body
        if len(message) >= 4:
            wanted = 4 + int.from_bytes(message[1:4])
        if len(raw) > MESSAGE_BYTES or wanted > MESSAGE_BYTES:
            raise HelloDenied("client_hello_too_long")
    if server_name(bytes(message)) != expected:
        raise HelloDenied("server_name_denied")
    return bytes(raw)


def pass_answer(server: socket.socket, client: socket.socket) -> bool:
    """Pass on the beginning of the server's answer. Return whether the server asks for a second ClientHello."""
    deadline, message, wanted = time.monotonic() + ANSWER_SECONDS, bytearray(), 38
    while len(message) < wanted:  # The kind, the length, the version and the random. It can come in small records.
        header = _read(server, 5, deadline, client)
        client.sendall(header)
        if len(header) < 5 or header[0] not in (_CHANGE_CIPHER, _ALERT, _HANDSHAKE):
            return False
        body = _read(server, int.from_bytes(header[3:]), deadline, client)
        client.sendall(body)
        if header[0] == _HANDSHAKE:
            message += body
        if message and message[0] != _SERVER_HELLO:
            return False
        if message[6:38] == _RETRY:  # The client answers only when it has the whole question.
            wanted = min(4 + int.from_bytes(message[1:4]), MESSAGE_BYTES)
    return message[6:38] == _RETRY


def _read(source: socket.socket, count: int, deadline: float, other: socket.socket | None = None) -> bytes:
    """Fewer bytes than ``count`` only when the source has ended. When the ``other`` side has left, nobody waits."""
    found = bytearray()
    while len(found) < count:
        if other is not None and not _is_there(other, source, deadline - time.monotonic()):
            raise HelloDenied("client_left")
        left = deadline - time.monotonic()  # Read again after the wait, or the time would count twice.
        if left <= 0:
            raise TimeoutError
        source.settimeout(left)
        part = source.recv(count - len(found))
        if not part:
            break
        found += part
    return bytes(found)


def _is_there(client: socket.socket, server: socket.socket, seconds: float) -> bool:
    """Wait for the server. False when the client leaves first, so that it does not keep its place in the gate."""
    # `poll`, because `epoll` can miss that the gate closes both. What the client sends does not matter here.
    watch, answer, its_end = select.poll(), server.fileno(), client.fileno()
    watch.register(answer, select.POLLIN)
    watch.register(its_end, select.POLLRDHUP)
    ready = {number for number, _ in watch.poll(max(0, math.ceil(seconds * 1000)))}
    return answer in ready or its_end not in ready
