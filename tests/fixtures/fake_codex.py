"""A stand-in for `codex app-server`: it plays the steps of one scenario. It is not Codex.

Each step is `["expect", method]`, `["answer", result]`, `["refuse", text]`, `["say", message]`, `["raw", text]`,
`["part", text]` (no end of line), `["goodbye", message]` (said when it is told to end), `["sleep", seconds]`,
`["child", seconds]` (ends, but a child in its own session keeps the output open),
`["run", command]` (as an allowed command: it has every right that this program has), `["deaf", seconds]` (does not end
when it is told to, and does not notice the end of its input) or `["exit", code]`.
After the last step it records what it still receives.
"""

import json
import signal
import subprocess
import sys
import time

steps, record = json.loads(open(sys.argv[1]).read()), open(sys.argv[2], "a")
last = {}


def say(message):
    sys.stdout.write((message if isinstance(message, str) else json.dumps(message)) + "\n")
    sys.stdout.flush()


for step, *rest in steps:
    if step == "expect":
        line = sys.stdin.readline()
        if not line:
            sys.exit(3)
        last = json.loads(line)
        record.write(line)
        record.flush()
        if last.get("method") != rest[0]:
            sys.exit(4)
    elif step == "answer":
        say({"id": last["id"], "result": rest[0]})
    elif step == "refuse":
        say({"id": last["id"], "error": {"code": -32600, "message": rest[0]}})
    elif step in ("say", "raw"):
        say(rest[0])
    elif step == "part":
        sys.stdout.write(rest[0])
        sys.stdout.flush()
    elif step == "goodbye":
        signal.signal(signal.SIGTERM, lambda *_, message=rest[0]: (say(message), sys.exit(0)))
    elif step == "sleep":
        time.sleep(rest[0])
    elif step == "child":
        subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({rest[0]})"], start_new_session=True)
        sys.exit(0)
    elif step == "run":
        subprocess.run(["bash", "-c", rest[0]], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    elif step == "deaf":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        time.sleep(rest[0])
    elif step == "exit":
        sys.exit(rest[0])
while line := sys.stdin.readline():
    record.write(line)
    record.flush()
