"""The first message of a TLS connection, read before anything is passed on: which server does the client name?

The network gate allows connections to a few servers. One address can serve many names, so the name in the TLS message
must be the one that was allowed. Everything here comes from an untrusted program: what is unusual is refused.

What this cannot see: the request inside the encryption, which can name another host again, and a second first message
after the server asked for one. A server that serves only its own names refuses both.
"""

from __future__ import annotations

import socket
import time

MESSAGE_BYTES = 32 * 1024
SECONDS = 5.0
_HANDSHAKE, _CLIENT_HELLO, _SERVER_NAME = 22, 1, 0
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


def read_client_hello(client: socket.socket, expected: str) -> bytes:
    """Read the whole ClientHello, and nothing after it. Return it as it came if it names the ``expected`` server."""
    deadline = time.monotonic() + SECONDS

    def exactly(count: int) -> bytes:
        found = bytearray()
        while len(found) < count:
            left = deadline - time.monotonic()
            if left <= 0:
                raise HelloDenied("client_hello_too_slow")
            client.settimeout(left)
            part = client.recv(count - len(found))
            if not part:
                raise HelloDenied("client_hello_required")
            found += part
        return bytes(found)

    raw, message, wanted = bytearray(), bytearray(), 4
    while len(message) < wanted:  # The message can be spread over several records.
        header = exactly(5)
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
