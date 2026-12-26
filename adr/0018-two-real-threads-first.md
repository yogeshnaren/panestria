# 0018: Two real agent threads first, on Mac and Linux

Status: accepted owner decision (2026-12-26). It changes [ADR 0017](0017-agent-fleet-first.md), and decision 3
of [ADR 0016](0016-self-hosted-release-1-scope.md), which is still proposed. No code changes in this record.

## Context

ADR 0017 put the agent fleet first. On 2026-12-26 no real agent thread had run yet, some parts of the fleet were still
in open drafts, and Release 1 was planned for Linux only. The owner approved the new design and made eight changes to
the plan.

## Decision

1. **Agents first.** One real Codex thread, then one real Claude Code thread, before anything else. Cursor, Copilot
   and the later steps of ADR 0017 come after both.
2. **Ask, memory commands and speed work are paused**, unless one of them blocks those two threads.
3. **Mac and Linux from the start, Windows next.** The safe container is built for both. This replaces the
   Linux-only launch.
4. **The owner's message about the interface is part of the plan**, with a test for each part. See
   [section 16 of the phased plan](../docs/PANESTRIA_PHASED_IMPLEMENTATION_PLAN.md#16-the-interface-in-the-owners-words).
5. **A range of agent versions.** Panestria accepts a range for each agent instead of one version. A daily job tests
   each new version.
6. **The local model is chosen by the hardware**, and Panestria offers to use the graphics card. This replaces
   decision A of the efficiency plan, which was "no".
7. **The Claude desktop app is connected by a local extension.** Duet, and the web and phone versions of the chat
   apps, wait until after the launch. For step 4 of ADR 0017 this means: the extension first. Nothing is decided about
   ChatGPT and Dots.
8. **The README leads with running agents.** It says what works today and what does not.

The new page is built for the laptop first, with one view of all agents and projects. Panestria's own page on the phone
shows the same list and changes nothing until step 5 of ADR 0017.

## What this does not decide

- It approves no spending, no extra model use and no step in any account.
- It does not cover removing the Codex files that are left in the Panestria folder on the owner's computer.
- The two real threads still wait for the same things as before:

| Thread | It waits for |
|---|---|
| Codex | an independent security review of the container; a check of the vendor's terms; the owner's own sign-in; then one test in a throwaway project |
| Claude Code | first the open question whether automated use of a Claude subscription is permitted (plan item 0.5); then its own container, which does not exist yet, and an independent review of that; a sign-in by the owner; the owner's own yes to that one thread |

- The gates, the 14-day trial, the external beta and the external security review stay as they are.

## A plan for it

**This part is the author's plan. The owner has not decided it.** Repairs of security problems and of things that are
broken would also go on during the pause. That is a proposal too.

**The page is built now,** because the owner answers the agent of the first real thread there. What that thread does not
need can come later.

**The container changes before its security review**, because otherwise the review would have to be repeated. That makes
the way to the first Codex thread longer. To keep it short, only what the review looks at changes first: the first two
rows of this table. The others can come after the first thread on Linux. What changes in the container after the review
is reviewed again.

What is known to be bound to Linux on 2026-12-26:

| Today | Why it is a problem on a Mac | Plan |
|---|---|---|
| The only way out is a socket file of the computer, shared with the container | On a Mac, Docker runs in a virtual machine. A socket of the Mac cannot be expected to work in there | The gate becomes a small container of its own. The agent's container has only a network that reaches the gate, and neither the internet nor the computer. The same on every system |
| The container compares the device and file numbers of what it was given | They are not the same inside of a virtual machine | Another proof that nothing was exchanged. It has to be found and tested |
| The vendor's program is copied from the owner's computer | A Mac has the Mac version, and the container needs the one for Linux | Get the vendor's Linux version for this processor, with the owner's yes to the download |
| The local model runs the computer's own Linux Ollama in a container, and the graphics card is reached through a Linux library of Nvidia | A Mac has another Ollama and another kind of graphics card, which containers cannot use | Decisions 3 and 6 need a design together: on a Mac probably Ollama as the Mac runs it, outside of a container |
| About 25 files use functions that only Linux has: processes, locks, files | They do not exist, or have another name | One module for each system behind one interface |
| It starts at login through systemd, and Docker Desktop is refused | A Mac has launchd, and usually Docker Desktop | Both are supported |

The first row would change points 1 and 2 of [ADR 0010](0010-native-cli-os-sandbox-and-sni.md), which ask for a
container without any network and a gate on the computer. So it needs a decision of the owner. The network must not reach
the computer either: in an ordinary internal network of Docker, a container can still reach services of the computer
([Docker's page](https://docs.docker.com/engine/network/port-publishing/)).

**What can be tested, and where.** Everything without a container can run on GitHub's Mac machines. Containers
cannot run on the ones with Apple processors, because
[GitHub does not support virtual machines there](https://docs.github.com/en/actions/reference/runners/github-hosted-runners).
So for Apple processors, the container needs a real Mac. GitHub also has Macs with Intel processors; nobody has tried
those. Until the tests have run on a Mac, Panestria does not say that it works there.

**Versions.** The range starts at the oldest version that passes the tests of the adapter. Every day, a job without any
account and any model looks for new versions and runs those tests with a stand-in for the vendor. A version that fails
is taken out of the range, and a version that is newer than the last test stays refused until it has passed, as design
127 says. How a program is proven to be the vendor's own, without a fixed list of its checksums, needs a design first.
Until then the exact version stays.

**The local extension** is an [MCP bundle](https://claude.com/docs/connectors/building/mcpb) that the owner installs with
one click. It talks only to the Panestria on the same computer. It can hand over work and read its status. It cannot
approve anything, and it needs no public address. Whether the Claude desktop app takes such an extension on Linux has
to be tried.
