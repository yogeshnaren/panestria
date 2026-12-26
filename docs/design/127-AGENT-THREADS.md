# Agent threads

**Status:** design, 2026-12-25. Implements step 1 of [ADR 0017](../../adr/0017-agent-fleet-first.md).

A thread is one continuing conversation with one agent, in one copy of one project. The
owner can send it more messages, allow or refuse what it asks for, stop it and come back
to it.

## One contract for every vendor

| Operation | Meaning |
|---|---|
| `open` / `resume` | Start a thread, or continue one by the vendor's own thread id |
| `send` | Give the agent a message; starts a turn |
| `steer` | Add a message to the turn that is running, where the vendor supports it |
| `interrupt` | Stop the running turn. An allowed command can keep running: `STILL_RUNNING` |
| `answer` | Allow or refuse one waiting request; a reply in words goes through `send` or `steer` |
| `limits` | What the vendor says about remaining quota, or "unknown" |
| `events` | What happened, in one common form |
| `close` | End the program and its container, also when the vendor ignores `interrupt` |

A vendor that cannot do something says so in its capabilities. Nothing is imitated. If a
vendor cannot hold an action until it is answered, its threads get no write and no shell
tools, or the vendor stays unavailable. Modes that allow everything (`--force`, `--yolo`,
bypassed permissions) are never used.

## States

`IDLE`, `WORKING`, `NEEDS_YOU`, `STILL_RUNNING`, `FAILED`, `CLOSED` and `UNKNOWN`.

- `STILL_RUNNING` means that the turn ended, but the end of an allowed command was not reported.
  It can still run. A command that was refused, or that still waited for an answer, is not counted.
- `UNKNOWN` means that contact was lost while something could still have effects. It is
  never shown as finished or as stopped, and nothing is sent again without the owner. To
  leave it, Panestria first confirms that the old program and its container are gone. The
  owner then decides about a resume.
- No state proves that every program has ended, because a command can start others that
  the vendor does not report. Only the end of the container proves it.

## Vendors

