"""Record how the production DockerSandbox classifies real kills, one row per run.

Diagnostic only; not a test and not part of any CI lane. Each run is one real
DockerSandbox.run with the AOS-008 limits (128 MiB, wall 20 s, or 2 s for the
deadline case) in a fresh temporary workspace; the runner removes each
container by its exact ID. Cases:

    memory    allocate 384 MiB            -> expect memory_limit
    deadline  sleep past wall_seconds     -> expect deadline_exceeded
    cancel    cancel after 1.5 s          -> expect cancelled
    selfkill  the worker SIGKILLs itself  -> expect process_failed

Options, as environment variables:

    BUSY_THREADS=1        this many Python threads compute all the time in the
                          controller's own process, so its watch thread waits
    CGROUP_PARENT=PARENT  docker create gets --cgroup-parent PARENT, as if the
                          daemon had another parent than Docker's default
    NO_CGROUP_WATCH=1     hide the host's cgroups from the runner, which gives
                          the classification from Docker's OOMKilled alone

    python runner_classification.py RUNS memory[,deadline,cancel,selfkill]
"""

import json
import os
import sys
import tempfile
import threading
from pathlib import Path

import panestria.sandbox.runner as runner
from panestria.sandbox.profiles import SandboxProfile

PROGRAMS = {
    "memory": "x=bytearray(384*1024*1024)",
    "deadline": "import time; time.sleep(60)",
    "cancel": "import time; time.sleep(60)",
    "selfkill": "import os,signal; os.kill(os.getpid(), signal.SIGKILL)",
}


class Sandbox(runner.DockerSandbox):
    def _docker(self, args, **kwargs):
        if args[0] == "create" and (parent := os.environ.get("CGROUP_PARENT")):
            args = ["create", "--cgroup-parent", parent, *args[1:]]
        return super()._docker(args, **kwargs)


def compute():
    while True:
        sum(range(1000))


def main():
    if os.environ.get("NO_CGROUP_WATCH"):
        runner.CGROUP_ROOT = Path("/nonexistent-cgroup-root")
    for _ in range(int(os.environ.get("BUSY_THREADS", "0"))):
        threading.Thread(target=compute, daemon=True).start()
    for case in sys.argv[2].split(","):
        for run in range(int(sys.argv[1])):
            with tempfile.TemporaryDirectory() as directory:
                worker = Path(directory) / "attempts" / "worker"
                worker.mkdir(parents=True)
                profile = SandboxProfile(
                    uid=os.getuid(),
                    gid=os.getgid(),
                    memory_bytes=128 * 1024**2,
                    wall_seconds=2 if case == "deadline" else 20,
                    output_bytes=2048,
                )
                cancel = threading.Event()
                timer = threading.Timer(1.5, cancel.set) if case == "cancel" else None
                if timer:
                    timer.start()
                try:
                    receipt = Sandbox(worker.parent).run(
                        worker, ("/usr/local/bin/python", "-u", "-c", PROGRAMS[case]), profile, cancel=cancel
                    )
                finally:
                    if timer:
                        timer.cancel()
            row = [case, run, receipt.reason, receipt.exit_code, receipt.oom_killed, receipt.cgroup_oom_kills]
            print(json.dumps(row), flush=True)


if __name__ == "__main__":
    main()
