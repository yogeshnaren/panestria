# Agent threads

**Status:** design, 2026-12-25. Implements step 1 of [ADR 0017](../../adr/0017-agent-fleet-first.md). [ADR 0018](../../adr/0018-two-real-threads-first.md)
changed the order on 2026-12-26: one real Codex thread, then one real Claude Code thread. The author's plan builds the
page before them, because the owner answers there.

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

Whether a message begins a turn or joins the one that runs, only the program knows at that moment: a
turn can begin or end while the message is on its way. So a message that the program did not take one
way goes the other way. It is refused only if neither works, for example with an agent that takes no
message during its turn. What the program did take is never repeated.

A message after a stop waits until the stopped turn has ended, and then begins a new one. The turn that
ends could still take it and never read it. If the program takes the stop but goes on all the same, the
message goes on waiting, and the owner can stop again or close the thread. It also waits longer when
Claude Code begins a turn by itself right after the stop: until that turn has ended too.

"Before" and "after" a stop mean the order in which the server stored them. A client has to see to it
that this is the order of the owner, because requests can overtake each other.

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

`execution/agent_copies.py`. `panestria serve` keeps the copies in `agent-copies`, in the private folder
of the installation, and gives a container the one copy of its own thread and nothing else from there.
They are not in a folder that the owner sees every day, because many editors and shells run Git by
themselves in a folder that they show, and nobody may do that in a copy that an agent had.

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
- **Nothing is started.** Git runs without the settings of the owner and the computer (one
  question is different, see below), without hooks and without a network. A program that the
  repository names in its settings or attributes does not run.
- **What the agent began with** is a file next to the copy. The agent gets only the copy, so it
  cannot change that file.
- **If it fails,** no half copy is ever used. The owner gets a fixed reason. The log of the server
  says which step failed and, when Git gives a reason that Panestria knows, that reason. It never
  has names of files.

An agent can change the settings and hooks in its copy. Git would start the programs named
there. So outside of the container, nobody may run Git in a copy that an agent had. This
includes the owner, and the step that brings work back.

This repository, with 63 MB, took 1.5 to 3 seconds. After ten minutes the copy is given up.
On a disk that is busy with other data it can take longer, because the copy is written out before
it counts. If the server is killed in between, Git finishes what it does, and a hidden folder
stays. The next start of the same thread removes it, if Git is done by then.

