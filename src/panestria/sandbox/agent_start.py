"""The first program in the container of an agent: it looks at the mounts, starts the relay and becomes the agent.

Standalone, with the standard library only, mounted read-only. It writes nothing to standard output, because the
messages of the agent go there. What it is told stands in one argument (`agent_container.py`).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

MOUNT_CHANGED, RELAY_UNAVAILABLE = 90, 91  # Exit codes. All that is heard of it, if it does not start the agent.


def main() -> None:
    plan = json.loads(sys.argv[1])
    for path, device, inode in plan["mounted"]:
        found = os.lstat(path)
        if (found.st_dev, found.st_ino) != (device, inode):  # Since the check outside, a link came.
            raise SystemExit(MOUNT_CHANGED)
    starter = os.fork()
    if starter == 0:  # It ends at once, so that the relay belongs to the init process and not to the agent.
        relay = subprocess.Popen(
            [sys.executable, "-I", *plan["relay"]],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={},
            start_new_session=True,
        )
        assert relay.stdout is not None
        os._exit(relay.stdout.readline() != b"NATIVE_PROXY_READY\n")
    if os.waitpid(starter, 0)[1] != 0:
        raise SystemExit(RELAY_UNAVAILABLE)
    os.chdir(plan["folder"])
    os.execve(plan["argv"][0], plan["argv"], plan["env"])


if __name__ == "__main__":
    main()
