# Panestria

Panestria is a private assistant that runs on your own Linux computer. It answers questions with a local
model and with what you told it to remember. It can also let Claude Code work on a task, run its commands
in a closed container, check the result, and wait for your decision.

> **Status: alpha, no release yet.** You can install it from this repository and use it. There has been no
> external security review and no trial with other users. See [what is missing](#what-is-missing).

## What it does

**Ask.** Your question goes to a model on your computer, never to a cloud service. The answer uses the
memories that you saved for this project. A receipt records which memories were used. Panestria does not
keep the text of the answer.

**Remember.** You [save, correct and forget memories](docs/user/MEMORY.md). Panestria saves none by itself.
When you correct one, answers use the new version, and the old one stays in the history. You can also
[delete a memory for good](docs/user/MEMORY.md).

**Build** (experimental, for public code only). Claude Code runs on your computer with its own tools turned
off. The only thing it can do is send a command to a container that has no network, none of your files and no
sign-in. The checks run in a second container. You see the exact difference and approve or refuse it.
Nothing is merged without you.

**Mission Control.** A dashboard in your browser. There are also commands and a terminal application.

## What you need

- Linux on x86-64: Ubuntu 22.04, Ubuntu 24.04 or Debian 12, and a normal user account. Panestria refuses to run
  as root.
- 4 processor threads, 8 GB of memory and about 7 GB of free disk space. You need no graphics card.
- [Docker Engine](https://docs.docker.com/engine/install/) 25 or newer. Your user must be allowed to use it.
  Whoever may use Docker can take over the computer, so give that right only to people you trust.
- [uv](https://docs.astral.sh/uv/getting-started/installation/). It brings Python 3.12 along if you do not
  have it.
- [Ollama](https://ollama.com) 0.7.1, which runs the model. [Getting started](docs/user/GETTING-STARTED.md) has
  the command for this version. Without a graphics card, you can
  [delete most of its files](docs/operations/OLLAMA-WITHOUT-GPU.md).
- Only for Build: Claude Code, signed in with your own account. Build starts it for you, so read
  [Anthropic's rules for that](https://code.claude.com/docs/en/legal-and-compliance) first.

## Start

Follow [Getting started](docs/user/GETTING-STARTED.md). In short:

```bash
panestria setup
panestria serve
```

`panestria setup` shows what it is going to do and asks before it downloads anything. `panestria doctor`
tells you what is missing and how to fix it.

| You want to | Read |
|---|---|
| install, set up and ask the first question | [Getting started](docs/user/GETTING-STARTED.md) |
| start it with the computer | [Run as a service](docs/user/RUN-AS-A-SERVICE.md) |
| save your data, or move to another computer | [Backup and restore](docs/user/BACKUP-AND-RESTORE.md) |
| save what it should remember | [Memory](docs/user/MEMORY.md) |
| use the dashboard | [The owner app](docs/testing/OWNER_APP.md) |
| let Claude Code work on public code | [Build](docs/testing/OWNER_BUILD_CLI.md) |
| solve a problem | [What to do when something does not work](docs/user/TROUBLESHOOTING.md) |
| know what is protected, and what is not | [Security](SECURITY.md) |

## Your data

Everything is on your computer: a PostgreSQL database in Docker, and files in `~/.local/share/panestria`.
There is no account, and Panestria sends no usage data. The server listens on `127.0.0.1` only. Ask works
without the internet. Panestria uses the internet for the downloads that you confirm, and for Claude Code if
you use Build. Features that are off by default, such as research and the phone view, have their own pages in
[docs/testing](docs/testing).

## What is missing

- **Build works with public code only**, and one version of Claude Code. Support for private repositories is
  planned.
- **The local model is small** (1.5 billion parameters). It is good at finding and repeating what you saved.
  It is weak at reasoning and general knowledge, and it can be wrong.
- **No external security review.**
- **Linux on x86-64 only.** The whole way from the installation to an answer was tried on Ubuntu 22.04, and not yet
  on a freshly installed computer.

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