**What the owner has not committed.** The answer to a new thread names up to 20 files with changes
that are not in a commit, and says whether there are more. They are those of the owner's own `git
status`: Git gets the owner's settings for this one question, because they say what it ignores. The
programs that settings name for it are switched off: filters and the monitor of files. If these
settings say that parts of the repository are missing, it does not ask, because Git would load them.
It does not write the index of the owner's repository, so no hook runs either. In rare cases Git adds
objects of its own there, for example with a sparse index. It has what is left of the ten seconds of
the check. If it cannot be found out, the thread is made all the same, and the answer says that it
is not known. The names are in that one answer only, not in the database and not in the log. The page
shows them at the new work, above its history, until the owner presses OK. It forgets them at a logout
and when it is loaded again. They are those of the moment at which the work was begun. If the answer to
the new work was lost, the page says that it does not know them. Two
limits: a file that a filter such as Git LFS changes can be named although nobody changed it, and
changes of submodules are not named.

If the first run made the copy, but the program of the agent never opened, the next run works
in that same copy, also when the owner has made commits since.

The owner can delete the files of a thread on the page, under "About this work", when its program is
gone. That deletes its copy and what the vendor's program keeps of the conversation
(`Fleet.delete_files`). The history stays in the database, and the thread cannot go on. Only a thread
whose agent never began can start again, with a new copy. As long as it deletes, the thread is taken,
so that nothing can start there. The copy gets another name first. So after a crash in the middle, no
half of it looks like a whole one: the page says that the work cannot go on, and the owner can delete
the rest. If Panestria cannot look, it does not say that the files are gone.

Still missing: telling the owner about such an older copy, and deleting what a killed server left when
nobody asks for it.

## Bringing the work back

`execution/agent_results.py`. It says what an agent changed, and makes a branch with it in the owner's
repository. The page shows it to the owner under "See the changes". A phone has neither the page nor the address.

- **Panestria reads the copy by itself.** No Git runs there. It goes from one open folder to the next, so it
  never follows a link, also if the agent changes something at the same time. What differs from the
  commit that the agent began with goes into a new folder.
- **Git works next to it**, in an empty repository that has no settings of the agent or the owner, and only
  borrows the owner's objects. The rules of the project in `.gitignore` and `.gitattributes` count, in the
  version that the agent has now. The filters that they can name do not start. So a changed file in Git
  LFS comes as a whole and not as its pointer.
- **Looking changes nothing** in the owner's repository. The differences are made without
  `.gitattributes`. Otherwise an agent could declare a text to be none, and nobody would see it.
- **Taking over makes one commit on one new branch**, `panestria/` and the beginning of the thread's id. Its
  parent is the commit that the agent began with. Nothing in the owner's folder changes, and no branch that
  is there. If the name is taken, the new one gets a number. The same contents again give the same branch.
- **Git checks what it made** before the owner's repository gets it. It refuses, for example, a `.gitmodules`
  whose address is an option in disguise.
- **Exactly what the owner saw.** Every look has the name that Git gives to the contents as a whole. The
  owner's yes says that name again, and if the files are different by then, it is refused.
- **What cannot be taken over is named:** pipes and the like, files and folders that Panestria may not read,
  repositories inside of the project, very long paths, and names that another system takes for `.git`. They
  do not count as deleted. Submodules are empty folders in the copy. If one has a file or is gone, it is named too.
- **New files that Git ignores are not taken over, and not named.** Their number can be very large. The agent can
  also change `.gitignore`, and that change can be seen.
- **Limits.** 1,000,000 files and folders in the copy, 100 folders inside each other, 10,000 changed files
  with 256 MB, two minutes. The bytes are those in the copy, before the rules for line ends. One `.gitignore`
  or `.gitattributes` with more than 1 MB does not count and is left out. The answer has the differences of the
  first 200 files, up to 50,000 characters each and 400,000 together, and says how many files there are and why
  a text is not shown. The short ones come first, so long ones cannot push them out. A text of more than 1 MB
  is not compared, because Git would need very much memory for it.
- **One at a time.** Looking at a copy and deleting it wait for each other, in one server. At most two of these
  run at once. The others wait without a thread, and give up when their page is gone. So slow ones cannot keep
  the owner from stopping an agent.
- **What the page says.** Every file has its name, how it changed, and whether it became a link or a program or
  is none any more, also when its text is not shown or not open. Characters that show nothing are written out,
  and so are bytes that are no text. Only the line ends of a file from Windows are named once instead. If
  the work went on after the look, the page says so.

The changes of an agent are not checked. They can have a program or a link that leads somewhere else. So
the owner has to look at them before they use the branch.

## What is stored

Migrations 0046 and 0047 and `kernel/threads.py`.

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
it and has the table of the agents. Only Codex is in that table.

**What is in it.** The pinned image that the workers use, and these mounts. Nothing is
downloaded when a thread starts.

| Mount | Can be written |
|---|---|
| Copies of the vendor's programs, each with its pinned SHA-256. The hash is taken from the copy | no |
| The start program | no |
| In the state folder of the vendor's program: the conversation of this thread, and no other one | yes |
| In the same folder: the file with the sign-in, which all threads of this vendor share | yes |
| The thread's copy of the project, at the same path as outside | yes |

Its one network leads to its gate and nowhere else. It has a root that cannot be written, no capabilities and no way to get new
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
needs and compares the hashes of the copies with the list of tested versions,
`execution/agent_versions.json`. If all files are those of one version, Panestria keeps them and removes
the copies of other versions. That also works backwards, to an older version on the list. If the
installed version is not on the list, a good copy that is there already stays in use, and the command says
so. Without one, it is refused. A program that already runs goes on with its version.
The owner's installation is not changed and not started, and its settings and sign-in are not read.
An update of the vendor therefore changes nothing here until the owner runs that command again.
The copies need about 350 MB (`execution/agent_programs.py`).

**A new version.** Every day, `.github/workflows/agent-versions.yml` looks for versions of Codex that were
not tested yet, and tests up to three of them, the newest first. `tools/agent_versions.py` downloads the
package of the release, compares it with the checksum that the vendor's release names, and runs the tests of
the adapter and of the container with it. They have a stand-in for the vendor's servers, so there is no
account and no model. One of them starts a conversation with a version that is accepted already and continues
it with the new one. The accepted version is tested first: if it fails, the fault is in the job, and no new
version is judged. One that cannot be downloaded gets no report, and the next day tries it again. A test that
is skipped or missing does not count as passed.

The result is one issue for each version. If all tests passed, it has the lines for the list. A person adds
them in a pull request, so no version comes in without a review, and an owner gets it with the next
Panestria. What this does not show: whether the new version asks for another server of the vendor. The gate
would refuse that. The checksum and the package come from the same release, so a release that somebody
else has taken over is not noticed. The vendor also signs its files; that is not checked yet.

**Checked before it starts.** Panestria creates the container, asks Docker what it has made, and
compares these parts of the answer with what it asked for:

- its name, its image, and that it has not run yet;
- all of `HostConfig` and `Config`: the limits, the user, the command, the environment, the labels and
  the rest. A setting there that the check does not know must be empty;
- the mounts, and that it is in the network of this run and in no other one;
- that Docker hides or protects at least the parts of `/proc` and `/sys` that it always does.

The other parts of the answer are not compared, for example which AppArmor profile Docker chose by
itself. If anything is different, the container is removed and nothing has run. A folder could still
be replaced after that. So the first program in the container compares the number of every mounted
file and folder with the one that was checked, and ends if one is different. It also ends if there
is a way out of its network, or if its gate does not answer.

**The network.** The one way out is a gate for each run (`sandbox/egress.py`). It opens only the
servers in its table for this vendor, and only when the TLS greeting names the same server.

The gate is a container of its own (`sandbox/agent_gate.py`, `sandbox/gate_start.py`), and each run
has a network of its own that only these two are in. It is an internal network of Docker in the mode
`isolated`. In it, this computer has no address. In an ordinary internal network it has one, and the
agent would reach every service of the computer that listens there. This was measured. The tests show
that an agent does not reach the computer, and that an ordinary network is refused. Docker has that
mode since version 28. An older one leaves it out without a word, so Panestria looks at the version,
and at what Docker has made.

The gate is also in Docker's ordinary network, because it has to reach the vendor. It listens only in
the network of its agent, and passes on no packets. It has the same kinds of limits as the agent with
smaller numbers, three files of Panestria that it cannot write, and nothing of the owner. It ends
when its input ends. So when a server is killed, the way out closes at once, although the agent can
still work.
[ADR 0019](../../adr/0019-the-gate-is-a-container.md) has the reasons and what this does not solve.

| Vendor | Servers | How they are known |
|---|---|---|
| Codex | `chatgpt.com`, `auth.openai.com` | From the texts in the program. With stand-ins for both, it asked for no third one. No account has confirmed the list |
| Claude Code | `api.anthropic.com`, `claude.ai`, `platform.claude.com` | As before |

Codex also has the names of servers for API keys, measurements and plugins. They are not in the
table. Plugins are off, and so are the tools of other services that the owner's account is connected
with (`apps`). With a sign-in, Codex would ask its vendor for them by itself.

The limits of the gate were made for one short task. A thread has others:

| | Task | Thread | Why |
|---|---|---|---|
| Lifetime | 2 minutes for a connection | none | One answer of a model can take longer than any limit that would mean something |
| Without a word | – | 10 minutes | Codex waits for 5 minutes, which was measured |
| At once | 8 | 16 | The program keeps connections open, and a command may need one too |
| New connections | 16 in total, in the relay | 600 in 10 minutes | More is a program that tries again without a pause |
| Bytes | 16 MiB in total | 512 MiB in 10 minutes | Every message can carry the whole conversation |

**The end.** The container ends when its program ends, when the adapter stops the thread, and when
its server is gone and the next one looks. `gone` finds the container, its gate and their network by
the label with the run, removes each only when its name and its labels are those of this run, and says
yes only when Docker finds nothing any more. If Docker does not answer within three seconds,
the answer is no, and the server asks again later.

If the program ended with an error, the log of the server has the exit code
(`agent_container_ended`). Three codes come from the
first program in the container: 90 if a mount was replaced after the check, 91 if the gate did not
answer, and 92 if its network leads to more than its gate.

Docker has 30 seconds to make a container. After that, the start has failed and the run is cleaned up.
The same counts for its gate and its network. Docker can still make them later, when the run counts as
gone. Nothing of that is ever started. It stays until the next start of the server, which looks for
everything of its project in Docker and removes what belongs to a run that was gone. What is left of a
sign-in is removed by the next sign-in instead. An uninstall removes both.

**The folder.** It must be a folder of the owner, given without any link and without a comma in its
path, because Docker would read an option after the comma. Refused are a home folder and everything
above it, every hidden folder in a home, the folders of Panestria and of its program, and the places
where the vendors keep the owner's own sign-ins, also when these were moved. There is one exception:
the copy of the thread itself, which lies in `agent-copies` in the folder of the installation. If that
place breaks one of the other rules, the page says so before a thread starts
(`agent_folder_refused`).

This rule is about what a container gets. It is not about the project that the owner names. That one
is only read, and it may lie anywhere, also in a hidden folder, except in `agent-copies`.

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
- Use up the limits of its own container, or cut itself off from its gate.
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

**`panestria serve` offers the agents** with this launcher. What no container may show or change is
the installation's folder with everything in it except the thread's own copy, and the files that its
settings name: the settings, the token, the Build configuration, the folder of the running model and
the models. The page says for each agent what is missing, for example a sign-in, and which command
helps. `test_serve_agents_container.py` is a rehearsal: the real server, a real container and a
stand-in for Codex, from the first message to the end.

**Missing before the first real thread:**

1. The independent security review of the container.
2. The first real sign-in, with the owner's consent. It will show whether the list of servers is
   complete.
3. An image with the tools that a project needs.

## What the terms of OpenAI say

Read on 2026-12-27. This is a reading of public pages, not legal advice and not a permission from OpenAI. The pages can
change, so they are read again before a release.

| Question | What the pages say |
|---|---|
| May a program of somebody else use Codex? | Yes. Its interface `codex app-server` [is made for that](https://developers.openai.com/codex/app-server) |
| With the sign-in of Codex and the owner's ChatGPT plan? | The same page tells people who have built a local or open-source program this way that they can go on. It recommends another way, see below. It does not mention new programs |
| In a commercial or hosted program? | "App-server authentication has never been permitted for commercial or hosted services." |
| Under which name? | The program names itself to Codex. Panestria sends its own name. OpenAI asks the makers of programs for companies to get in touch, so that it knows the program |
| What else counts? | The [terms of use](https://openai.com/policies/row-terms-of-use/): nobody else may use your account, and there may be no way around limits. No program may collect the answers automatically, and what that includes is not said. It could be asked whether a page that shows its owner the words of Codex does that. This is the version for private accounts outside of Europe; the European one has the same rules |
| And training? | The [usage policies](https://openai.com/policies/usage-policies/): what a model of OpenAI writes may not become training material for a model that is meant as an alternative to OpenAI's, or to replace them. Labels, scores and corrections count too, also when somebody else does the training |

**Our reading:** Panestria is local and open source, and its connection to Codex is written, but nobody has signed in
through it yet. We read the page as covering one first test by the owner. Four rules follow:

- **Whoever wants to use Panestria commercially, or to host it, cannot use this sign-in.** OpenAI has a waiting list for
  such programs. An API key is another way with other terms, which were not checked.
- Every person signs in with their own account. Panestria shares none, and has no way around a limit.
- What Codex writes must stay out of [the examples for training](../testing/CURATED_EXAMPLES.md). No part of Panestria
  brings it there. The owner can hand in any file. Panestria asks where a text comes from and refuses what a model
  wrote, but it does not notice when the answer is wrong.
- Panestria may learn from the owner's decisions how they work. If a model is ever trained for that, nothing that Codex
  wrote may be part of it, and no label, score or correction of it. Uses that train nothing are not meant by this rule.

**The recommended way** is [Sign in with ChatGPT](https://developers.openai.com/siwc/token-sharing-open-source), also
[together with Codex](https://developers.openai.com/siwc/token-sharing-open-source/codex-app-server). It would be better
for the owner in two ways:

- The container would get only a key that is valid for one hour. The one that renews it, valid for 30 days, would stay
  outside. As it is planned now, the whole sign-in is in the container. An allowed command can read what is there, in
  both ways.
- The owner sees Panestria in the settings of ChatGPT, can give it a weekly limit there and can disconnect it.

It also has a price:

- Codex has to be started again with a new key after at most an hour. The pages do not say what happens to work that
  takes longer at that moment.
- The pages name only the plans Plus and Pro. With Plus, all connected programs share one limit for five hours. It is a
  preview, and some tools of OpenAI do not work with it.
- It has [terms of its own](https://openai.com/policies/sign-in-with-chatgpt-terms/). Among other things: it costs the
  owner nothing extra, one person's plan never does the work of another, the owner agrees before anything runs in the
  background, there is a notice about privacy, the keys are kept only on the owner's computer, and OpenAI is told about
  security problems.

It is not built. The proposal is to build it after the first real thread and before anybody else uses Codex in Panestria.

## What the terms of Anthropic say

Read on 2026-12-27, in the same way and with the same limits as above. The first page is
[Legal and compliance](https://code.claude.com/docs/en/legal-and-compliance) of Claude Code. The stricter rules are in the
[usage policy](https://www.anthropic.com/legal/aup), the [terms for private
accounts](https://www.anthropic.com/legal/consumer-terms) and the [commercial
terms](https://www.anthropic.com/legal/commercial-terms).

| Question | What the pages say |
|---|---|
| May a product of somebody else run Claude Code? | Yes, if its maker agrees to the commercial terms, Claude Code is not changed, and none of its ways to sign in is taken away |
| May a person sign in to it with their own subscription? | Yes, to the unchanged Claude Code, in the way that Claude Code itself offers |
| May a program use a private subscription? | The usage policy forbids services that send requests through private subscriptions. The terms for private accounts allow programs only with an API key, or where Anthropic expressly permits it. The pages of Claude Code describe scripts with a subscription, but do not mention programs of somebody else |
| What else is forbidden? | A sign-in to Claude in the program's own pages. Collecting, keeping or passing on somebody's sign-in. Paying for or selling somebody's use of Claude. Hiding which program is used |
| Training and competing? | Nothing that Claude writes may train any model without Anthropic's permission. Claude may not be used to build a product that competes with Anthropic's |
| How much? | The limits of a subscription are made for the ordinary use of one person |
| Under which name? | A program may say that it runs Claude Code. It may not use the names or logos of Claude Code or Anthropic as its own, or look as if Anthropic stood behind it |
| And makers of programs that use Claude? | They should use an API key. The page does not say whether a program that only starts the unchanged Claude Code is meant |

**Our reading:** the first page leaves room for the way that is planned here, because the owner signs in to the unchanged
Claude Code. The other pages are stricter, so **it stays open until Anthropic has answered.** One condition is not met
yet: every way to sign in has to stay possible. [Build](../../README.md#what-you-can-use-today) takes only a subscription
today. The same rules and questions hold for Build, which already exists.

Questions for Anthropic:

1. May a program of somebody else start Claude Code with the owner's private subscription at all?
2. Does a sign-in that Claude Code writes into a folder of Panestria on the owner's computer count as "kept" by
   Panestria? To be careful, Panestria is not to open that file.
3. Are several threads at once, started by a program, still ordinary use?
4. Are the commercial terms also meant for a free program that runs on the owner's computer? The page makes no exception.
   If they are, the owner of Panestria decides whether to agree. That brings duties, also for what users do.
5. Does Panestria count as a product that competes with Anthropic's?

What Claude writes stays out of the examples for training, as above. Here the rule is stricter: it means every model.

None of this replaces the owner's yes to the first real thread with Claude Code.

## The API and the home screen

`api/routes/agents.py` is the server's part. A session of its own scope, `agents`, or the token of
this server is needed for all of it. The page is `Home.tsx`, `Work.tsx` and `fleet.ts` in
`apps/mission-control/src`; [the owner app](../testing/OWNER_APP.md#agent-threads) says how it is used.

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
- The overview has the beginning of what each running agent in its list said last (300 characters), since its
  program started. The server that runs the agent remembers it, so an overview reads no history for
  it. An agent wrote it, so a page shows it as the words of that agent.

What the page must keep. Five reviews showed that each of these is easy to miss. The tests are in
`apps/mission-control/tests/agents-page.mjs`; only the choice of words has none:

- With the scope `agents`, the address shows this page, and `/#more` shows the older one. Without the
  scope, everything is as before.
