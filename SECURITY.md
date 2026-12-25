# Security

## Report a problem

Please do not open a public issue for a security problem. Use **Security > Report a vulnerability** on this
repository's page on GitHub. Only the maintainer sees the report. If you do not find that button, open an
issue that says only that you found a security problem, without any detail. The maintainer will answer with a
private way to send it.

Send the version or the commit, what you did, what happened, and a small example with invented data. Never
send real passwords, tokens or private text. Panestria is maintained by one person in their free time, so
there is no promised time for an answer.

## Supported versions

There is no release yet. Security fixes go to the branch `main` only.

## What Panestria protects

**Your computer is trusted, and so are you.** Panestria has one owner. It does not protect you from other
programs that run under your user name, or from someone with administrator rights.

- **Network.** The server listens on `127.0.0.1` only. Each request needs a token or a browser session, and
  the server checks its host and origin. A session belongs to one area: Ask, Build or activity.
- **Ask.** The question goes to a model on your computer. The model has no tools: it can only write text.
- **Build.** Claude Code runs on your computer with its own tools turned off. It can only send commands to a
  container. That container has no network, no administrator rights, a read-only system, limits for memory,
  processor and time, and none of your files, database passwords or sign-ins. Checks run in a second
  container. Only you can approve a merge, and only for the exact difference that you saw.
- **Secrets.** Passwords and tokens stay in private files on your computer. Panestria does not write them to
  logs, addresses or error messages.

## What it does not protect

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
address, and serves paired phones that you can remove again. It has not been tested on a real phone. See
[private phone ingress](docs/testing/PRIVATE_PHONE_INGRESS.md).

## For developers

The boundaries in detail are in [the security design](docs/design/03-SECURITY-WORKERS-AND-RESEARCH.md) and in
the [architecture decisions](adr). A passing CI run is not a security certificate. Do not use real
credentials or private data in tests, issues or evidence.
