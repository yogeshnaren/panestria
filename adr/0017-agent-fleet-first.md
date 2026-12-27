# 0017: Build the agent fleet first

Status: accepted owner decision (2026-12-25). Implementation pending; no code changes in this record.

Changed on 2026-12-26 by [ADR 0018](0018-two-real-threads-first.md): two real threads come before anything else, macOS
is part of the first launch, and step 4 begins with a local extension for the Claude desktop app.

## Context

The specification describes one control plane for many agents, across the owner's
subscriptions. The only vendor agent in the code is Claude Code, and recent work went into Ask, setup and
speed. ADR 0016 (proposed) would move Codex and two-worker plans behind flags. The
phased plan leaves further harnesses, routing, shared context, voice, computer use and
self-improvement to R4-R7. On 2026-12-25 the owner said that this is the wrong product
and asked for the agent and subscription features first. This record is the separate
owner decision that AGENTS.md requires, for the items named below only.

## Decision

The owner approved this order, and approved moving the R4-R7 items named in it forward:

1. **Fleet.** Start, message, stop and resume threads in Claude Code, Codex, Cursor and
   Copilot, on any repository, including private ones, from one home screen. Each
   thread works in its own copy of the project.
2. **Lead agent.** The owner gives a goal. The lead splits the work, picks agents by
   remaining quota and strength, watches them, and brings the owner only decisions. It
   can propose. It cannot approve anything.
3. **Shared memory** for every agent.
4. **A connector** through which ChatGPT, Claude, Dots and Duet can hand over work and
   read its status.
5. **Phone approvals and scheduled work**, then voice, computer control, skills and
   self-improvement.

Ask becomes one panel.

ADR 0016 is still only proposed. The order above comes first, and overrides its decision 2
only where that puts Codex, multi-agent work, the phone or background work behind flags
until Release 2.

## What does not change

- Each vendor's official program runs with the owner's own sign-in. Panestria never
  reads, stores or forwards those credentials, and never pools accounts.
- ADR 0010: an agent program runs inside the OS sandbox. A thread does not reach a real
  repository before that is in place for its vendor.
- ADR 0011: the rules for private repositories. `CONFIDENTIAL` and `RESTRICTED` work
  never reaches a vendor.
- Exact approval, independent checks and protected merge.
- The rest of ADR 0016: setup, backup, restore and upgrade, the release gate, the external
  beta and the external security review.
- Plan item 0.5: whether automated use of a Claude subscription is permitted is still to be
  confirmed, and that comes before the container work for Claude Code. Every other vendor
  needs its terms checked and the owner's consent before its first real thread.
- This record passes no gate. R1-R3 evidence, the 14-day trial and MVP acceptance stay
  open. `sota_implementation_authorized` in the phase tracker stays false, because it stands
  for all of R4-R7. Several computers and macOS are not part of this order.

## Consequences

- The worker contract planned in ADR 0008 has `supports_resume=False` and is for one bounded
  job. Threads need messages and resume, so they get a second contract beside it. The
  thread adapter for Codex does not complete AOS-024 or ADR 0008; both stay open. It uses
  `codex app-server`, which Codex itself calls experimental, so version and binary are
  pinned. See [the design](../docs/design/127-AGENT-THREADS.md).
- Dots and Duet have no official interface that Panestria could call, as far as a search
  on 2026-12-25 showed. They can only call Panestria, which needs a public address. Panestria
  listens on this computer only, so step 4 needs its own security decision first.