- The start page has all agents and projects together, and what needs the owner first. Work and
  projects do not change their place while agents work. One field for new work is always below.
- A card on it shows what an agent wants to do, and not what the agent says about it. Nothing can be
  allowed from there.
- It has only what is needed to run agents, in words that need no knowledge of Panestria. A new part
  needs a reason that concerns the agents.
- A request can be allowed only after all of it was in view. A page that was made bigger with two
  fingers shows only a part. What is too long cannot be allowed. Invisible characters, stacked marks
  and those that change the order of the text are written out, such as `⟨U+202E⟩`, with a warning. So
  are 40 or more spaces inside a line; tables have fewer. What an agent says stands in a marked place
  of its own, never in the voice of the page.
- A line that goes on below itself must not look like the next line, or the next line like a part of
  it. So the lines of a command and of a new file have numbers when there is more than one. In a
  change, the signs stand at the edge, and what goes on is set in.
- A button for an answer counts only when it has been visible at one place of the window for a
  second. Everything that moves it starts the second again, scrolling too. What counts is the time
  of the click, not the time at which the page handles it. A hidden tab shows nothing.
- The keys for yes (Ctrl+Enter) follow the same rules. They never mean yes when the focus is in a field
  or on another button, or when the owner has begun to write what should happen instead. In that
  field, Enter with or without Ctrl is a no with these words.
