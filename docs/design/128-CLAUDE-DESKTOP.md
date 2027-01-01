# Work from the Claude desktop app

**Status:** design and first version, 2027-01-01. It is the local extension that point 7 of
[ADR 0018](../../adr/0018-two-real-threads-first.md) asks for. It needs the server with agents, whose container still
waits for its security review. No real agent has worked on anything that came this way.

The owner talks with Claude in its desktop app, and says "give this to Codex". Claude hands the work to Panestria on
the same computer. It then waits on Panestria's page until the owner starts it.

## What it can do

| Tool | What it does |
|---|---|
| `hand_over_work` | Puts a title and a task on the owner's page. Optional: the project's folder and the agent that the owner named |
| `work_status` | Says what became of the newest work that was handed over this way: waiting, removed, or what its agent does now |

Nothing else. In particular:

- **It starts nothing.** An agent uses the owner's subscription and reads a project. So the owner reads the task on the
  page, can change it, chooses project and agent, and starts it with the same button as always.
- **It approves nothing.** What an agent asks for is answered on the page only.
- **It tells Claude little.** The status has the title that Claude gave, a time, the kind of agent and one of a few
  fixed sentences. The words of an agent, its files, its commands, the project and the owner's other work are not in
  it. They could be private, and they could contain instructions for Claude.

## Its own key

`panestria claude-desktop add` makes a key of its own, `agents/claude-desktop.key` in the folder of the installation.
Only its owner can read it. The server takes it for one address and no other: `/v1/handover`, to hand over and to look. It
takes neither the owner's token nor a session of the page there. So a mistake in the extension cannot become an
approval. `panestria claude-desktop remove` deletes the key, and that counts at once.

The key does not protect from a program that runs as the owner. Such a program can also read the owner's own token.

## What the owner sees

The start page shows "From Claude" with the title of each piece of work and two buttons: **Look at it** puts the task
into the field for new work, and **Remove** takes it away. Words that the owner has already written there are never
replaced. The project and the agent that came with the work are chosen with it, and the owner's own choice comes back
when the field is emptied. Once the owner has started the work, the page keeps its project and agent for the next one, as
it always does. The text is the work of an AI, which may have taken it from a web page. So the page asks the owner to read it
first. Characters that show nothing are left out when it arrives, because nobody could see them in the field. This
also splits some joined emoji, drops the newest ones, and removes the joiners that a few scripts use. Long gaps
would push what follows out of the field. So at most two empty lines and 40 spaces in a row are kept. If the text is longer than the field, the page says so.

Until the field is emptied, what is in it counts as Claude's work, also after every word was changed. Claude is then told
what becomes of it. If the owner starts a piece in one tab after removing it in another, it runs, but Claude is told that
it was removed.

At most 20 pieces wait at once. A phone does not show them.

When the owner starts the work, the same transaction makes the thread and marks the piece as taken. Its text is deleted
then, and also when it is removed: the thread has its own copy of what was really sent. The title stays, for the
status.

## The file that is installed

`panestria claude-desktop add` writes `panestria.mcpb`, a zip archive with a `manifest.json`
([the format](https://claude.com/docs/connectors/building/mcpb)). It is made on this computer and for it: the manifest
names the installed `panestria` command, which runs as `panestria claude-desktop run`. There is no key in the file, and
nothing is downloaded. After Panestria has moved to another folder, the file has to be made again.

The command speaks the Model Context Protocol over stdin and stdout, both the version of 2026-07-28 and the older ones
that begin with `initialize`. It is a few hundred lines without a new dependency.

Anthropic's guide names macOS and Windows for these files. The app for Linux registers the file type too. Whether it
really installs and starts this one has not been tried.

## What is stored

Migration 0049 and `kernel/handover.py`: the table `agent_handover`. A row is never deleted, and what is decided does
not change.
