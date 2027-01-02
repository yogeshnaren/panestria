"""The program of a gate as it is, only that every way out leads to the server of a test. Mounted in its place.

What is not allowed is refused as always, and the test hears of everything that the gate is asked for.
"""

import json
import pathlib
import socket
import sys

sys.path[:0] = ["/panestria/code", "/panestria/real"]
import gate_start  # noqa: E402  The real one.

from panestria.sandbox import egress  # noqa: E402

told = json.loads(pathlib.Path("/panestria/lead.json").read_text())
real = egress.resolve_destination


class Sockets:
    """The gate's `socket` module, with another way out."""

    def __getattr__(self, name):
        return getattr(socket, name)

    def create_connection(self, _address, **kwargs):
        return socket.create_connection(tuple(told["server"]), **kwargs)


def resolve(authority, allowed):
    with socket.create_connection(tuple(told["test"]), timeout=5) as test:
        test.sendall(authority.encode() + b"\n")
        test.recv(1)  # Then it is written down.
    return ("203.0.113.1", 443) if authority.removesuffix(":443") in allowed else real(authority, allowed)


egress.resolve_destination, egress._verify_peer, egress.socket = resolve, lambda *_: None, Sockets()
gate_start.main()