- What the owner wrote is sent once or shown as not sent, also when they leave the thread, when a
  start is slow or refused, and when two threads begin at the same time. When no answer came, the page
  says that nobody knows whether it arrived, and looks in the history. What waited behind it is sent as
  soon as the history has it. To change a message takes back everything that waited behind it, too,
  and what stands in the field of new work that goes back. Only the words of a refusal that is on its
  way stay, with what is behind them.
- New work goes only to the AI and the project that stand below the field. Once the owner has chosen
  one of them, typed a folder or begun to write, they do not change by themselves, also when that AI
  cannot be used now. New work that failed goes back into the field only when no other new work is
  written there.
- A late reply changes only the view that asked for it. After a logout, no text stays on the page,
  and nothing old is sent by the next session. When a session ends by itself, unsent words are kept in
  the memory of the page, and the owner decides about them after the next login.
- What the owner writes after a stop is sent only when every stop on its way has its reply, also one
  that is ordered while the words wait. If nobody knows whether a stop arrived, the words that
  waited for it are held back, and the page says so. What the owner writes after they were told goes
  out at once, or waits behind the words that are held back. A stop does not wait. A message that
  has not left yet is not sent any more. One that is on its way can come after the stop, so another
  stop follows it, unless it certainly did not arrive.
- "Stop" and "Send" never take each other's place. The second click of a double click, and a key that
  is held down, press no button. There are two exceptions. "Show more" and "Show what was before" can
  be pressed quickly again. And whoever pressed a button for an answer too early and goes on
  clicking is heard, but only by the button on which they began, so never by the next question.
