# Agent threads

**Status:** design, 2026-12-25. Implements step 1 of [ADR 0017](../../adr/0017-agent-fleet-first.md).

A thread is one continuing conversation with one agent, in one copy of one project. The
owner can send it more messages, answer its questions, stop it and come back to it.

## One contract for every vendor

| Operation | Meaning |
|---|---|
| `open` / `resume` | Start a thread, or continue one by the vendor's own thread id |
| `send` | Give the agent a message; starts a turn |
| `steer` | Add a message to the turn that is running, where the vendor supports it |
| `interrupt` | Stop the running turn |
| `answer` | Allow or refuse one waiting request |
| `limits` | What the vendor says about remaining quota, or "unknown" |
| `events` | What happened, in one common form |
| `close` | End the program and its container, also when the vendor ignores `interrupt` |

A vendor that cannot do something says so in its capabilities. Nothing is imitated. If a
vendor cannot hold an action until it is answered, its threads get no write and no shell
tools, or the vendor stays unavailable. Modes that allow everything (`--force`, `--yolo`,
bypassed permissions) are never used.

## States

`IDLE`, `WORKING`, `NEEDS_YOU`, `FAILED`, `CLOSED` and `UNKNOWN`. `UNKNOWN` means that
contact was lost while a turn was running. It is never shown as finished or as stopped,
and nothing is sent again without the owner. To leave `UNKNOWN`, Panestria first confirms
that the old program and its container are gone. The owner then decides about a resume.

## Vendors

| Vendor | Interface | Seen on 2026-12-25 |
|---|---|---|
| Codex | `codex app-server`, JSON messages over stdio | 0.163.0; marked experimental by its own help |
| Claude Code | `claude -p` with JSON streams in both directions | 2.1.273 |
| Cursor | `cursor-agent --print` with JSON output and `--resume` | 2026.05.04; this mode has write and shell tools and does not ask, see above |
| Copilot | not examined yet | installed |

Each program is pinned by version and by hash. A newer one is refused until its tests pass.

## Rules

- **Approvals.** A request reaches the owner with the exact command or change. An
  approval is for one request, used once, and bound to the exact action, owner, project,
  thread, turn, policy version and an end time. Panestria never sends an answer that also
  allows later requests. A request of an unknown kind is refused.
- **Who answers.** Only the owner. A lead agent, another agent or a connected program can
  propose but never answers.
- **What ends a request.** The end or stop of the turn, lost contact, a restart and a
  resume cancel all waiting requests.
- **Resume.** Only a thread that Panestria recorded, with the same owner, project, vendor
  and copy. Grant, policy, pin and sandbox are checked again first.
- **Data.** Until step 6, threads work on `PUBLIC` projects only. After it, each `open` and
  each `resume` is one run in the sense of ADR 0011, with its own export manifest and
  approval. Messages and attachments follow the same class rule and secret scan as files.
  Cursor and Copilot each need their own privacy destination and list of allowed hosts.
- **Work leaves the copy** only through independent checks, exact approval and protected
  merge.
- **Isolation.** The adapter receives a launch that is already approved. It does not
  choose the program, the folder or the environment. Real use needs the container of
  ADR 0010 around it.
- **Limits.** Message size, waiting time and stored text are bounded. Text from an agent
  is data and gives no permission.
- **Quota.** "Unknown" stays "unknown". It is never shown as empty or as unlimited.

## Order of work

1. The contract and the Codex adapter, tested against a stand-in program.
2. Threads and events in PostgreSQL.
3. The container launch, then a first real thread, with the owner's consent.
4. The home screen.
5. Claude Code, Cursor and Copilot.
6. Private repositories under ADR 0011.

## What the real Codex does

Tried on 2026-12-25 with Codex 0.163.0, without a network, an account or a model call:

- A thread that starts with a writable sandbox makes Codex trust the project by itself. It
  then loads the project's `.codex/config.toml`. A test project used that to open the
  network, to add a writable folder and to start a program outside the sandbox, before any
  approval. So a thread starts **read-only**, and each turn carries its exact limits. The
  same project then got none of the three.
- Codex reports the limits that a thread and a turn really have. Any other limits than the
  ones that were set stop the thread.
- The request to change files does not contain the change. It is matched with the change
  that Codex announced before. A change that cannot be shown completely is refused.
- Codex answers a message about 40 ms before its turn can be stopped. Stop and steer wait
  for the notice that the turn began.

`tests/integration/test_codex_threads_live.py` repeats this with the installed Codex.
