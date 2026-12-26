"""A stand-in for `claude -p` with JSON messages: it plays the steps of one scenario. It is not Claude Code.

Each step is `["expect", kind]`, where the kind is `user`, `answer` or the subtype of a control request; `["done"]` or
`["refuse"]` for the last control request; `["read"]`, which repeats the last message of the owner as read;
`["say", message]`, `["raw", text]`, `["sleep", seconds]` or `["exit", code]`. `$THREAD` is the id that the program got.
After the last step it records what it still receives.
"""

import json
import sys
import time

steps, record, thread_id = open(sys.argv[1]).read(), open(sys.argv[2], "a"), sys.argv[-1]
last = {}


def say(message):
    sys.stdout.write((message if isinstance(message, str) else json.dumps(message)) + "\n")
    sys.stdout.flush()


for step, *rest in json.loads(steps.replace("$THREAD", thread_id)):
    if step == "expect":
        line = sys.stdin.readline()
        if not line:
            sys.exit(3)
        last = json.loads(line)
        record.write(line)
        record.flush()
        kinds = {"control_request": last.get("request", {}).get("subtype"), "control_response": "answer"}
        if kinds.get(last["type"], last["type"]) != rest[0]:
            sys.exit(4)
        if last["type"] == "control_response":
            say(last)  # As the real program does.
    elif step in ("done", "refuse"):
        subtype = "success" if step == "done" else "error"
        say({"type": "control_response", "response": {"subtype": subtype, "request_id": last["request_id"]}})
    elif step == "read":
        say(last | {"isReplay": True, "session_id": thread_id})
    elif step in ("say", "raw"):
        say(rest[0])
    elif step == "sleep":
        time.sleep(rest[0])
    elif step == "exit":
        sys.exit(rest[0])
while line := sys.stdin.readline():
    record.write(line)
    record.flush()