| Vendor | Interface | Seen on 2026-12-25 |
|---|---|---|
| Codex | `codex app-server`, JSON messages over stdio | 0.163.0; marked experimental by its own help |
| Claude Code | `claude -p` with JSON messages in both directions | 2.1.273, adapter run with the real program and a scripted stand-in for its model; not run with an account |
| Cursor | `cursor-agent acp`, the Agent Client Protocol over stdio | 2026.05.04, adapter with a stand-in; not run with an account. `--print` has write and shell tools and no way to ask was found, so it is not used |
| Copilot | `copilot --acp`, the same protocol | not examined; only the starter that VS Code brings is installed. GitHub calls it a [public preview](https://docs.github.com/en/copilot/reference/acp-server) |

Each program is pinned by version and by hash. A newer one is refused until its tests pass.

## Rules

- **Approvals.** A request reaches the owner with the exact command or change. An
  approval is for one request, used once, and bound to the exact action, owner, project,
  thread, turn, policy version and an end time. Panestria never sends an answer that also
  allows later requests. A request of an unknown kind, or with an unknown field, is
  refused.
- **What an approval can cause.** The vendor may run an allowed command more than once and
  outside its own sandbox. The request says so (`can_leave_agent_sandbox`), and every
  screen that shows it must say so too. "Used once" is about Panestria's answer, not about
  how often the vendor runs the command.
- **What is shown.** The agent writes the reason itself, so the reason is marked as its
  claim. An "add" that replaces an existing file and a file outside the project are
  marked. A screen makes control and direction characters visible.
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
  choose the program, the folder or the environment. The vendor's own sandbox does not
  hold for allowed commands. So no thread works on a real project or with a real sign-in
  without the container of ADR 0010 around it. See "The container" below.
- **Limits.** Message size, waiting time and stored text are bounded. Text from an agent
  is data and gives no permission.
- **Quota.** "Unknown" stays "unknown". It is never shown as empty or as unlimited.

## The copy of the project

`execution/agent_copies.py`. No command uses it yet.

A new thread names the owner's folder. Before the thread is stored, Panestria looks whether that
folder can be copied, because a thread stays for good, and one for a wrong folder could never
start. It keeps the real path, without links, so that a project has one name. The folder of a
thread never changes. A folder that lies in the copies of the threads is refused, because an agent
had it. If the owner moves the project later, the threads that have a copy go on in it. A thread
that has not run yet cannot start then, and the owner makes a new one.

The first run of a thread copies the project, and the thread keeps that copy. The owner's
folder is only read. If the copy is gone, the thread cannot go on, because its conversation is
about those files.

- **What is in it.** A Git repository of its own, with the commit that is checked out in the
  owner's folder and the history of that commit. It is on a new branch, `panestria/` and the
  beginning of the thread's id.
- **What is not in it.** Changes without a commit, files that Git ignores (`.env`, for
  example), other branches, tags, the remote with its address, and the owner's settings and
  hooks. Submodules are empty folders, and a file in Git LFS is only its pointer.
- **What cannot be copied.** A folder that is not the top of a Git repository, that belongs to
  another user or that has no commit, and a partial clone, which loads missing files only
  when it needs them. A shallow clone works, and the copy is as shallow.
- **No link to the owner's folder.** No shared object and no hard link, and the settings of the
  copy do not name that folder. So the copy works when only its own folder is in the
  container. A link or a text that the owner committed stays as it is.
- **Nothing is started.** Git runs without the settings of the owner and the computer, without
  hooks and without a network. A program that the repository names in its settings or
  attributes does not run.
- **What the agent began with** is a file next to the copy. The agent gets only the copy, so it
  cannot change that file.
- **If it fails,** no half copy is ever used. The owner gets a fixed reason. The log of the server
  says which step failed and, when Git gives a reason that Panestria knows, that reason. It never
  has names of files.

An agent can change the settings and hooks in its copy. Git would start the programs named
there. So outside of the container, nobody may run Git in a copy that an agent had. This
includes the owner, and the later step that brings work back.

This repository, with 63 MB, took 1.5 to 3 seconds. After ten minutes the copy is given up.
On a disk that is busy with other data it can take longer, because the copy is written out before
it counts. If the server is killed in between, Git finishes what it does, and a hidden folder
stays. The next start of the same thread removes it, if Git is done by then.

If the first run made the copy, but the program of the agent never opened, the next run works
in that same copy, also when the owner has made commits since.

Still missing: telling the owner about changes without a commit and about such an older copy,
the place for the copies, and a way to delete them and what a killed server left.

## What is stored

Migrations 0046 and 0047 and `kernel/threads.py`. `panestria serve` does not use them yet.

| Table | One row is |
|---|---|
| `agent_thread` | One conversation: its agent, title, project folder, state and the vendor's own id |
| `agent_thread_run` | One program, from its start until it is confirmed as gone |
| `agent_thread_event` | One line of the history. It is never changed |
| `agent_thread_order` | One message or stop of the owner |
| `agent_thread_request` | One question of the agent, and the owner's answer |

A line of the history names its order or request, and does not repeat it. Triggers refuse
to delete a row and to change what is over. They do not hold against the owner of the
database, who can empty a table or remove a trigger, as in the rest of the kernel.

- **One program at a time.** The database allows one open run per thread. A new run starts
  only when every earlier program is confirmed as gone. A program that was given up cannot
  write any more.
- **Nothing is sent twice.** An order and an answer are marked as handed over before the
  program gets them. After a crash, an order that was handed over is `UNKNOWN`, one that
  still waited is refused, and Panestria sends neither again.
  An answer that was handed over stays as the owner gave it, although nobody knows whether
  it arrived. The thread is `UNKNOWN` then.
- **A stop** goes before all messages. It also stops what waited before it: those messages
  are refused with the reason `stopped`, and every open request gets a no. The program is
  told that too, because it can refuse the stop. What the owner orders after the stop
  stays. Waiting messages never keep a stop out. An approval that the program does not have
  yet when the owner stops becomes a no. While a program still owes the reply to an order,
  a stop waits for that. A program has 30 seconds for each reply, and an addition to a
  running turn can need two.
- **Nothing disappears.** `waiting_orders` has what no program got yet. Everything else is
  in the history, also an order that was refused, with the reason.
- **An answer** counts for one request, by its digest, until its end time (30 minutes, if
  nothing else is set) and under the policy that the run began with. Too late, or under
  another policy, means no.
- **Who calls what.** Only the owner's signed-in requests may reach `order` and `decide`.
  `kernel/threads.py` cannot check that itself. The API does (`api/routes/agents.py`), and
  a test tries every address without the right session.
- **The service.** `execution/fleet.py` runs the programs, up to six at a time. It stores
  first and then acts. It checks about every five seconds, and at once after `wake`,
  whether there is something to hand over. Without a database it stops the program and
  stores the end when the database is back. A program that is not confirmed as gone keeps
  its place, also after a restart of the server, and the service looks again until it is.
  Only one server may run for a project. What starts the program is a
  `Launcher`. The one of the product is `execution/agent_launcher.py`.
- **Not decided:** how long threads are kept. Until the owner decides it, a thread cannot
  be deleted. A backup contains threads like all other tables.

## The container

Every run gets a container of its own. `sandbox/agent_container.py` says what it is,
`sandbox/agent_start.py` is the first program in it, and `execution/agent_launcher.py` starts
it and has the table of the agents. Only Codex 0.163.0 is in that table. `panestria serve`
does not use any of this yet.

**What is in it.** The pinned image that the workers use, and these mounts. Nothing is
downloaded when a thread starts.

| Mount | Can be written |
|---|---|
| Copies of the vendor's programs, each with its pinned SHA-256. The hash is taken from the copy | no |
| The start program and the relay | no |
| The folder with the socket of the gate | no |
| In the state folder of the vendor's program: the conversation of this thread, and no other one | yes |
| In the same folder: the file with the sign-in, which all threads of this vendor share | yes |
| The thread's copy of the project, at the same path as outside | yes |

It has no network, a root that cannot be written, no capabilities and no way to get new
privileges. It runs as the owner's user, never as root. Memory, processor time, processes, open
files and the three folders in memory (`/tmp`, the home folder and the state folder of the vendor's
program) have limits. The environment is a fixed list.

**What lasts.** The state folder is empty when a run starts, and gone when it ends. Only the
conversation and the sign-in are mounted into it from outside. Codex continues a thread from its
conversation alone; this was measured. So every run starts with the settings of Panestria. The
settings, rules, programs and instructions that an allowed command leaves in the state folder reach
neither another thread nor the next run of its own. Only what is part of the conversation already
stays in it.

A folder for each thread that lasts as a whole would not be enough. That was tried with the real
Codex and nine kinds of changes: some of them took effect in the next run, although Panestria sends
its own settings at every start. With the state folder as it is now, none did. One of the nine was a
change of the conversation itself, which lasts. Codex still asked for every command.

**The vendor's programs.** The owner installs them as the vendor says. `panestria agents add codex`
finds that installation, or takes the folder that `--from` names. It copies the two files that Codex
needs, compares each copy with the hash that was tested, and keeps it only if it is the same. Another
version is refused, and the command says which one is tested. If Panestria has good copies already,
nothing is copied, even after an update of the vendor. Copies of older versions are removed.
The owner's installation is not changed and not started, and its settings and sign-in are not read.
An update of the vendor therefore changes nothing here until a newer Panestria is tested with it.
The copies need about 350 MB (`execution/agent_programs.py`).

**Checked before it starts.** Panestria creates the container, asks Docker what it has made, and
compares these parts of the answer with what it asked for:

- its name, its image, and that it has not run yet;
- all of `HostConfig` and `Config`: the limits, the user, the command, the environment, the labels and
  the rest. A setting there that the check does not know must be empty;
- the mounts, and that it is in no network;
- that Docker hides or protects at least the parts of `/proc` and `/sys` that it always does.

The other parts of the answer are not compared, for example which AppArmor profile Docker chose by
itself. If anything is different, the container is removed and nothing has run. A folder could still
be replaced after that. So the first program in the container compares the number of every mounted
file and folder with the one that was checked, and ends if one is different.

**The network.** The one way out is a gate for each run (`sandbox/egress.py`). It opens only the
servers in its table for this vendor, and only when the TLS greeting names the same server.

| Vendor | Servers | How they are known |
|---|---|---|
| Codex | `chatgpt.com`, `auth.openai.com` | From the texts in the program. With stand-ins for both, it asked for no third one. No account has confirmed the list |
| Claude Code | `api.anthropic.com`, `claude.ai`, `platform.claude.com` | As before |

Codex also has the names of servers for API keys, measurements and plugins. They are not in the
table. Plugins are off, and so are the tools of other services that the owner's account is connected
with (`apps`). With a sign-in, Codex would ask its vendor for them by itself.

The limits of the gate and of the relay were made for one short task. A thread has others:

| | Task | Thread | Why |
|---|---|---|---|
| Lifetime | 2 minutes for a connection | none | One answer of a model can take longer than any limit that would mean something |
| Without a word | – | 10 minutes | Codex waits for 5 minutes, which was measured |
| At once | 8 | 16 | The program keeps connections open, and a command may need one too |
| New connections | 16 in total, in the relay | 600 in 10 minutes | More is a program that tries again without a pause |
| Bytes | 16 MiB in total | 512 MiB in 10 minutes | Every message can carry the whole conversation |

Only the limits of the gate count, because a program can go to its socket without the relay.

**The end.** The container ends when its program ends, when the adapter stops the thread, and when
its server is gone and the next one looks. `gone` finds the container by the label with the run,
removes it only when its name and all its labels are those of this run, and says yes only when
Docker finds nothing any more and the gate is closed. If Docker does not answer within three seconds,
the answer is no, and the server asks again later.

If the program ended with an error, the log of the server has the exit code
(`agent_container_ended`). Two codes come from the
first program in the container: 90 if a mount was replaced after the check, and 91 if the relay did
not start.

Docker has 30 seconds to make a container. After that, the start has failed and the run is cleaned up.
Docker refuses to make the container later, because the folder of the gate is gone. Only if it had
already looked at that folder can the container still appear. It is never started. But nobody looks
for this run again, so it stays until the owner removes it. It has the label
`panestria.purpose=agent`.

**The folder.** It must be a folder of the owner, given without any link and without a comma in its
path, because Docker would read an option after the comma. Refused are a home folder and everything
above it, every hidden folder in a home, the folders of Panestria and of its program, and the places
where the vendors keep the owner's own sign-ins, also when these were moved. So the copies for
threads must lie somewhere else.

**The sign-in.** It lies in a folder of Panestria. Nothing is copied from the owner's own Codex.
Before every start, Panestria looks at the file and never into it: it must be a plain file of the
owner, open to nobody else, with one name, not empty and at most 64 KiB large. Without a sign-in, or
with a damaged one, no container is made, and the reason says so. If the vendor refuses the sign-in
later, the turn ends with `SIGN_IN_NEEDED`.

It is shared because a refresh token counts only once, so copies would not work: Codex has a message
of its own for one that was used already. Codex writes the new sign-in into the same file, without a
new file and without a lock. This was measured with a made-up sign-in and a stand-in for the vendor's
server. So only the file is mounted, not its folder. A command can write in it, but cannot put
another file in its place.

Two threads can refresh at the same moment. Then one of them gets the new sign-in, and the turn of
the other ends with `SIGN_IN_NEEDED`. Its next message works, because Codex reads the file again,
and nobody has to sign in again. So it was with the stand-in. Whether the real server then also ends
the new sign-in is not known.

**Signing in.** `panestria agents sign-in codex` shows a page of the vendor and a short code. The
owner signs in there, in their own browser, and types the code (`execution/agent_sign_in.py`).
Panestria never sees the password, and it does not read the sign-in. It asks Codex only which kind of
account it is, and keeps nothing of the answer.

- Codex does the work, in a container like the one of a thread: the same limits, the same gate, the
  same servers. Instead of a project it has an empty folder. No thread is opened, and no message
  goes to a model.
- Panestria shows the page only if it is one of `https://auth.openai.com/`, and the code only if it
  is short and made of capital letters, digits and hyphens.
- Codex writes into a new file. It takes the place of the old one only when Codex has confirmed the
  sign-in, the container is gone and the file passes the check that every start makes. Until then
  nothing has changed, however the sign-in ends.
- That the sign-in is written as a whole is the word of Codex. Panestria sees only that the file is
  not empty.
- A thread that runs meanwhile keeps the sign-in that it has started with.
- One sign-in for each vendor at a time. What a killed one has left is removed by the next one. Its
  container ends by itself, because Codex ends when nobody talks to it any more.
- The code is of use for 15 minutes, says the program of the vendor. Panestria waits for 16.
- If the vendor gives no code, the reason says that this may be switched off for the account. The
  vendor has a setting for that ([its page about signing in](https://learn.chatgpt.com/docs/auth)).

There is no command to sign out yet. The owner can remove the file `agents/sign-in/codex/auth.json`
in the folder of Panestria. Whether the vendor then still takes that sign-in is not known, so this is
no way to withdraw one that somebody else has read.

All of this was tried with the real Codex and a stand-in for the vendor's servers, which showed what
Codex asks for: a code, whether it was typed, the sign-in, and to which server the account belongs.
A real account has not been used.

**What an allowed command can still do.** The container cannot prevent this:

- Read and change the sign-in that all threads of this vendor share. It can use it, damage it, or
  leave the one of another account there. Then other threads work with that account, and their
  conversations go to it.
- Change the conversation of its own thread. So what an agent remembers does not prove what the
  owner said.
- Send what it can read to the servers in the table above.
- Write anything in its copy of the project, also files that the owner's own tools start later.
- Fill the disk, because the project, the conversation and the sign-in have no limit of their own.
- Use up the limits of its own container, or stop its relay.
- Attack the kernel, which the container shares with the computer.

**Seen with the real Codex** in this container, with a scripted model and no account: it opens,
continues a thread in a new container, asks for a command and for a change of files, and writes
only in the project. `tests/integration/test_codex_container_live.py` repeats that, and what is
said above about the settings and the sign-in.

- Codex finds no `bwrap` in the image, so its own sandbox is off. An allowed command then ran
  once. The container is the only boundary.
- The model that Codex 0.163.0 chooses by itself writes small scripts, which run in a second
  program, `codex-code-mode-host`. Every command and every change of files in a script asks the
  owner by itself, and a refusal counts for that one step. A script can go on after its turn. What
  it asks for then is refused, and the thread shows a notice in its next turn.
- The image has Python and a shell, but no Git, no compiler and no Node.
- Codex makes a new installation id in every run and sends it to its vendor. Whether the vendor
  minds is not known.

**Missing before `panestria serve` can offer Codex:**

1. Which copy of which project a thread works on. The launcher takes it as a function. It has to be
   a full copy: a hard link is the same file as outside, and the repository of a Git worktree is
   not in the container.
2. The first real sign-in, with the owner's consent. It will show whether the list of servers is
   complete.
3. An image with the tools that a project needs.
4. The launcher in the start of the server, with the folders of its own settings as private.
5. The new page, because the page of today shows nothing when the server offers agents.

## The API and the home screen

`api/routes/agents.py` is the server's part. A session of its own scope, `agents`, or the token of
this server is needed for all of it. The page follows as a change of its own.

- An answer carries the digest of the request that the page showed. The server refuses every
  other digest.
- A new thread and an order have an id that the page chooses. When a reply was lost, the page sends
  the same again, and the server takes it once. A new thread that was already taken can still be
  refused the second time: when its folder cannot be checked again, or when a link now leads
  elsewhere, for example because the owner moved the project. The overview has the thread. What
  became of an order stands under its id: among the waiting orders, or in the history, which also
  says whether it was refused, and why.
- The history says what became of every order and request. "Nobody knows" is one of the answers.
- The API counts the programs that run, and those that ended without being confirmed as gone.

What the page must keep. Two reviews of a first version showed that each of these is easy to miss:

- The page that `serve` has today shows nothing at all when the server offers the scope `agents`.
  So the new page comes before a launcher in `serve`, or together with it.
- It has only what is needed to run agents. A new panel needs a reason that concerns the agents.
- A request is shown complete, or it cannot be allowed. Invisible characters, stacked marks and
  those that change the order of the text are written out, such as `⟨U+202E⟩`. What an agent says
  stands in a marked place of its own, never in the voice of the page.
- A button for an answer counts only when it has been visible at one place of the window for a
  second. Everything that moves it starts the second again, scrolling too. What counts is the time
  of the click, not the time at which the page handles it. A hidden tab shows nothing.
- What the owner wrote is sent once or shown as not sent, also when they leave the thread, when a
  start is slow or refused, and when two threads begin at the same time.
- A late reply changes only the view that asked for it. After a logout, no text stays on the page,
  and nothing old is sent by the next session.
- Buttons with different effects never take each other's place.

## Order of work

1. The contract and the Codex adapter, tested against a stand-in program.
2. Threads and events in PostgreSQL.
3. The container launch, which is done, then a first real thread, with the owner's consent.
4. The API, then the home screen.
5. Claude Code, Cursor and Copilot.
6. Private repositories under ADR 0011.

## What the real Codex does

Tried on 2026-12-25 with Codex 0.163.0, without a network or an account. A script played
the model, so nothing here says what a real model would ask for.

**Trust.** A thread that starts with a writable sandbox makes Codex trust the project by
itself. It then loads the project's `.codex/config.toml` and rules. A test project used
that to open the network, to add a writable folder and to start a program outside the
sandbox, before any approval. A profile that already trusts the folder, the repository
above it or the real path behind a link has the same effect with a read-only start. So
every start and every resume marks the folder, its real path and **every folder above
both** as untrusted, starts **read-only**, and each turn carries its exact limits. The
test project then got none of these, whatever the profile trusted.

**Allowed commands.** After one approval, Codex ran a command in its sandbox and, when it
failed there, a second time outside it. It did not ask again and did not say so. A model
can also ask for a run without the sandbox, and the request looks the same except for the
reason. The adapter cannot prevent this. The container must. Even there, an allowed command
can read what the container holds, Codex's own sign-in file included, and can use the
network that the container allows. The launcher has no way to start the program without the
container. It also takes only a project path without links, because the real path is worked out
outside the container.

**Work without a request.** Some features let work happen that no request announces, so
they are off: typing into a program that was allowed earlier (`unified_exec_tty`), turns
that Codex starts by itself (`goals`), helper agents (`multi_agent`, and `agents.enabled` for the
newest models), reading a picture from anywhere on the disk (`view_image`), and making pictures and
searching the web, which both run at the vendor. If one of the
first three shows up anyway, the thread stops as `UNKNOWN`. There may be others that these
tests did not find.

**Limits.** Codex reports the approval and sandbox settings of a thread and a turn. Other
settings than the ones that were set stop the thread. The report does not cover the
programs and rules of a project, nor commands outside the sandbox.

**File changes.** The request does not contain the change. It is matched with the change
that Codex announced before. A change that cannot be shown completely is refused. If the
change differs after the owner was asked, the request is withdrawn and refused.

**Scripts.** The model that Codex chooses by itself wants its commands in small scripts, which a
second program of the vendor runs. Every command and every change of files in a script asks the
owner just as one outside of a script does. After a no, the script goes on only if it was
written for that.

**What was cut off.** When a turn is stopped, or when a script ends before its commands do, Codex
does not always report what became of them. A command without a yes never ran, so it is over. An
allowed one counts as running until Codex reports its end, or until the program ends. Codex has a
list of what runs, but it cannot be used: a command that was allowed up to 0.1 seconds before the
end of its script or turn sometimes ran, and was not in that list. So a thread can say
`STILL_RUNNING` although nothing runs any more. It never says `IDLE` while such a command runs. A
change of files that was allowed and has no result is told as "ended without a result", because it
can have been written.

**Timing.** Codex answers a message about 40 ms before its turn can be stopped. Stop and
steer wait for the notice that the turn began.

**Not prevented.** Skills of an untrusted project still reach the model as text.

`tests/integration/test_codex_threads_live.py` repeats, with the installed Codex: the
untrusted start and resume, the second run outside the sandbox, the features that are off,
scripts with several commands, an early stop, and a stop instead of an answer. The automatic
trust with a writable start was seen by hand only. File changes and the withdrawn request are
tested with the stand-in program only.

Not tried: a real sign-in, a real model, and Codex plugins. For the container, see above.

## The Agent Client Protocol

`brokers/harness/acp_threads.py`, for every vendor that speaks
[version 1](https://agentclientprotocol.com/protocol/overview). `agent_thread.py` has what
it shares with the Codex adapter. Only Cursor has been looked at: its opening was run
without network and account, and the rest was read in its program, version 2026.05.04.

- **The protocol promises less than Codex does.** An agent may ask before it acts, but does
  not have to. Cursor reads files without a question and allows what its settings allow. It
  also approves an operation by itself when that has no id, and it runs a command without a
  question, whatever its settings say, when the call itself carries `skipApproval`. So its
  settings must come from Panestria, and only the container is a boundary.
- **What the owner sees.** Cursor announces a command while the model still writes it. Only
  the request has all of it, in its title, which is read back in the one possible way. A
  request in any other form is declined, and so is one with a field that is not known, except
  in its answers and in its reason. In the history,
  a command that no request confirmed is marked as shortened.
- **What the owner does not see.** A change is shown as Cursor reports it, and nobody has
  compared it with the file. Text that the agent types into a program that already runs
  needs no new permission, so allowing a program also allows what is typed into it later.
  Cursor can also put a command into the background without saying so. Then it reports the
  start as the end, and the thread is shown as idle while the command runs. Some failures
  are reported as success.
- **Helper agents** of Cursor do not announce what they do. Only their requests are seen, and
  what the owner allowed. Work that needs no permission stays invisible.
- **A refused command** is reported as completed too, only without a result. The adapter
  remembers the refusal, so the history does not say that it ran. A command that was
  announced or allowed and never ended counts as still running.
- **The folder** of a command is not reported. The request says so (`folder_is_told`), and
  every screen that shows it must say so too.
- **Never sent:** "allow always". A question with several answers is declined, as are web
  access and MCP tools.
- **Not possible:** adding a message to a running turn, and reading the quota. The home
  screen offers only a stop while such an agent works.
- **The version** is not reported either. Whoever launches the program has to check it.
- **Sign-in.** The adapter asks Cursor to use the sign-in that it has. Without one, Cursor
  tries to open a browser. In the container there is none, so the thread fails.

## What the real Claude Code does

`brokers/harness/claude_threads.py`. The real program, version 2.1.273, was run through this
adapter without network and account, with a scripted stand-in for its model.

- **A project cannot change the rules.** A project with its own permissions, hooks and MCP
  server was opened: no hook ran, no server started, and every write still asked. This
  also leaves out the project's `CLAUDE.md`, so the agent does not know it by itself.
- **It asks** before commands that write, and before every change of a file. It reads files
  and runs commands that it holds to be only reading, such as `ls`, without a question. Its
  file tools refuse paths outside the project; commands do not.
- **What is shown is what runs.** For a command, the owner sees the text and the agent's reason.
  Only these two go back to the program. A time limit, the wish to run in the background and the
  wish to leave the sandbox are not shown, so they are taken out: the program then uses its own
  limit, and a command that takes longer goes on in the background. A request with an unknown
  field in its `input` is declined.
  What the program says next to the `input`, such as its own suggestions for rules, is neither
  shown nor used.
- **Two things about a change of a file.** When a text is removed, the program also removes the
  line feed that follows it; the owner is told. With "every place", it then changes only the
  places before a line feed, so such a request is declined. And it takes curly and straight
  quotes for the same, so a file can have the other kind than the one that is shown.
- **A message that begins with a slash** is a command of the program and never reaches the agent.
  The adapter puts a line feed before it, and then the agent reads it.
- **A message during a turn** is read after the next step, or starts a turn of its own.
- **A stop does not take back such a message.** It would start a turn after the stop. The
  adapter takes back what was not read yet, and stops then. A stop also closes every open
  request, and requests that still arrive before the turn ends are declined. If the turn ends by
  itself at that moment, a command in the background can still start a new one, which asks again.
- **After a stop**, Claude Code calls a command not executed even if it had been running. The
  history lists it all the same. Left out is only what the owner or the adapter refused, or what
  still waited for an answer at the stop. If the program gives an exit code for it, it did run,
  and is listed too.
- **An exit code of 0** is stored only when the program says that the command ended well. Without
  one, nobody knows: the command was stopped, goes on in the background, or the program explains
  the result in words. An allowed change of a file without a result is listed as "ended without
  a result".
- **A command in the background** outlives its turn. When it ends, Claude Code begins a turn by
  itself. An allowed command can still start something that goes on, with `&` for example. For a
  moment between the end of such a command and that turn, the thread counts as idle.
- **A thread without any message** cannot be continued, because nothing was stored.
- **Every turn reports** the version, the permission mode, the tools, and that there are no
  servers, plugins, skills and commands. Anything else than expected ends the thread.
- **Not used yet:** the quota that it reports with a subscription. Whether a subscription may
  be used through Panestria is gate 0.5 of the production plan, which is the owner's decision.
