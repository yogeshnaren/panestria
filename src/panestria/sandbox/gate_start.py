"""The program in the container of a gate (`agent_gate.py`): the way from one agent to the servers of its vendor.

Mounted read-only together with `egress.py` and `client_hello.py`, with the standard library and nothing else. It has no
file, no key and no name of the owner. It ends when its input ends, so it never outlives the server that opened it.
"""

from __future__ import annotations

import fcntl
import ipaddress
import json
import socket
import struct
import sys
import threading

CODE = "/panestria/code"  # Where the two other files are, in folders with the names of their packages.
PORT = 18080
READY = "GATE_READY"  # With the address, the only line that it ever writes.
_ADDRESS_OF = 0x8915  # SIOCGIFADDR


def _address_in(network: ipaddress.IPv4Network) -> str:
    """The one of this container in the network that it shares with the agent. It must not listen in the other one."""
    found = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as asking:
        for _, name in socket.if_nameindex():
            try:
                answer = fcntl.ioctl(asking, _ADDRESS_OF, struct.pack("256s", name.encode()))
            except OSError:
                continue  # An interface without an address.
            found.append(socket.inet_ntoa(answer[20:24]))
    (address,) = (each for each in found if ipaddress.IPv4Address(each) in network)
    return address


def main() -> None:
    sys.path.insert(0, CODE)
    from panestria.sandbox import egress

    told = json.loads(sys.argv[1])
    address = _address_in(ipaddress.IPv4Network(told["network"]))
    with egress.NetworkGateway((address, PORT), egress.Connect) as gate:
        gate.open_to(frozenset(told["hosts"]), egress.THREAD)
        threading.Thread(target=gate.serve_forever, daemon=True).start()
        print(READY, address, flush=True)
        while sys.stdin.buffer.read(1024):
            pass


if __name__ == "__main__":
    main()
