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

A vendor that cannot do something says so in its capabilities. Nothing is imitated.

## States

`IDLE`, `WORKING`, `NEEDS_YOU`, `FAILED`, `CLOSED` and `UNKNOWN`. `UNKNOWN` means that
contact was lost while a turn was running. It is never shown as finished or as stopped,
and nothing is sent again without the owner.

## Vendors

| Vendor | Interface | Seen on 2026-12-25 |
|---|---|---|
| Codex | `codex app-server`, JSON messages over stdio | 0.163.0; marked experimental by its own help |
| Claude Code | `claude -p` with JSON streams in both directions | 2.1.273 |
| Cursor | `cursor-agent --print` with JSON output and `--resume` | 2026.05.04 |
| Copilot | not examined yet | installed |

Each version is pinned. A newer one is refused until its tests pass.

## Rules

- **Approvals.** A request reaches the owner with the exact command or change. An
  approval is for one request. Panestria never sends an answer that also allows later
  requests. A request of an unknown kind is refused.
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
