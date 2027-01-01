# Panestria

Panestria is being built to run your coding agents for you, on your own computer. You say what you want in plain words.
An agent such as Codex or Claude Code works on it, in its own copy of your project and in a closed container. You see
all agents and projects in one place, and you decide what an agent may do beyond that.

> **Status: alpha, no release yet. This is what Panestria is being built for. No real agent thread has run yet.** The
> table says what exists. A thread with Codex on Linux can be started, but that is tested only with a stand-in for Codex.
> Do not use it for real work yet. There has been no external security review and no trial with other users. See
> [what is missing](#what-is-missing).

## Run agents

| Part | Today |
|---|---|
| Threads: conversations with one agent, that you can start, message, stop and continue | Built, with a page for the laptop, and one for the phone that only shows the work. `panestria serve` shows them and starts the agents, so far only Codex on Linux |
| A copy of your project for each thread, so that agents work in the copy and not in your folder | Built. Only the container below makes sure of it |
| A question before an agent changes a file or runs a command that can change something. Your yes counts for that one request | Built |
| A closed container for each agent. It reaches only the servers of the agent's maker | A first version for Codex on Linux is written. It is to be changed so that it can work on a Mac too. After that comes an independent security review |
| Codex | First. By [our reading of its maker's terms](docs/design/127-AGENT-THREADS.md#what-the-terms-of-openai-say), a first test is possible. It waits for that review, a sign-in, and then one real thread |
| Claude Code | Second. [Its maker's terms](docs/design/127-AGENT-THREADS.md#what-the-terms-of-anthropic-say) leave open whether a private subscription may be used this way. It needs an answer from Anthropic, and then a container of its own |
| The Claude desktop app | [An extension](docs/design/128-CLAUDE-DESKTOP.md) hands work to Panestria, where it waits until you start it. Written, but not tried in the real app yet |
| Cursor and Copilot | After these two |
| Mac | Planned for the first release, not built yet. Windows is next |

**An agent sends your task and the code that it reads to its maker,** such as OpenAI or Anthropic. At first, threads are
for public projects only. Your agents run with your own accounts, through the programs of their makers. Panestria
shares no account and buys nothing. Read more in [the design](docs/design/127-AGENT-THREADS.md) and
[the order of work](adr/0018-two-real-threads-first.md).

## What you can use today

**Build** (experimental, for public code only). Claude Code works on one task. It runs on your computer with its own
tools turned off. The only thing it can do is send a command to a container. That container has no network and no
sign-in, and of your files only a copy of the project that you chose. The checks run in a second container. You see the
exact difference and approve or refuse it. Nothing is merged without you. **Build sends your task and code from
that project to Anthropic,** because Claude Code needs them. Whether a private Claude subscription may be used for this is
[still open](docs/design/127-AGENT-THREADS.md#what-the-terms-of-anthropic-say). Only Anthropic can answer that.

**Mission Control.** A dashboard in your browser. There are also commands and a terminal application.

**Ask.** Your question goes to a model on your computer, never to a cloud service. The answer uses the
memories that you saved. Panestria notes which memories were used, but does not keep the text of the
answer.

**Remember.** You [save, correct and forget memories](docs/user/MEMORY.md). Panestria saves none by itself.
When you correct one, answers use the new version, and the old one stays in the history. You can also
[delete a memory for good](docs/user/MEMORY.md).

## What you need

Until the first release, you build the program file yourself. That also needs Git, Node 22.12 or a newer 22, and
uv in exactly version 0.12.3. The [runbook](docs/operations/RUNBOOK-AND-RELEASE.md#install-from-a-wheel) shows how.

- Linux on x86-64, for now: Ubuntu 22.04, Ubuntu 24.04 or Debian 12, and a normal user account. Panestria refuses to run
  as root.
- 4 processor threads, 8 GB of memory and about 7 GB of free disk space. You need no graphics card. For an
  answer, about 4.5 GB of the memory must be free, and a laptop must be plugged in
  unless you [allow answers on battery](docs/user/TROUBLESHOOTING.md).
  A smaller computer runs Panestria without the local model, and so without Ask.
- [Docker Engine](https://docs.docker.com/engine/install/) 25 or newer, and 28 or newer for agents. Your user must be
  allowed to use it.
  Whoever may use Docker can take over the computer, so give that right only to people you trust. Rootless
  Docker, Docker Desktop and Docker from the snap store do not work.
- [uv](https://docs.astral.sh/uv/getting-started/installation/). It brings Python 3.12 along if you do not
  have it.
- [Ollama](https://ollama.com), which runs the model. Panestria is tested with version 0.7.1.
  [Getting started](docs/user/GETTING-STARTED.md) has the command for this version. Without a graphics card, you can
  [delete most of its files](docs/operations/OLLAMA-WITHOUT-GPU.md).
- Only for Build: Claude Code in exactly version 2.1.273, signed in with your own account. Build starts
  it for you, so read [Anthropic's rules for that](https://code.claude.com/docs/en/legal-and-compliance) first.

## Start

Follow [Getting started](docs/user/GETTING-STARTED.md). In short:

```bash
panestria setup
panestria serve
```

`panestria setup` shows what it has to download and asks first. `panestria doctor`
tells you what is missing and how to fix it.

| You want to | Read |
|---|---|
| install, set up and ask the first question | [Getting started](docs/user/GETTING-STARTED.md) |
| start it with the computer | [Run as a service](docs/user/RUN-AS-A-SERVICE.md) |
| save your data, or move to another computer | [Backup and restore](docs/user/BACKUP-AND-RESTORE.md) |
| save what it should remember | [Memory](docs/user/MEMORY.md) |
| use the dashboard | [The owner app](docs/testing/OWNER_APP.md) |
| let Claude Code work on public code | [Build](docs/testing/OWNER_BUILD_CLI.md), which still needs a checkout of this repository |
| solve a problem | [What to do when something does not work](docs/user/TROUBLESHOOTING.md) |
| know what is protected, and what is not | [Security](SECURITY.md) |

## Your data

Your data is stored on your computer: in a PostgreSQL database in Docker, and in files in
`~/.local/share/panestria` and `~/.local/state/panestria`. Build has a folder of its own, which you choose.
There is no account, and Panestria sends no usage data. The server listens on `127.0.0.1` only.

**Ask sends nothing** and works without the internet. **Build sends your task and code from the project to
Anthropic.** Apart from that, Panestria uses the internet only for the downloads that you confirm, and for
features that are off until you turn them on, such as research. These
features, also the phone view, have their own pages in [docs/testing](docs/testing).

## What is missing

- **No real agent thread has run yet.** [Run agents](#run-agents) says what each part waits for.
- **Build works with public code only**, and one version of Claude Code. Support for private repositories is
  planned.
- **The local model is small** (1.5 billion parameters). It is good at finding and repeating what you saved.
  It is weak at reasoning and general knowledge, and it can be wrong.
- **No external security review.**
- **Linux on x86-64 only, for now.** Mac is planned for the first release. The whole way from the installation to
  an answer was tried on Ubuntu 22.04, and not yet on a freshly installed computer. The downloads of `panestria setup` themselves are not tested yet.

The [plan for the first release](docs/project/PRODUCTION-READINESS-PLAN.md) lists what is done and what is
open.

## Speed

Every number comes from a command in this repository that you can repeat: `make perf` and `make perf-ask`.
[The efficiency plan](docs/project/EFFICIENCY-PLAN.md) has the results, the computer they come from, and what
did not get faster.

## Help and contribute

Read [CONTRIBUTING.md](CONTRIBUTING.md) and [Development](docs/DEVELOPMENT.md). Report a security problem
[in private](SECURITY.md#report-a-problem), not in an issue.

MIT licence, see [LICENSE](LICENSE). What Panestria took from other projects is in
[CREDITS.md](docs/CREDITS.md).