- A question does not take the page while the owner writes, or within five seconds after that. When a
  question ends while the owner writes about it, they go on writing in the conversation. Words that
  were written about a question open together with it, so that they are not sent as a message.
- Words that go with a refusal are sent only after the refusal has arrived. If it did not arrive, they
  go back into their field with everything that waited behind them, before what was written there
  meanwhile. So nothing arrives without the words before it.
- When an answer did not count, the page says so until the owner has read it: also when the question
  is gone, when the same work asks again, and after the end of a session. A row shows it together with
  the question that waits.
- What is answered does not come back because a history was read before the answer.

Known limits: the page does not remember after a reload which finished work the owner has seen. When a
session ends because of a logout in another tab, unsent words stay in the memory of this tab, because
the page cannot tell this end from another one. The time that is left comes from the clock of the
browser. One that is half an hour or more ahead takes every question as over: the page says so, which is
not true then, and nothing can be answered there. In a window that is lower than about 300 pixels, a
question can be refused but not always allowed. An agent that takes no message while it works, such as Cursor, has no
field under its question. A second message for it, right after the first, is shown as not sent, with
the reason. In the moment before the server has stored that the turn began, it can be refused there
instead, and then only the conversation says so. If the owner has unsent words for it, Ctrl+Enter does not allow there, and
the page does not say why. "Allow this" does. Codex and Claude Code take messages. When a message was
on its way at a stop, the turn that it begins can run for a moment before the second stop ends it. When
there was nothing left to stop, the conversation has a line that says so. After a logout or the end of
a session, the page sends no second stop.

