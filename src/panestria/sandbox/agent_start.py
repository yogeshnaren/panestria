"""The first program in the container of an agent: it looks at the mounts and the network, and becomes the agent.

Standalone, with the standard library only, mounted read-only. It writes nothing to standard output, because the
messages of the agent go there. What it is told stands in one argument (`agent_container.py`).
"""

from __future__ import annotations

import json
import os
import socket
import sys
from pathlib import Path

# Exit codes. All that is heard of it, if it does not start the agent.
MOUNT_CHANGED, GATE_UNAVAILABLE, NETWORK_OPEN = 90, 91, 92
_NET = Path("/proc/net")


def _leads_out() -> bool:
    """Whether a packet could leave by any other way than to a neighbour in the one network of this container."""
    routes = [line.split()[1:3] for line in (_NET / "route").read_text().splitlines()[1:]]
    if len(routes) != 1 or int(routes[0][0], 16) == 0 or int(routes[0][1], 16) != 0:  # Where to, and through whom.
        return True
    newer = _NET / "if_inet6"  # Without IPv6, there is no such file.
    return newer.exists() and any(line.split()[-1] != "lo" for line in newer.read_text().splitlines())


def main() -> None:
    plan = json.loads(sys.argv[1])
    for path, device, inode in plan["mounted"]:
        found = os.lstat(path)
        if (found.st_dev, found.st_ino) != (device, inode):  # Since the check outside, a link came.
            raise SystemExit(MOUNT_CHANGED)
    if _leads_out():
        raise SystemExit(NETWORK_OPEN)
    try:
        socket.create_connection(tuple(plan["gate"]), timeout=5).close()
    except OSError:
        raise SystemExit(GATE_UNAVAILABLE) from None
    os.chdir(plan["folder"])
    os.execve(plan["argv"][0], plan["argv"], plan["env"])


if __name__ == "__main__":
    main()
