# Security

## Report a problem

Please do not describe a security problem in a public issue. If this repository's page on GitHub shows
**Security > Report a vulnerability**, use that: only the maintainer sees the report. If the button is not
there, open an issue that says only that you found a security problem, without any detail. The maintainer will
answer with a private way to send it.

Send the version or the commit, what you did, what happened, and a small example with invented data. Never
send real passwords, tokens or private text. Panestria is maintained by one person in their free time, so
there is no promised time for an answer.

## Supported versions

There is no release yet. Security fixes go to the branch `main` only.

## What Panestria protects

**Your computer is trusted, and so are you.** Panestria has one owner. It does not protect you from other
programs that run under your user name, or from someone with administrator rights.

- **Network.** The server listens on `127.0.0.1` only. Each request for your data, or for an action, needs a
  token or a browser session. The empty page of the dashboard and two status addresses do not. The server
  checks the host and origin of every request. A session belongs to one area: agents, Ask, Build or activity.
- **Ask.** The question goes to a model on your computer. The model has no tools: it can only write text.
- **Build.** Claude Code runs on your computer with its own tools turned off. It can only send commands to a
  container. That container has no network, no administrator rights, a read-only system, limits for memory,
  processor and time, and no database passwords or sign-ins. Of your files it has only a copy of the project
  that you chose. Checks run in a second
  container. Only you can approve a merge, and only for the exact difference that you saw.
- **Agents.** Codex works in a container, on a copy of your project. It asks you before it changes a file or runs a
  command that can change something. The container has no administrator rights, and reaches only the servers of the
  agent's maker. The sign-in to the agent is in it, so a command that you allow can read that.
- **Secrets.** Passwords and tokens stay in private files on your computer. Panestria does not write them to
  logs, web addresses or error messages.

## What it does not protect

- **Build sends your task and code from the project to Anthropic.** Use it with public code only.
- **An agent sends your task and the code that it reads to its maker,** such as OpenAI. Use it with public projects only.
  No real work was done with it yet, and nobody has reviewed its container independently.
- **There has been no external security review.** The project's own tests are all the evidence there is.
- **Containers are not a perfect wall.** They share the kernel of your computer. Whoever may use Docker can
  become administrator.
- **A memory is text that the model reads.** Text that somebody else wrote can influence an answer. Do not
  save text from strangers as a memory.
- **Memories are not encrypted** in the database. Encrypt your disk if others can reach the computer.
- **Forgetting is not deleting.** A forgotten memory is no longer used, but its text stays in the history.
  `panestria memory purge` deletes it for good, except in backups that you have made before. The
  [guide](docs/user/MEMORY.md) says what else can stay.
- **Passing checks do not prove that a change is safe.** Read the difference before you approve it.
- **The model can be wrong.** Do not rely on an answer where a mistake would do harm.

## Phone view

`panestria phone serve` is off unless you turn it on. It is read-only, uses TLS, listens on one private
address, and serves paired phones that you can remove again. If you also turn on `"agents": true`, a paired phone can
read what your agents do: messages, commands and changed lines. It has not been tested on a real phone. See
[private phone ingress](docs/testing/PRIVATE_PHONE_INGRESS.md).

## For developers

The boundaries in detail are in [the security design](docs/design/03-SECURITY-WORKERS-AND-RESEARCH.md) and in
the [architecture decisions](adr). A passing CI run is not a security certificate. Do not use real
credentials or private data in tests, issues or evidence.
