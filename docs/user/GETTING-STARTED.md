# Getting started

Panestria answers your questions with a language model that runs on your own computer. Your questions and the answers
stay there. This page takes you from a computer without Panestria to your first answer. Most of the time goes into
downloads.

## What you need

- A computer with an Intel or AMD processor (4 threads or more), 8 GB of memory and about 7 GB of free disk space. No
  graphics card is needed. The space is for Ollama (3.2 GB), the language model (1.0 GB), the Docker images (0.6 GB) and
  Panestria itself (0.2 GB), and 2.1 GB have to stay free. If Docker is not installed yet, it needs some space too.
- Ubuntu 22.04, Ubuntu 24.04 or Debian 12, and a user who may use `sudo` for the preparation.
- The two files of Panestria: `panestria-….whl` and `runtime.txt`. There is no download page yet. The
  [runbook](../operations/RUNBOOK-AND-RELEASE.md#install-from-a-wheel) shows how to build the first one; the second one is
  [`constraints/runtime.txt`](../../constraints/runtime.txt).

A computer with fewer than 4 processor threads or less than 4.5 GB of memory is too small for the language model.
Panestria runs there without it: you have the page and your agents, but Ask gives no answers. Setup sees this by itself and does not
download the model, and you do not need Ollama.

## 1. Prepare the computer

Open a terminal. These are the official installers of three programs that Panestria uses. You can skip those that you
have, but to build Panestria yourself you need uv in exactly this version. The command below replaces any other version of
uv.

```sh
sudo apt install curl
curl -fsSL https://get.docker.com | sudo sh                                   # Docker keeps the parts apart
curl -fsSL https://ollama.com/install.sh | OLLAMA_VERSION=0.7.1 sh            # Ollama runs the language model
curl -LsSf https://astral.sh/uv/0.12.3/install.sh | sh                        # uv installs Panestria
```

Then allow yourself to use Docker:

```sh
sudo usermod -aG docker "$USER"
```

Whoever can use Docker is as powerful as the administrator of this computer. So do this only for your own user, and only
on your own computer.

**Now log out and in again.** Before that, the last command has no effect.

## 2. Install Panestria

Go to the folder with the two files, for example with `cd ~/Downloads`. Then:

```sh
uv venv ~/.local/share/panestria/venv --python 3.12
uv pip install --python ~/.local/share/panestria/venv/bin/python --no-deps --compile-bytecode --require-hashes -r runtime.txt
uv pip install --python ~/.local/share/panestria/venv/bin/python --no-deps --compile-bytecode panestria-*.whl
mkdir -p ~/.local/bin
ln -s ~/.local/share/panestria/venv/bin/panestria ~/.local/bin/panestria
```

Open a new terminal, and look whether `panestria version` answers.

## 3. Set it up

```sh
panestria setup
```

Setup first checks your computer. If something is missing, it says what to do. Then it shows what it has to download
(about 1.2 GB) and waits for your yes. You can interrupt it at any time, and start it again; it goes on where it stopped.

If your computer has an Nvidia graphics card that the language model can use, setup asks whether it may. Both answers are
fine: without the card, answers take some seconds longer. `panestria model graphics-card on` or `off` changes it later.

If you have a backup from another computer, begin with it: `panestria setup --restore FILE`.
[Back up Panestria and bring it back](BACKUP-AND-RESTORE.md#on-a-new-computer) says more.

Everything is in the folder `~/.local/share/panestria`. If you want another one, write
`export PANESTRIA_HOME=/the/folder` into `~/.profile` and log in again before you run `setup`. If you only type it, it
counts for that terminal alone, and the next steps need two of them.

## 4. Ask your first question

Start Panestria, and leave this window open:

```sh
panestria serve
```

After some seconds, ask in a second window:

```sh
panestria ask "What is a database?"
```

The model is small, so that it runs on every computer. Its answers can be wrong; check what matters to you.

Panestria does not store the text of your questions and answers. It keeps a record of each question: when it was, how long
it took, and checksums. So copy an answer that you want to keep. Text is stored only if you save it yourself, as memory or
as a correction.

## 5. Open the page

Open <http://127.0.0.1:8768> in the browser of the same computer. The page asks for a code. This command prints one, which
is valid for two minutes:

```sh
panestria pair-code --scope agents
```

The page shows the work of your AIs, and what is still missing before one can work. **Settings** has a link to everything
else: asking the model on your computer, its memory, and builds. That page asks for a code of its own, from
`panestria pair-code --scope ask`.

## 6. Let Codex work for you

**This is new, and no real work was done with it yet.** It is tested only with a stand-in for Codex, and nobody has
checked independently how safe the container is. So try it with a public project that you could lose, and not for real
work. What you write and what Codex reads goes to OpenAI.

It needs Linux, Docker 28 or newer, an account of yours at OpenAI, and
[Codex](https://learn.chatgpt.com/docs/codex/cli) on this computer, in a version that Panestria is tested with.
The newest one is 0.163.0 now. The installer of its maker gets it. Your own `codex` is this version then too, until you
update it:

```sh
curl -fsSL https://chatgpt.com/codex/install.sh | sh -s -- --release 0.163.0
```

Do these steps once:

```sh
panestria sandbox prepare-image
panestria agents add codex
panestria agents sign-in codex
```

The first gets the container in which Codex works, if `panestria setup` has not done that already.

The second checks your Codex and keeps a copy of it, so you can update yours afterwards. Run it again after an update.
Panestria then takes the new version, or goes on with its copy if the new version is not tested yet. If it says
`agent_program_not_tested`, another Codex was found first. Then add `--from ~/.local/bin`, where the installer puts it.

The third shows a page and a code to sign in with. Panestria never sees your password.

Then say on the page what you would like done, and name the folder of your project. It must be a Git repository with a
commit. Codex works in a copy, asks you before it changes a file or runs a command that can change something, and never
changes your folder.

What does not work yet:

- Codex sees only what you have committed.
- Its container has Python, but no Git, no compiler and no Node. So it cannot run the tests of most projects.
- Nobody checks what Codex has changed, only you.

### Get the finished work

When Codex is done, choose **See the changes**. The page shows the changed files and what is different in them. Read it:
an agent can make mistakes, and text that it has read can lead it astray. Very many or very long changes are not all
shown, and pictures are only named. The page says so, and you would get them too.

If you want the work, choose **Put it into my project**. Your project gets a new branch with these changes, and the page
says its name. A branch is another version of your project, next to yours. Your own files and branches stay as they are.
To bring the work into them, run the command that the page shows, in the folder of your project. Git refuses that as long
as you have changes of your own in the same files that are not committed. If it says that there is a conflict, you have
changed the same place, and `git merge --abort` takes it back. If you do not want the work, do nothing.

New files that your `.gitignore` names are neither shown nor taken along. What Panestria cannot take along, for example a
repository inside of your project, is named on the page. All files of the copy are in
`~/.local/share/panestria/agent-copies`, in a folder with a long number. Do not use Git there, and do not open that folder
with an editor that does. An agent can change the settings of Git in its copy, and then Git starts whatever they name.

Each piece of work keeps its copy, and that takes space. When you do not need it any more, close the work, open "About
this work" and choose **Delete…**. The conversation stays, but the agent cannot go on with it. Take out first what you
want to keep.

## 7. Stop it, or run it without a window

Ctrl+C in the first window ends Panestria, and so does closing the window. After a restart of the computer, run only
`panestria serve` again.

If Panestria should run without a window, and start by itself when you log in, end it with Ctrl+C and run this once:

```sh
panestria service install
```

[Run Panestria in the background](RUN-AS-A-SERVICE.md) says more about it.

On battery, or while other programs need almost all of the memory, Panestria runs but refuses questions.
`panestria doctor` says so, and how to allow questions on battery.

## If something does not work

```sh
panestria doctor
```

It checks everything that Panestria needs, and says for each problem what to do. It changes nothing. When you ask
somebody for help, show them its output. It contains no password, but it does contain your user name.

If it finds no problem, or you do not know what is missing, run `panestria setup` again. It repairs what it has made, and
keeps your data. That holds also if the settings or the token were lost.

## Remove it

```sh
panestria uninstall
```

End `panestria serve` first, or run `panestria service uninstall` if you have installed the service. `panestria uninstall`
removes the database's container and keeps all data, so that `panestria setup` can bring everything back. To delete the
data too:

```sh
panestria uninstall --delete-data
```

It lists everything that it is going to delete, shows the command for a [backup](BACKUP-AND-RESTORE.md), and asks you to
type a name before it deletes anything. This deletes the database with what you have saved (memory, corrections, goals),
your work with agents and the records of your questions, the settings, the model, and the sign-ins and programs of your
agents. Your own Codex stays as it is. Panestria does not tell OpenAI that its sign-in is gone.

Backups that you have made stay in `~/.local/share/panestria/backups`, and `panestria setup --restore` can begin with one
of them. The files of Build and research and the copies in which agents worked (`agent-copies`) stay too, because your
work can be in them. After it, these commands remove the program and what is left. If any of these files are there, the
third one refuses:

```sh
rm ~/.local/bin/panestria
rm -r ~/.local/share/panestria/venv
rmdir ~/.local/share/panestria
chmod -R u+w ~/.local/state/panestria
rm -r ~/.local/state/panestria
```

Docker, Ollama and uv stay, because other programs may use them.