## The phone only reads

The owner's phone can show the same work: the list, one thread, and the exact question of an agent. It
changes nothing before step 5 of ADR 0017, and four things see to that, each without the others:

- The phone's own server ([design 111](111-PRIVATE-PHONE-INGRESS.md)) mounts `reads` and not `changes`.
- Its boundary lets only `GET` of the three addresses through, also with a valid session.
- It has no `Fleet`, and every change asks for one before it writes. That is also why the overview has
  no `agents` and no last words there. It reads the database, and nothing else.
- The session of a phone is refused for every change, whatever is mounted. It is also not valid for the
  laptop's server.

The owner chooses it with `"agents": true` in `phone.json`. Without that line a phone sees what it saw
before, which has no content of any work. The line changes the identity of the configuration, so
every phone needs a new code. A phone that was paired for less never gets more. The database keeps for
each device which role it had (migration 0048).

What a phone can then see is content: titles, folders, messages, commands and the changed lines of
files. It is under the same rules as before: TLS, named clients, one hour, and `no-store`.

Known limit: the phone shows what is stored, and does not know whether the server that runs the agents
is alive. After a crash it still shows work as running. A question stays there until its time is over. Both
are corrected when that server starts again and finds out what became of them.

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
does not always report what became of them. A command that Codex asked about and that got no yes
never ran, so it is over. That also holds when Panestria refused it by itself because the owner
could not have seen all of it, unless the request can be about a command that runs already: a part
of it, its network, a text for it, or something that Panestria does not know. An allowed one that
Codex has announced counts as running until Codex reports its end, or until the program ends. A
later no does not change that, and one that is left from an earlier turn counts in the same way.
Codex has a list of what runs, but it cannot be used: a command that was allowed up to 0.1 seconds
before the end of its script or turn sometimes ran, and was not in that list. So a thread can say
`STILL_RUNNING` although nothing runs any more. It does not say `IDLE` while such a command runs.
One case cannot be told apart: a command that Codex began without asking, and asks about later in
the same turn, looks like one that waits for its first yes. After a no it counts as over. A change
of files that was allowed and has no result is told as "ended without a result", because it can have
been written.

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
